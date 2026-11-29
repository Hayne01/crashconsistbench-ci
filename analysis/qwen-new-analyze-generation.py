#!/usr/bin/env python3
"""Build a reproducible generation inventory without treating repeats as samples."""
import argparse
import collections
import hashlib
import json
from pathlib import Path
import re
import statistics

SPECS = {
    "B-complete": "N",
    "qwen-new-spec-pseudocode": "P",
    "qwen-new-spec-formal": "F",
}
RUN_RECORDS = ("qwen-new-api-record.json", "qwen-new-open-weight-record.json")


def sha256(path):
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        for chunk in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def model_configuration(record_path):
    for parent in record_path.parents:
        if any((parent / name).is_file() for name in RUN_RECORDS):
            relative = record_path.parent.relative_to(parent)
            return relative.parts[0] if len(relative.parts) >= 3 else parent.name
    return record_path.parent.parent.parent.name


def selected_attempt(record_path, record):
    for attempt in reversed(record.get("attempts", [])):
        name = attempt.get("library")
        if attempt.get("returncode") == 0 and name and (record_path.parent / name).is_file():
            return attempt, record_path.parent / name
    return None, None


def worker_failure_stage(record_path, record):
    functional = record.get("functional") or {}
    if functional.get("failure_stage"):
        return functional["failure_stage"]
    harness_log = record_path.parent / "qwen-new-functional.log"
    if harness_log.is_file():
        match = re.search(r"(?:write|verify) worker failed with (-?\d+)",
                          harness_log.read_text(encoding="utf-8", errors="replace"))
        if match:
            return "worker_signal" if int(match.group(1)) < 0 else "functional_worker"
    worker_log = record_path.parent / "functional" / "write.log"
    if worker_log.is_file():
        for line in worker_log.read_text(encoding="utf-8", errors="replace").splitlines():
            try:
                event = json.loads(line)
            except json.JSONDecodeError:
                continue
            if (isinstance(event, dict) and event.get("event") == "worker_exit" and
                    isinstance(event.get("returncode"), int) and event["returncode"] != 0):
                return "worker_signal" if event["returncode"] < 0 else "functional_worker"
    return None


def failure_class(record, worker_stage=None):
    status = record.get("status")
    if status in ("API_ERROR", "REPAIR_API_ERROR"):
        return f"{status}/{record.get('failure_stage') or 'unspecified'}"
    if status == "BUILD_FAIL":
        attempts = record.get("attempts", [])
        detail = attempts[-1].get("failure_class") if attempts else None
        return f"BUILD_FAIL/{detail or 'unspecified'}"
    if status in ("FUNCTIONAL_FAIL", "FUNCTIONAL_PASS"):
        functional = record.get("functional") or {}
        detail = functional.get("failure_stage") or worker_stage or functional.get("first_failing_invariant")
        return f"{status}/{detail or functional.get('returncode')}"
    if status == "HARNESS_ERROR":
        if worker_stage:
            return f"FUNCTIONAL_FAIL/{worker_stage}"
        functional = record.get("functional") or {}
        return f"HARNESS_ERROR/returncode={functional.get('returncode')}"
    return status or "UNKNOWN"


def unit_from_record(record_path):
    record = json.loads(record_path.read_text(encoding="utf-8"))
    spec_directory = record_path.parent.parent.name
    seed_directory = record_path.parent.name
    if spec_directory not in SPECS or not seed_directory.startswith("seed-"):
        raise ValueError(f"invalid generation unit path: {record_path}")
    seed = int(seed_directory.removeprefix("seed-"))
    if record.get("requested_seed") not in (None, seed):
        raise ValueError(f"path/requested seed mismatch: {record_path}")
    attempt, library = selected_attempt(record_path, record)
    binary_hash = sha256(library) if library else None
    recorded_hash = record.get("implementation_sha256")
    source_hash = None
    if attempt and attempt.get("source"):
        source = record_path.parent / attempt["source"]
        if source.is_file():
            source_hash = sha256(source)
    calls = record.get("api_calls", [])
    prompt_tokens = sum(call.get("prompt_tokens") or 0 for call in calls)
    completion_tokens = sum(call.get("completion_tokens") or 0 for call in calls)
    reasoning_tokens = sum(call.get("reasoning_tokens") or 0 for call in calls)
    call_tokens = sum(call.get("total_tokens") or 0 for call in calls)
    configuration = model_configuration(record_path)
    worker_stage = worker_failure_stage(record_path, record)
    return {
        "implementation_id": f"{configuration}/{spec_directory}/seed-{seed}",
        "model_configuration": configuration,
        "model": record.get("model"),
        "model_version": record.get("model_version"),
        "family": record.get("family"),
        "provider": record.get("provider"),
        "reasoning": record.get("reasoning"),
        "spec": SPECS[spec_directory],
        "spec_directory": spec_directory,
        "generation_seed": seed,
        "record_seed": record.get("seed"),
        "seed_applied": record.get("seed_applied"),
        "generation_status": record.get("status"),
        "failure_class": failure_class(record, worker_stage),
        "worker_failure_stage": worker_stage,
        "generation_record_path": str(record_path),
        "buildable": library is not None,
        "loadability": "not_checked",
        "binary_sha256": binary_hash,
        "recorded_binary_sha256": recorded_hash,
        "binary_hash_matches_record": binary_hash == recorded_hash if library else None,
        "source_sha256": source_hash,
        "build_attempts": len(record.get("attempts", [])),
        "repair_rounds": record.get("repair_rounds"),
        "api_calls": len(calls),
        "prompt_tokens": prompt_tokens,
        "completion_tokens": completion_tokens,
        "reasoning_tokens": reasoning_tokens,
        "total_tokens": call_tokens,
        "recorded_total_tokens": record.get("total_tokens"),
        "token_total_matches_record": call_tokens == record.get("total_tokens"),
        "completion_truncated_calls": sum(bool(call.get("completion_truncated")) for call in calls),
        "functional_returncode": (record.get("functional") or {}).get("returncode"),
        "first_failing_invariant": (record.get("functional") or {}).get("first_failing_invariant"),
    }


def summarize(units):
    groups = collections.defaultdict(list)
    for unit in units:
        groups[(unit["model_configuration"], unit["spec"])].append(unit)
    rows = []
    for (configuration, spec), values in sorted(groups.items()):
        buildable = [unit for unit in values if unit["buildable"]]
        tokens = [unit["total_tokens"] for unit in values]
        rows.append({
            "model_configuration": configuration,
            "spec": spec,
            "nominal_implementations": len(values),
            "buildable_implementations": len(buildable),
            "unique_binary_implementations": len({unit["binary_sha256"] for unit in buildable}),
            "unique_source_implementations": len({unit["source_sha256"] for unit in buildable
                                                   if unit["source_sha256"]}),
            "status_counts": dict(sorted(collections.Counter(
                unit["generation_status"] for unit in values).items())),
            "failure_classes": dict(sorted(collections.Counter(
                unit["failure_class"] for unit in values).items())),
            "build_attempt_histogram": dict(sorted(collections.Counter(
                unit["build_attempts"] for unit in values).items())),
            "repair_round_histogram": dict(sorted(collections.Counter(
                unit["repair_rounds"] for unit in values).items())),
            "prompt_tokens": sum(unit["prompt_tokens"] for unit in values),
            "completion_tokens": sum(unit["completion_tokens"] for unit in values),
            "reasoning_tokens": sum(unit["reasoning_tokens"] for unit in values),
            "total_tokens": sum(tokens),
            "total_tokens_mean": statistics.mean(tokens) if tokens else None,
            "total_tokens_sample_sd": statistics.stdev(tokens) if len(tokens) > 1 else None,
            "completion_truncated_calls": sum(unit["completion_truncated_calls"] for unit in values),
            "binary_hash_mismatches": sum(unit["binary_hash_matches_record"] is False
                                           for unit in values),
            "token_total_mismatches": sum(not unit["token_total_matches_record"] for unit in values),
        })
    return rows


def inventory(roots):
    units = []
    seen = set()
    for root in roots:
        for record_path in sorted(root.rglob("generation-record.json")):
            unit = unit_from_record(record_path)
            if unit["implementation_id"] in seen:
                raise ValueError(f"duplicate generation unit: {unit['implementation_id']}")
            seen.add(unit["implementation_id"])
            units.append(unit)
    units.sort(key=lambda unit: unit["implementation_id"])
    return {
        "schema_version": "qwen-new-generation-inventory-v1",
        "roots": [str(root) for root in roots],
        "nominal_implementations": len(units),
        "buildable_implementations": sum(unit["buildable"] for unit in units),
        "units": units,
        "model_spec_summary": summarize(units),
        "rules": {
            "seed": "Parsed from seed-N directory; requested_seed must agree when present.",
            "independence": "One generation unit per model configuration, specification, and seed.",
            "effective_count": "Unique verified binary hashes among buildable units; Linux ABI loadability is checked by the evaluator.",
            "missing": "API/build failures remain nominal units and are never converted to passes.",
        },
    }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root", type=Path, action="append", required=True)
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    roots = [root.resolve() for root in args.root]
    for root in roots:
        if not root.is_dir():
            parser.error(f"root is not a directory: {root}")
    result = inventory(roots)
    args.output.parent.mkdir(parents=True, exist_ok=True)
    args.output.write_text(json.dumps(result, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    print(json.dumps({key: result[key] for key in
                      ("nominal_implementations", "buildable_implementations")}, sort_keys=True))
    return 0 if result["nominal_implementations"] else 2


if __name__ == "__main__":
    raise SystemExit(main())
