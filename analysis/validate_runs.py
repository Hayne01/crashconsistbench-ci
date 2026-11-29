#!/usr/bin/env python3
import argparse
import hashlib
import json
from pathlib import Path

import jsonschema

ROOT = Path(__file__).resolve().parents[1]
METADATA_FIELDS = ("model", "model_version", "prompt_sha256", "filesystem",
                   "mount_options", "compiler", "optimization")


def file_sha256(path):
    digest = hashlib.sha256()
    with open(path, "rb") as stream:
        for chunk in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def validate_crash_image(run_dir, record):
    errors = []
    image = record.get("crash_image")
    if record.get("record_schema_version", 1) < 2:
        return ["record_schema_version 2 with a frozen crash image is required"]
    if not isinstance(image, dict):
        return ["missing crash image descriptor"]
    directory = (run_dir / image["directory"]).resolve()
    manifest_path = (run_dir / image["manifest"]).resolve()
    if run_dir.resolve() not in directory.parents or run_dir.resolve() not in manifest_path.parents:
        return ["crash image path escapes the run directory"]
    if not directory.is_dir() or not manifest_path.is_file():
        return ["missing crash image directory or manifest"]
    try:
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
        entries = manifest["files"]
        payload = json.dumps(entries, sort_keys=True, separators=(",", ":")).encode()
        if hashlib.sha256(payload).hexdigest() != image["sha256"]:
            errors.append("crash image descriptor digest does not match its manifest")
        if len(entries) != image["file_count"]:
            errors.append("crash image file count does not match its manifest")
        actual = sorted(path.relative_to(directory).as_posix()
                        for path in directory.rglob("*") if path.is_file())
        recorded = sorted(entry["path"] for entry in entries)
        if actual != recorded:
            errors.append("crash image file set does not match its manifest")
        for entry in entries:
            path = (directory / entry["path"]).resolve()
            if directory not in path.parents:
                errors.append("crash image manifest path escapes its directory")
                continue
            if not path.is_file() or path.stat().st_size != entry["size"]:
                errors.append(f"crash image size mismatch: {entry['path']}")
            elif file_sha256(path) != entry["sha256"]:
                errors.append(f"crash image hash mismatch: {entry['path']}")
    except (OSError, ValueError, KeyError, TypeError) as exc:
        errors.append(f"invalid crash image manifest: {exc}")
    return errors


def validate_seeded_defects(path):
    errors = []
    try:
        result = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        return [f"{path}: invalid seeded-defect result: {exc}"]
    if result.get("reference_source_unchanged") is not True:
        errors.append(f"{path}: reference source changed during calibration")
    if result.get("reference_source_sha256_before") != result.get("reference_source_sha256_after"):
        errors.append(f"{path}: reference source hash changed during calibration")
    mutations = result.get("mutations")
    if not isinstance(mutations, list):
        return errors + [f"{path}: mutations must be an array"]
    expected_ids = {f"S{index}" for index in range(1, 11)}
    actual_ids = [record.get("id") for record in mutations if isinstance(record, dict)]
    if len(actual_ids) != 10 or set(actual_ids) != expected_ids:
        errors.append(f"{path}: expected exactly one record for each S1-S10 mutant")
    valid_detections = 0
    counts = {"DETECTED": 0, "NOT_EVALUATED": 0, "SKIP": 0, "ERROR": 0}
    for record in mutations:
        if not isinstance(record, dict):
            errors.append(f"{path}: mutation record must be an object")
            continue
        mutation_id = record.get("id", "?")
        status = record.get("status")
        if status in counts:
            counts[status] += 1
        else:
            errors.append(f"{path}: {mutation_id}: invalid status {status!r}")
        detected = record.get("detected") is True
        if status == "DETECTED":
            if not detected:
                errors.append(f"{path}: {mutation_id}: DETECTED without detected=true")
            if (record.get("control_passed") is not True or record.get("mutant_failed") is not True
                    or record.get("first_failing_invariant") != record.get("expected_first_failing_invariant")):
                errors.append(f"{path}: {mutation_id}: invalid detection evidence")
            else:
                valid_detections += 1
        elif detected:
            errors.append(f"{path}: {mutation_id}: non-detected status has detected=true")
        build = record.get("build")
        if isinstance(build, dict) and build.get("returncode") != 0:
            errors.append(f"{path}: {mutation_id}: mutant build failed")
        observed = record.get("observed_result")
        if isinstance(observed, dict):
            control = observed.get("control")
            mutant = observed.get("mutant")
            if mutation_id not in ("S1", "S2"):
                if isinstance(control, dict) and record.get("control_passed") != control.get("passed"):
                    errors.append(f"{path}: {mutation_id}: control_passed contradicts observed control")
                if isinstance(mutant, dict) and record.get("mutant_failed") != (not mutant.get("passed")):
                    errors.append(f"{path}: {mutation_id}: mutant_failed contradicts observed mutant")
            if mutation_id == "S4":
                for label, observed_record in (("control", control), ("mutant", mutant)):
                    evidence = observed_record.get("evidence") if isinstance(observed_record, dict) else None
                    if not isinstance(evidence, dict):
                        continue
                    versions = evidence.get("manifest_versions")
                    state = evidence.get("state_oracle")
                    if not isinstance(versions, list) or not isinstance(state, dict):
                        continue
                    evidence_passed = (
                        sorted(versions) == [3, 4]
                        and evidence.get("recovered_flush_watermark") == evidence.get("expected_flush_watermark")
                        and all(state.get(key) is True for key in ("l1_pass", "l2_pass", "l3_pass"))
                    )
                    if observed_record.get("passed") != evidence_passed:
                        errors.append(f"{path}: S4: {label} passed flag contradicts its evidence")
            if mutation_id == "S2" and status == "DETECTED":
                f2 = record.get("f2_dirty_page_loss")
                results = f2.get("results", {}) if isinstance(f2, dict) else {}
                f2_control = results.get("control", {}).get("record") if isinstance(results, dict) else None
                f2_mutant = results.get("mutant", {}).get("record") if isinstance(results, dict) else None
                if not isinstance(f2_control, dict) or not isinstance(f2_mutant, dict):
                    errors.append(f"{path}: S2: DETECTED without F2 run records")
                else:
                    control_model = f2_control.get("mutation", {}).get("details", {}).get("model")
                    mutant_details = f2_mutant.get("mutation", {}).get("details", {})
                    if (f2_control.get("l3_pass") is not True or
                            f2_mutant.get("l3_pass") is not False or
                            f2_mutant.get("first_failing_invariant") != "lost_acknowledged_write" or
                            control_model != "append_only_wal_volatile_dirty_page_loss" or
                            mutant_details.get("model") != "append_only_wal_volatile_dirty_page_loss" or
                            mutant_details.get("discarded_bytes", 0) <= 0):
                        errors.append(f"{path}: S2: F2 evidence contradicts detected lost acknowledged write")
    expected_summary = {
        "total": len(mutations),
        "valid_detections": valid_detections,
        "detected": counts["DETECTED"],
        "not_evaluated": counts["NOT_EVALUATED"],
        "skipped": counts["SKIP"],
        "errors": counts["ERROR"],
        "status": "COMPLETE" if len(mutations) == 10 and valid_detections == 10 else "PARTIAL",
    }
    if result.get("summary") != expected_summary:
        errors.append(f"{path}: summary does not match mutation records")
    if result.get("status") != expected_summary["status"]:
        errors.append(f"{path}: top-level status does not match mutation records")
    return errors


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--runs", default=str(ROOT / "runs"))
    parser.add_argument("--seeded-defects", action="append", default=[])
    parser.add_argument("--allow-pending", action="store_true")
    args = parser.parse_args()
    schema = json.loads((ROOT / "harness" / "run-record.schema.json").read_text(encoding="utf-8"))
    records = sorted(Path(args.runs).glob("**/run-record.json"))
    errors = []
    if not records and not args.seeded_defects:
        errors.append(f"{args.runs}: no run records found")
    run_ids = set()
    for path in records:
        try:
            record = json.loads(path.read_text(encoding="utf-8"))
            jsonschema.validate(record, schema)
        except (OSError, ValueError, jsonschema.ValidationError) as exc:
            errors.append(f"{path}: {exc}")
            continue
        run_id = record["run_id"]
        if record["verify_returncode"] != 0:
            errors.append(f"{path}: verification worker exited with {record['verify_returncode']}")
        if run_id in run_ids:
            errors.append(f"{path}: duplicate run_id {run_id}")
        run_ids.add(run_id)
        errors.extend(f"{path}: {error}" for error in validate_crash_image(path.parent, record))
        if not args.allow_pending:
            for field in METADATA_FIELDS:
                if record[field] in ("", "pending", None):
                    errors.append(f"{path}: unresolved metadata field {field}")
        for log in record["raw_logs"]:
            log_path = Path(log)
            if not log_path.is_absolute():
                log_path = path.parent / log_path
            if not log_path.is_file():
                errors.append(f"{path}: missing raw log {log}")
            elif log_path.stat().st_size == 0:
                errors.append(f"{path}: empty raw log {log}")
        details = record["oracle_details"]
        for level in (2, 3):
            if record[f"l{level}_pass"] and not details.get(f"l{level}_evaluated"):
                errors.append(f"{path}: L{level} pass without evaluation")
        if record["filesystem"] == "tmpfs" and "tmpfs negative control; no durable-storage claim" not in (record.get("note") or ""):
            errors.append(f"{path}: tmpfs cannot support durable-storage claims")
    for seeded_path in args.seeded_defects:
        errors.extend(validate_seeded_defects(Path(seeded_path)))
    if errors:
        print("\n".join(errors))
        return 1
    print(f"validated {len(records)} run records and {len(args.seeded_defects)} seeded-defect results")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
