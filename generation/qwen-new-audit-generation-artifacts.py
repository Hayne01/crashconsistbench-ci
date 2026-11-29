#!/usr/bin/env python3
import argparse
from collections import Counter, defaultdict
import hashlib
import importlib.util
import json
import math
from pathlib import Path, PurePosixPath
import re
import statistics
import zipfile


ARTIFACT_PATTERN = re.compile(r"qwen-new-artifact-(\d+)(?:-(\d+))?\.zip")
TERMINAL_STATUSES = frozenset((
    "BUILD_PASS", "BUILD_FAIL", "FUNCTIONAL_PASS", "FUNCTIONAL_FAIL",
    "TOKEN_LIMIT_NO_SOURCE", "REPAIR_TOKEN_LIMIT_NO_SOURCE",
    "EMPTY_CONTENT", "REPAIR_EMPTY_CONTENT",
))
MAX_ARCHIVE_BYTES = 1024 * 1024 * 1024
MAX_MEMBER_BYTES = 512 * 1024 * 1024
MAX_ARCHIVE_EXPANDED_BYTES = 2 * 1024 * 1024 * 1024
MAX_ARCHIVE_MEMBERS = 250000


def counter_dict(values):
    return dict(sorted(Counter(str(value) for value in values).items()))


def unique_json_object(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError(f"duplicate JSON key: {key}")
        result[key] = value
    return result


def valid_token_number(value):
    if type(value) not in (int, float) or value < 0:
        return False
    try:
        return math.isfinite(value)
    except OverflowError:
        return False


def load_classifier(path):
    spec = importlib.util.spec_from_file_location("qwen_new_generator_audit", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def safe_member(directory, name):
    relative = PurePosixPath(name.replace("\\", "/"))
    if relative.is_absolute() or ".." in relative.parts:
        raise ValueError(f"unsafe artifact member: {name!r}")
    return directory + relative.as_posix()


def file_digest(path):
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        for chunk in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def known_archive_sources(runs):
    sources = {}
    for archive in sorted(runs.glob("qwen-new-run-*/qwen-new-artifact-*.zip")):
        match = ARTIFACT_PATTERN.fullmatch(archive.name)
        parent_match = re.fullmatch(r"qwen-new-run-(\d+)", archive.parent.name)
        if not match or not parent_match:
            continue
        named_run_id = int(match.group(1))
        parent_run_id = int(parent_match.group(1))
        if named_run_id != parent_run_id:
            raise ValueError(f"artifact/run ID mismatch: {archive}")
        if archive.stat().st_size > MAX_ARCHIVE_BYTES:
            raise ValueError(f"artifact exceeds size limit: {archive}")
        digest = file_digest(archive)
        source = {
            "run_id": parent_run_id,
            "group": "open_weight" if match.group(2) else "api",
            "archive": str(archive.relative_to(runs)),
        }
        previous = sources.get(digest)
        if previous and (previous["run_id"], previous["group"]) != (source["run_id"], source["group"]):
            raise ValueError(f"archive digest maps to conflicting run IDs: {digest}")
        sources[digest] = source
    return sources


def terminal_build_class(diagnostics):
    text = "\n".join(line for attempt in diagnostics for line in attempt["diagnostics"]).lower()
    if "no such file or directory" in text:
        return "missing_header"
    if "redefinition" in text or "redeclared" in text:
        return "symbol_redefinition"
    if (("expected" in text and any(token in text for token in ("<|", "im_end", "endoftext")))
            or "#include expects" in text):
        return "malformed_source"
    if any(token in text for token in (
            "invalid initialization of reference", "cannot convert", "no matching function",
            "invalid use of incomplete type")):
        return "cpp_type_error"
    if "undefined reference" in text:
        return "link_error"
    if "error:" in text:
        return "compiler_error"
    return "compiler_failure"


def collect_records(runs, spec_root, classifier):
    specs = {hashlib.sha256(path.read_bytes()).hexdigest(): path.name
             for path in spec_root.glob("*.md")}
    groups = {"api": [], "open_weight": []}
    artifacts = {"api": [], "open_weight": []}
    excluded_artifacts = []
    known_sources = known_archive_sources(runs)
    candidates = set(runs.glob("qwen-new-run-*/qwen-new-artifact-*.zip"))
    candidates.update(runs.glob("qwen-new-artifact-*.zip"))
    candidates.update(runs.glob("qwen-new-api-*.zip"))
    candidates.update(runs.glob("qwen-new-open-weight-*.zip"))
    for archive in sorted(candidates):
        match = ARTIFACT_PATTERN.fullmatch(archive.name)
        generic_download = bool(archive.parent == runs and match and not match.group(2))
        if match:
            group = "open_weight" if match.group(2) else "api"
            run_id = 0 if generic_download else int(match.group(1))
        elif archive.name.startswith("qwen-new-api-"):
            group = "api"
            run_id = 0
        elif archive.name.startswith("qwen-new-open-weight-"):
            group = "open_weight"
            run_id = 0
        else:
            continue
        run_id_source = "filename" if run_id else "unknown"
        metadata_path = archive.with_name(archive.stem + "-metadata.json")
        metadata = json.loads(metadata_path.read_text(encoding="utf-8"),
                              object_pairs_hook=unique_json_object) if metadata_path.is_file() else {}
        metadata_run_id = metadata.get("generation_run_id")
        if "generation_run_id" in metadata and (
                type(metadata_run_id) is not int or metadata_run_id <= 0):
            raise ValueError(f"invalid metadata generation run ID: {archive}")
        if metadata_run_id is not None:
            if run_id and run_id != metadata_run_id:
                raise ValueError(f"metadata/filename run ID mismatch: {archive}")
            if not run_id:
                run_id = metadata_run_id
                run_id_source = "metadata"
        if not run_id:
            parent_match = re.fullmatch(r"qwen-new-run-(\d+)", archive.parent.name)
            if parent_match:
                run_id = int(parent_match.group(1))
                run_id_source = "parent_directory"
                if metadata_run_id is not None and run_id != metadata_run_id:
                    raise ValueError(f"metadata/parent run ID mismatch: {archive}")
        if archive.stat().st_size > MAX_ARCHIVE_BYTES:
            raise ValueError(f"artifact exceeds size limit: {archive}")
        archive_bytes = archive.read_bytes()
        digest = hashlib.sha256(archive_bytes).hexdigest()
        archive_relative = str(archive.relative_to(runs))
        matched_source = known_sources.get(digest)
        if matched_source and matched_source["archive"] != archive_relative:
            if run_id and run_id != matched_source["run_id"]:
                raise ValueError(f"archive digest/run ID mismatch: {archive}")
            if not generic_download and group != matched_source["group"]:
                raise ValueError(f"archive digest/group mismatch: {archive}")
            run_id = matched_source["run_id"]
            group = matched_source["group"]
            run_id_source = "archive_digest_match"
        if metadata.get("sha256") is not None and metadata["sha256"] != digest:
            raise ValueError(f"artifact SHA-256 mismatch: {archive}")
        if metadata.get("size_in_bytes") is not None and metadata["size_in_bytes"] != len(archive_bytes):
            raise ValueError(f"artifact size mismatch: {archive}")
        generation_record_count = 0
        archived_record_count = 0
        with zipfile.ZipFile(archive) as zf:
            members = zf.infolist()
            names = set(zf.namelist())
            if len(members) > MAX_ARCHIVE_MEMBERS:
                raise ValueError(f"ZIP member count exceeds safety limit in {archive}")
            if len(names) != len(members):
                raise ValueError(f"duplicate ZIP member in {archive}")
            if sum(info.file_size for info in members) > MAX_ARCHIVE_EXPANDED_BYTES:
                raise ValueError(f"ZIP expanded size exceeds safety limit in {archive}")
            for info in members:
                if info.file_size > MAX_MEMBER_BYTES or (
                        info.file_size > 1024 * 1024 and info.compress_size > 0
                        and info.file_size / info.compress_size > 2000):
                    raise ValueError(f"ZIP member exceeds safety limit in {archive}: {info.filename}")
            for name in names:
                normalized = name.replace("\\", "/")
                path = PurePosixPath(normalized)
                if path.is_absolute() or ".." in path.parts:
                    raise ValueError(f"unsafe archive path in {archive}: {name!r}")
            if zf.testzip() is not None:
                raise ValueError(f"ZIP CRC failure in {archive}")
            for member in sorted(names):
                if (member == "qwen-new-open-weight-record.json"
                        or member.endswith("/qwen-new-open-weight-record.json")):
                    archived_record_count += 1
                    continue
                if member != "generation-record.json" and not member.endswith("/generation-record.json"):
                    continue
                generation_record_count += 1
                archived_record_count += 1
                record = json.loads(zf.read(member), object_pairs_hook=unique_json_object)
                if not isinstance(record, dict):
                    raise ValueError(f"generation record is not an object: {archive}:{member}")
                directory = member.rsplit("/", 1)[0] + "/" if "/" in member else ""
                seed = record.get("requested_seed")
                if seed is None:
                    seed_match = re.search(r"/seed-(\d+)/", member)
                    seed = int(seed_match.group(1)) if seed_match else None
                model = record.get("model")
                reasoning = record.get("reasoning")
                if not isinstance(model, str) or not model.strip():
                    raise ValueError(f"missing or invalid model in {archive}:{member}")
                if type(reasoning) is not bool:
                    raise ValueError(f"missing or invalid reasoning mode in {archive}:{member}")
                if type(seed) is not int or seed < 0:
                    raise ValueError(f"missing or invalid requested seed in {archive}:{member}")
                spec_name = specs.get(record.get("spec_sha256"))
                if spec_name is None:
                    raise ValueError(f"unknown spec hash in {archive}:{member}")
                source_checks = []
                library_checks = []
                response_checks = []
                build_diagnostics = []
                successful_libraries = []
                successful_sources = []
                missing_references = Counter()
                contract_errors = []
                raw_status = record.get("status")
                attempts = record.get("attempts", [])
                api_calls = record.get("api_calls", [])
                if not isinstance(attempts, list):
                    contract_errors.append("attempts_not_list")
                    attempts = []
                if not isinstance(api_calls, list):
                    contract_errors.append("api_calls_not_list")
                    api_calls = []
                for attempt in attempts:
                    if not isinstance(attempt, dict):
                        contract_errors.append("attempt_not_object")
                        continue
                    returncode = attempt.get("returncode")
                    if type(returncode) is not int:
                        contract_errors.append("attempt_returncode_invalid")
                    round_index = attempt.get("round")
                    if type(round_index) is not int or round_index < 0:
                        contract_errors.append("attempt_round_invalid")
                    source_name = attempt.get("source")
                    if not isinstance(source_name, str) or not source_name:
                        missing_references["source"] += 1
                        contract_errors.append("attempt_source_missing")
                    else:
                        source_member = safe_member(directory, source_name)
                        if source_member in names:
                            actual = hashlib.sha256(zf.read(source_member)).hexdigest()
                            matches = actual == attempt.get("source_sha256")
                            source_checks.append({"round": attempt.get("round"), "matches": matches})
                            if type(returncode) is int and returncode == 0 and matches:
                                successful_sources.append(actual)
                        else:
                            missing_references["source"] += 1
                    library_name = attempt.get("library")
                    if type(returncode) is int and returncode == 0 and (
                            not isinstance(library_name, str) or not library_name):
                        missing_references["library"] += 1
                        contract_errors.append("successful_attempt_library_missing")
                    elif library_name:
                        if not isinstance(library_name, str):
                            contract_errors.append("attempt_library_invalid")
                        else:
                            library_member = safe_member(directory, library_name)
                            if library_member in names:
                                actual = hashlib.sha256(zf.read(library_member)).hexdigest()
                                matches = actual == attempt.get("library_sha256")
                                library_checks.append({"round": attempt.get("round"), "matches": matches})
                                if type(returncode) is int and returncode == 0 and matches:
                                    successful_libraries.append({"round": attempt.get("round"),
                                                                 "library_sha256": actual,
                                                                 "missing_symbols": []})
                            else:
                                missing_references["library"] += 1
                    if type(returncode) is not int or returncode == 0:
                        continue
                    log_name = attempt.get("build_log")
                    if not isinstance(log_name, str) or not log_name:
                        missing_references["build_log"] += 1
                        contract_errors.append("failed_attempt_build_log_missing")
                        continue
                    log_member = safe_member(directory, log_name)
                    if log_member not in names:
                        missing_references["build_log"] += 1
                        contract_errors.append("failed_attempt_build_log_missing")
                        continue
                    text = zf.read(log_member).decode("utf-8", errors="replace")
                    errors = [line.strip() for line in text.splitlines()
                              if "error:" in line.lower() or "undefined reference" in line.lower()]
                    build_diagnostics.append({"round": attempt.get("round"),
                                              "failure_class": attempt.get("failure_class"),
                                              "diagnostics": errors[:8]})
                attempts = [attempt for attempt in attempts if isinstance(attempt, dict)]
                if raw_status == "BUILD_FAIL" and (
                        not attempts or any(attempt.get("returncode") == 0 for attempt in attempts)
                        or successful_libraries):
                    contract_errors.append("build_fail_evidence_inconsistent")
                recorded_total = record.get("total_tokens")
                if recorded_total is not None and not valid_token_number(recorded_total):
                    contract_errors.append("record_total_tokens_invalid")
                for call in api_calls:
                    if not isinstance(call, dict):
                        missing_references["response"] += 1
                        contract_errors.append("api_call_not_object")
                        continue
                    for field in ("prompt_tokens", "completion_tokens", "total_tokens", "reasoning_tokens"):
                        value = call.get(field)
                        if value is not None and not valid_token_number(value):
                            contract_errors.append(f"api_{field}_invalid")
                    round_index = call.get("round")
                    if type(round_index) is not int or round_index < 0:
                        contract_errors.append("api_round_invalid")
                    response_name = call.get("response")
                    if not isinstance(response_name, str) or not response_name:
                        missing_references["response"] += 1
                        contract_errors.append("api_response_missing")
                        continue
                    response_member = safe_member(directory, response_name)
                    if response_member in names:
                        try:
                            parsed = json.loads(zf.read(response_member),
                                                object_pairs_hook=unique_json_object)
                            canonical = json.dumps(parsed, sort_keys=True, allow_nan=False).encode()
                        except (ValueError, OverflowError):
                            contract_errors.append("response_not_canonical_json")
                            response_checks.append({"round": call.get("round"), "matches": False})
                            continue
                        actual = hashlib.sha256(canonical).hexdigest()
                        response_checks.append({"round": call.get("round"),
                                                 "matches": actual == call.get("response_sha256")})
                        usage = parsed.get("usage") if isinstance(parsed, dict) else None
                        details = usage.get("completion_tokens_details") if isinstance(usage, dict) else None
                        if usage is not None and not isinstance(usage, dict):
                            contract_errors.append("response_usage_malformed")
                        if details is not None and not isinstance(details, dict):
                            contract_errors.append("response_token_details_malformed")
                        for field, source in (("total_tokens", usage),
                                              ("prompt_tokens", usage),
                                              ("completion_tokens", usage),
                                              ("reasoning_tokens", details)):
                            recorded = call.get(field)
                            reported = source.get(field) if isinstance(source, dict) else None
                            if reported is not None and not valid_token_number(reported):
                                contract_errors.append(f"response_{field}_invalid")
                            if recorded != reported:
                                contract_errors.append(f"api_{field}_response_mismatch")
                    else:
                        missing_references["response"] += 1
                api_calls = [call for call in api_calls if isinstance(call, dict)]
                if recorded_total is not None:
                    call_totals = [call.get("total_tokens") for call in api_calls
                                   if isinstance(call, dict)]
                    if not api_calls:
                        if recorded_total != 0:
                            contract_errors.append("record_total_tokens_without_calls")
                    elif len(call_totals) == len(api_calls) and all(
                            value is None or valid_token_number(value) for value in call_totals):
                        if any(value is None for value in call_totals):
                            contract_errors.append("record_total_tokens_incomplete")
                        else:
                            expected_total = sum(call_totals)
                            if not valid_token_number(expected_total) or recorded_total != expected_total:
                                contract_errors.append("record_total_tokens_mismatch")
                log_text = ""
                log_sources = []
                if directory + "qwen-new-functional.log" in names:
                    log_text = zf.read(directory + "qwen-new-functional.log").decode("utf-8", errors="replace")
                    log_sources.append((None, log_text))
                worker_text = ""
                worker_log_modes = set()
                for mode, worker_name in (("write", "functional/write.log"),
                                          ("verify", "functional/verify.log")):
                    if directory + worker_name in names:
                        text = zf.read(directory + worker_name).decode("utf-8", errors="replace")
                        worker_text += text + "\n"
                        worker_log_modes.add(mode)
                        log_sources.append((mode, text))
                functional_text = "\n".join(text for _, text in log_sources)
                worker_exits = []
                for source_mode, text in log_sources:
                    for line in text.splitlines():
                        try:
                            event = json.loads(line, object_pairs_hook=unique_json_object)
                        except json.JSONDecodeError:
                            continue
                        except ValueError:
                            contract_errors.append("worker_json_invalid")
                            continue
                        if isinstance(event, dict) and event.get("event") == "worker_exit":
                            mode = event.get("mode")
                            returncode = event.get("returncode")
                            if mode not in (None, "write", "verify") or type(returncode) is not int:
                                contract_errors.append("worker_exit_malformed")
                                continue
                            mode = source_mode if mode is None else mode
                            if mode is None or (source_mode is not None and mode != source_mode):
                                contract_errors.append("worker_exit_malformed")
                                continue
                            worker_exits.append({"mode": mode, "returncode": returncode})
                failure_stage = classifier.functional_failure_stage(log_text, worker_text)
                failed_exit = next((event for event in worker_exits if event["returncode"] != 0), None)
                if not failure_stage and failed_exit:
                    failure_stage = "worker_signal" if failed_exit["returncode"] < 0 else "functional_worker"
                zero_exit_modes = {event["mode"] for event in worker_exits if event["returncode"] == 0}
                missing_symbols = sorted(set(re.findall(
                    r"undefined symbol: (tidekv_[A-Za-z0-9_]+)", functional_text)))
                for library in successful_libraries:
                    library["missing_symbols"] = missing_symbols
                functional = record.get("functional")
                if functional is None:
                    functional = {}
                elif not isinstance(functional, dict):
                    contract_errors.append("functional_not_object")
                    functional = {}
                oracle_fields = ("l1_pass", "l2_pass", "l3_pass")
                oracle_well_formed = all(type(functional.get(key)) is bool for key in oracle_fields)
                evaluator_returncode = functional.get("returncode")
                functional_pass_verified = (
                    type(evaluator_returncode) is int and evaluator_returncode == 0
                    and oracle_well_formed and all(functional[key] for key in oracle_fields)
                    and worker_log_modes == {"write", "verify"}
                    and zero_exit_modes == {"write", "verify"}
                    and not failure_stage and failed_exit is None
                    and functional.get("failure_stage") in (None, "")
                    and record.get("failure_stage") in (None, ""))
                functional_fail_verified = bool(successful_libraries) and (
                    bool(failure_stage) or (
                        type(evaluator_returncode) is int and evaluator_returncode == 0
                        and oracle_well_formed and functional["l3_pass"] is False))
                requires_library = raw_status in ("BUILD_PASS", "FUNCTIONAL_PASS", "FUNCTIONAL_FAIL") or (
                    raw_status == "HARNESS_ERROR" and bool(failure_stage))
                integrity_verified = (
                    not contract_errors
                    and all(check["matches"] for check in source_checks + library_checks + response_checks)
                    and not missing_references
                    and (not requires_library or bool(successful_libraries)))
                if not integrity_verified:
                    audited_status = "EVALUATION_ERROR"
                elif raw_status == "FUNCTIONAL_PASS" and not functional_pass_verified:
                    audited_status = "EVALUATION_ERROR"
                elif raw_status == "FUNCTIONAL_FAIL" and not functional_fail_verified:
                    audited_status = "EVALUATION_ERROR"
                elif raw_status == "HARNESS_ERROR" and failure_stage:
                    audited_status = "FUNCTIONAL_FAIL" if functional_fail_verified else "EVALUATION_ERROR"
                else:
                    audited_status = raw_status
                groups[group].append({
                    "run_id": run_id, "member": member, "model": model,
                    "family": record.get("family"), "provider": record.get("provider"),
                    "reasoning": reasoning, "spec": spec_name, "seed": seed,
                    "identity": (model, reasoning, spec_name, seed),
                    "raw_status": record.get("status"), "audited_status": audited_status,
                    "failure_stage": failure_stage, "source_checks": source_checks,
                    "library_checks": library_checks, "response_checks": response_checks,
                    "missing_references": dict(sorted(missing_references.items())),
                    "contract_errors": contract_errors,
                    "build_diagnostics": build_diagnostics,
                    "terminal_build_class": (terminal_build_class(build_diagnostics[-1:])
                                             if audited_status == "BUILD_FAIL" and build_diagnostics else None),
                    "functional": functional,
                    "functional_text": functional_text,
                    "worker_text": worker_text, "worker_exits": worker_exits,
                    "successful_sources": successful_sources,
                    "successful_libraries": successful_libraries,
                    "integrity_verified": integrity_verified,
                    "api_calls": api_calls, "attempts": attempts,
                    "configured_repair_rounds": record.get("configured_repair_rounds"),
                    "max_tokens": record.get("max_tokens"), "http_status": record.get("http_status"),
                    "provider_error": record.get("provider_error"), "error": record.get("error"),
                })
        reported_record_count = metadata.get("record_count")
        if reported_record_count is not None:
            if type(reported_record_count) is not int or reported_record_count < 0:
                raise ValueError(f"invalid metadata record count: {archive}")
            if reported_record_count != archived_record_count:
                raise ValueError(f"artifact record count mismatch: {archive}")
        is_generation_artifact = (
            generation_record_count or group == "open_weight"
            or metadata.get("generation_run_id") is not None
            or metadata.get("record_count") is not None
        )
        if not is_generation_artifact:
            excluded_artifacts.append({
                "archive": archive_relative, "bytes": len(archive_bytes), "sha256": digest,
                "group": None if generic_download and not matched_source else group,
                "reason": "no_generation_record_or_generation_metadata",
            })
            continue
        artifacts[group].append({
            "run_id": run_id, "run_id_known": run_id > 0, "run_id_source": run_id_source,
            "archive": archive_relative,
            "duplicate_of": (matched_source["archive"] if matched_source
                             and matched_source["archive"] != archive_relative else None),
            "bytes": len(archive_bytes), "sha256": digest,
            "metadata_digest_checked": metadata.get("sha256") is not None,
            "reported_record_count": reported_record_count,
            "generation_records": generation_record_count,
            "archived_records": archived_record_count,
        })
    return groups, artifacts, excluded_artifacts


def latest_unique(records):
    latest = {}
    for record in records:
        key = record["identity"]
        if key in latest and record["run_id"] == 0 and latest[key]["run_id"] == 0:
            raise ValueError(f"duplicate generation identity without known run ID: {key!r}")
        if key not in latest or (record["run_id"], record["member"]) > (latest[key]["run_id"], latest[key]["member"]):
            latest[key] = record
    return sorted(latest.values(), key=lambda item: (
        str(item["model"]), item["reasoning"], item["spec"],
        item["seed"] if item["seed"] is not None else -1))


def token_summary(records):
    valid_records = [record for record in records if record.get("integrity_verified", True)]
    calls = [call for record in valid_records for call in record["api_calls"]]
    totals = []
    for record in valid_records:
        values = [call.get("total_tokens") for call in record["api_calls"]]
        if values and all(valid_token_number(value) for value in values):
            total = sum(values)
            if valid_token_number(total):
                totals.append(total)
    known_total_tokens_sum = sum(totals)
    if not valid_token_number(known_total_tokens_sum):
        known_total_tokens_sum = None
    try:
        known_total_tokens_mean = statistics.mean(totals) if totals else None
    except OverflowError:
        known_total_tokens_mean = None
    if not valid_token_number(known_total_tokens_mean):
        known_total_tokens_mean = None
    try:
        known_total_tokens_median = statistics.median(totals) if totals else None
    except OverflowError:
        known_total_tokens_median = None
    if not valid_token_number(known_total_tokens_median):
        known_total_tokens_median = None
    return {
        "unique_records": len(records), "integrity_excluded_records": len(records) - len(valid_records),
        "api_calls": len(calls),
        "finish_reason_counts": counter_dict(call.get("finish_reason") for call in calls),
        "http_status_counts": counter_dict(record["http_status"] for record in valid_records
                                            if record.get("http_status") is not None),
        "configured_repair_rounds_counts": counter_dict(
            record["configured_repair_rounds"] if record.get("configured_repair_rounds") is not None else "unknown"
            for record in valid_records),
        "max_tokens_counts": counter_dict(record["max_tokens"] if record.get("max_tokens") is not None else "unknown"
                                          for record in valid_records),
        "known_total_tokens_records": len(totals),
        "records_without_token_usage": len(valid_records) - len(totals),
        "known_total_tokens_sum": known_total_tokens_sum,
        "known_total_tokens_mean": known_total_tokens_mean,
        "known_total_tokens_median": known_total_tokens_median,
        "records_without_attempts": sum(not record["attempts"] for record in valid_records),
        "observed_repair_rounds_counts": counter_dict(
            str(max(0, len(record["attempts"]) - 1)) if record["attempts"] else "unknown"
            for record in valid_records),
        "first_attempt_build_pass": sum(bool(record["attempts"]) and any(
            library["round"] == record["attempts"][0].get("round")
            for library in record["successful_libraries"]) for record in valid_records),
        "repaired_build_pass": sum(len(record["attempts"]) > 1 and any(
            library["round"] != record["attempts"][0].get("round")
            for library in record["successful_libraries"]) for record in valid_records),
        "terminal_build_fail_records": sum(
            record["raw_status"] == "BUILD_FAIL" for record in valid_records),
        "build_fail_after_observed_repair_limit": sum(
            record["raw_status"] == "BUILD_FAIL" and type(record.get("configured_repair_rounds")) is int
            and len(record["attempts"]) - 1 >= record["configured_repair_rounds"]
            for record in valid_records),
        "truncated_api_calls": sum(call.get("completion_truncated") is True
                                   or call.get("finish_reason") == "length" for call in calls),
        "records_with_truncated_completion": sum(any(
            call.get("completion_truncated") is True or call.get("finish_reason") == "length"
            for call in record["api_calls"]) for record in valid_records),
    }


def failure_summary(raw_records, unique_records):
    harness = [record for record in unique_records if record["raw_status"] == "HARNESS_ERROR"]
    return {
        "raw_records": len(raw_records), "unique_completed_records": len(unique_records),
        "raw_status_counts": counter_dict(record["raw_status"] for record in unique_records),
        "audited_status_counts": counter_dict(record["audited_status"] for record in unique_records),
        "harness_error_reclassification": counter_dict(
            record["failure_stage"] or "unclassified_harness_error" for record in harness),
        "hash_checks": {
            "source_checked": sum(len(record["source_checks"]) for record in unique_records),
            "source_mismatches": sum(not check["matches"] for record in unique_records
                                     for check in record["source_checks"]),
            "library_checked": sum(len(record["library_checks"]) for record in unique_records),
            "library_mismatches": sum(not check["matches"] for record in unique_records
                                      for check in record["library_checks"]),
            "response_checked": sum(len(record["response_checks"]) for record in unique_records),
            "response_mismatches": sum(not check["matches"] for record in unique_records
                                       for check in record["response_checks"]),
            "missing_references": counter_dict(
                kind for record in unique_records for kind, count in record["missing_references"].items()
                for _ in range(count)),
        },
        "terminal_build_failure_counts": counter_dict(
            record["terminal_build_class"] for record in unique_records
            if record["audited_status"] == "BUILD_FAIL"),
        "build_failure_model_counts": counter_dict(
            record["model"] for record in unique_records if record["audited_status"] == "BUILD_FAIL"),
        "build_failures": [
            {"run_id": record["run_id"], "model": record["model"], "spec": record["spec"],
             "seed": record["seed"], "terminal_class": record["terminal_build_class"],
             "diagnostics": record["build_diagnostics"]}
            for record in unique_records if record["audited_status"] == "BUILD_FAIL"],
    }


def functional_audit(records):
    failures = []
    for record in records:
        if record["audited_status"] != "FUNCTIONAL_FAIL":
            continue
        functional = record["functional"]
        functional_text = record["functional_text"]
        match = re.search(r"(?:write|verify) worker failed with (-?\d+)", functional_text)
        failed_exit = next((event for event in record["worker_exits"]
                            if event["returncode"] not in (0,)), None)
        returncode = (failed_exit["returncode"] if failed_exit else
                      int(match.group(1)) if match else None)
        failures.append({
            "run_id": record["run_id"], "model": record["model"], "family": record["family"],
            "reasoning": record["reasoning"], "spec": record["spec"], "seed": record["seed"],
            "raw_status": record["raw_status"], "stage": record["failure_stage"] or "oracle",
            "worker": failed_exit["mode"] if failed_exit else (
                "verify" if "verify worker failed" in functional_text else
                "write" if "write worker failed" in functional_text else None),
            "returncode": returncode,
            "first_failing_invariant": functional.get("first_failing_invariant"),
            "l1_pass": functional.get("l1_pass"), "l2_pass": functional.get("l2_pass"),
            "l3_pass": functional.get("l3_pass"),
        })
    return {
        "functional_failure_records": len(failures),
        "stage_counts": counter_dict(record["stage"] for record in failures),
        "worker_returncode_counts": counter_dict(
            record["returncode"] if record["returncode"] is not None else "null" for record in failures),
        "worker_stage_returncode_counts": {
            stage: counter_dict(record["returncode"] if record["returncode"] is not None else "null"
                                for record in failures if record["stage"] == stage)
            for stage in ("functional_worker", "worker_signal", "worker_timeout")},
        "first_failing_invariant_counts": counter_dict(
            record["first_failing_invariant"] or "missing" for record in failures),
        "oracle_pass_counts": {
            name: counter_dict(record[name] for record in failures if record[name] is not None)
            for name in ("l1_pass", "l2_pass", "l3_pass")},
        "interpretation_boundary": (
            "diagnostics_malformed and diagnostics_entry_mismatch are diagnostics-contract failures; "
            "only lost_acknowledged_write directly records acknowledged protocol data loss in this "
            "functional smoke workload; no strict F1-F7 or W/M/P result is inferred"),
        "records": failures,
    }


def accounting(records):
    verified_records = [record for record in records if record["integrity_verified"]]
    return {
        "nominal_generation_records": len(records),
        "provider_failure_records": sum(record["audited_status"] in ("API_ERROR", "REPAIR_API_ERROR")
                                         for record in records),
        "infrastructure_or_missing_records": sum(record["audited_status"] not in TERMINAL_STATUSES
                                                  for record in records),
        "unknown_or_unsupported_status_records": sum(record["audited_status"] not in TERMINAL_STATUSES
                                                      and record["audited_status"] not in (
                                                          "API_ERROR", "REPAIR_API_ERROR", "HARNESS_ERROR",
                                                          "EVALUATION_ERROR", "NOT_EVALUATED", "SKIP")
                                                      for record in records),
        "integrity_failure_records": sum(not record["integrity_verified"] for record in records),
        "terminal_model_outcome_records": sum(record["audited_status"] in TERMINAL_STATUSES
                                               for record in records),
        "verified_build_success_records": sum(bool(record["successful_libraries"])
                                               for record in verified_records),
        "unverified_build_attempt_records": sum(
            any(attempt.get("returncode") == 0 for attempt in record["attempts"])
            and not record["successful_libraries"] for record in records),
        "distinct_built_library_count": len({library["library_sha256"] for record in verified_records
                                             for library in record["successful_libraries"]}),
        "abi_loadable_records": sum(any(not library["missing_symbols"]
                                        for library in record["successful_libraries"])
                                    for record in verified_records),
        "functional_evaluated_records": sum(record["audited_status"] in ("FUNCTIONAL_PASS", "FUNCTIONAL_FAIL")
                                             for record in records),
        "strict_f1_f7_evaluated_records": 0,
    }


def build_outputs(groups, artifacts, excluded_artifacts, classifier_path):
    latest = {group: latest_unique(records) for group, records in groups.items()}
    combined = latest_unique(groups["api"] + groups["open_weight"])
    verified_api = [record for record in latest["api"] if record["integrity_verified"]]
    verified_open_weight = [record for record in latest["open_weight"] if record["integrity_verified"]]
    verified_combined = [record for record in combined if record["integrity_verified"]]
    generation_artifacts = [item for group in groups for item in artifacts[group]]
    scanned_artifacts = generation_artifacts + excluded_artifacts
    scope = ("latest unique model/reasoning-mode/spec/seed records by known run ID; duplicate archive copies "
             "retained in physical/raw counts but not independent samples; integrity failures become "
             "EVALUATION_ERROR; HARNESS_ERROR reclassified only when functional worker evidence identifies "
             "an implementation failure")
    artifact_output = {
        "scope": ("archived API and open-weight generation artifacts, including empty open-weight artifacts and "
                  "physical download duplicates; root-level archives without generation records or generation "
                  "metadata are listed separately as excluded; public control archives excluded from generation "
                  "counts; not a claim about unarchived private cohort"),
        "artifact_archives_readable": True,
        "scanned_artifact_archives": len(scanned_artifacts),
        "scanned_unique_artifact_sha256": len({item["sha256"] for item in scanned_artifacts}),
        "excluded_non_generation_artifacts": len(excluded_artifacts),
        "excluded_artifact_details": excluded_artifacts,
        "artifact_metadata_digests_checked": sum(item["metadata_digest_checked"] for group in groups
                                                  for item in artifacts[group]),
        **{group: {
            "artifacts": len(artifacts[group]), "artifact_digests": artifacts[group],
            "unique_artifact_sha256_count": len({item["sha256"] for item in artifacts[group]}),
            "duplicate_artifact_copies": len(artifacts[group]) - len({item["sha256"] for item in artifacts[group]}),
            "artifacts_without_generation_records": sum(
                item["generation_records"] == 0 for item in artifacts[group]),
            "reported_record_count": sum(item.get("reported_record_count") or 0 for item in artifacts[group]),
            "raw_records": len(groups[group]),
            "raw_status_counts": counter_dict(record["raw_status"] for record in groups[group]),
            "unique_completed_records": len(latest[group]),
            "unique_status_counts": counter_dict(record["raw_status"] for record in latest[group]),
            "unique_implementation_sha256": len({library["library_sha256"]
                                                 for record in (verified_api if group == "api"
                                                                else verified_open_weight)
                                                 for library in record["successful_libraries"]}),
            "unique_model_counts": counter_dict(record["model"] for record in latest[group]),
            "unique_family_counts": counter_dict(record["family"] for record in latest[group]),
            "unique_spec_counts": counter_dict(record["spec"] for record in latest[group]),
            "accounting": accounting(latest[group]),
        } for group in groups},
        "combined_archived": {
            "artifacts": len(generation_artifacts),
            "unique_artifact_sha256_count": len({item["sha256"] for item in generation_artifacts}),
            "duplicate_artifact_copies": len(generation_artifacts) - len({item["sha256"] for item in generation_artifacts}),
            "raw_records": sum(len(groups[group]) for group in groups),
            "unique_completed_records": len(combined),
            "unique_status_counts": counter_dict(record["raw_status"] for record in combined),
            "audited_status_counts": counter_dict(record["audited_status"] for record in combined),
            "unique_implementation_sha256": len({library["library_sha256"] for record in verified_combined
                                                 for library in record["successful_libraries"]}),
            "accounting": accounting(combined),
        },
    }
    failure_output = {
        "scope": scope, "classification_code_sha256": hashlib.sha256(classifier_path.read_bytes()).hexdigest(),
        **{group: failure_summary(groups[group], latest[group]) for group in groups},
    }
    token_output = {
        "scope": ("latest unique model/reasoning-mode/spec/seed records; integrity-invalid records excluded; token "
                  "means use only records where every API call reports valid usage; observed repair rounds "
                  "recomputed as len(attempts)-1; missing attempts are unknown; build-pass counters require "
                  "verified library bytes"),
        **{group: token_summary(latest[group]) for group in groups},
    }
    functional_output = {
        "scope": "latest unique API model/reasoning-mode/spec/seed records only",
        **functional_audit(latest["api"]),
    }
    binary_output = {
        "scope": ("integrity-verified latest unique open-weight build attempts; missing ABI symbols taken from "
                  "loader diagnostics; missing-symbol loads are functional failures, not harness errors"),
        "nominal_load_attempts": sum(len(record["successful_libraries"])
                                     for record in verified_open_weight),
        "unique_source_sha256": len({source for record in verified_open_weight
                                     for source in record["successful_sources"]}),
        "unique_library_sha256": len({library["library_sha256"] for record in verified_open_weight
                                      for library in record["successful_libraries"]}),
        "effective_implementation_count": len({library["library_sha256"] for record in verified_open_weight
                                               for library in record["successful_libraries"]}),
        "abi_loadable_implementation_count": len({library["library_sha256"] for record in verified_open_weight
                                                  for library in record["successful_libraries"]
                                                  if not library["missing_symbols"]}),
        "missing_symbol_counts": counter_dict(symbol for record in verified_open_weight
                                              for library in record["successful_libraries"]
                                              for symbol in library["missing_symbols"]),
        "records": [
            {"run_id": record["run_id"], "model": record["model"], "spec": record["spec"],
             "seed": record["seed"], "source_sha256": record["successful_sources"],
             "library_sha256": record["successful_libraries"][0]["library_sha256"]
             if record["successful_libraries"] else None,
             "missing_symbols": record["successful_libraries"][0]["missing_symbols"]
             if record["successful_libraries"] else []}
            for record in verified_open_weight if record["successful_libraries"]],
    }
    cohort_output = {
        "scope": ("latest unique model/reasoning-mode/spec/seed records; provider/API failures remain missing "
                  "outcomes and are not implementation failures or successes"),
        "cohorts": {},
    }
    for group in groups:
        buckets = defaultdict(list)
        for record in latest[group]:
            buckets[(record["model"], "reasoning" if record["reasoning"] else "nonreasoning")].append(record)
        for (model, mode), records in sorted(buckets.items()):
            failures = [record for record in records if record["audited_status"] == "FUNCTIONAL_FAIL"]
            cohort_output["cohorts"][f"{group}:{model}:{mode}"] = {
                "unique_records": len(records),
                "raw_status_counts": counter_dict(record["raw_status"] for record in records),
                "audited_status_counts": counter_dict(record["audited_status"] for record in records),
                "spec_counts": counter_dict(record["spec"] for record in records),
                "http_status_counts": counter_dict(record["http_status"] for record in records
                                                    if record.get("http_status") is not None),
                "provider_error_counts": counter_dict(
                    record.get("provider_error") or record.get("error") or "none" for record in records
                    if record["raw_status"] in ("API_ERROR", "REPAIR_API_ERROR")),
                "functional_stage_counts": counter_dict(record["failure_stage"] or "oracle" for record in failures),
                "first_failing_invariant_counts": counter_dict(
                    record["functional"].get("first_failing_invariant") or "missing" for record in failures),
                "accounting": accounting(records), **token_summary(records),
            }
    return {
        "qwen-new-generation-artifact-audit.json": artifact_output,
        "qwen-new-generation-failure-audit.json": failure_output,
        "qwen-new-generation-repair-token-audit.json": token_output,
        "qwen-new-api-functional-failure-audit.json": functional_output,
        "qwen-new-open-weight-binary-audit.json": binary_output,
        "qwen-new-generation-provider-cohort-audit.json": cohort_output,
    }


def audit(runs, spec_root, generator):
    classifier = load_classifier(generator)
    groups, artifacts, excluded_artifacts = collect_records(runs, spec_root, classifier)
    return build_outputs(groups, artifacts, excluded_artifacts, generator)


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--runs", type=Path, required=True)
    parser.add_argument("--spec-root", type=Path, required=True)
    parser.add_argument("--generator", type=Path, default=Path(__file__).with_name("qwen-new-generate-openai.py"))
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    outputs = audit(args.runs.resolve(), args.spec_root.resolve(), args.generator.resolve())
    args.output.mkdir(parents=True, exist_ok=True)
    for name, data in outputs.items():
        path = args.output / name
        path.write_text(json.dumps(data, indent=2, sort_keys=True, ensure_ascii=False,
                                   allow_nan=False) + "\n", encoding="utf-8")
    artifact = outputs["qwen-new-generation-artifact-audit.json"]
    print(json.dumps({
        "output": str(args.output),
        "api_unique": artifact["api"]["unique_completed_records"],
        "open_weight_unique": artifact["open_weight"]["unique_completed_records"],
        "combined_unique": artifact["combined_archived"]["unique_completed_records"],
        "strict_f1_f7_evaluated_records": artifact["combined_archived"]["accounting"]["strict_f1_f7_evaluated_records"],
    }, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
