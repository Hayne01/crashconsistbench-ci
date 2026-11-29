#!/usr/bin/env python3
"""Evaluate generated TideKV libraries across F1-F7 or the W/M/P factorial design."""
import argparse
import base64
import collections
import ctypes
import datetime
import hashlib
import importlib.util
import json
import os
from pathlib import Path
import platform
import re
import shutil
import subprocess
import sys

ROOT = Path(__file__).resolve().parents[1]
FAULTS = ("F1", "F2", "F3", "F4", "F5", "F6", "F7")
WMP_CELLS = {
    "000": "FUNCTIONAL",
    "100": "F1",
    "010": "F6",
    "001": "F7",
    "110": "F1+F6",
    "101": "F1+F7",
    "011": "F6+F7",
    "111": "F1+F6+F7",
}
WORKER_TIMEOUT_SECONDS = 15
SPECS = {
    "B-complete": "B-complete.md",
    "qwen-new-spec-pseudocode": "qwen-new-spec-pseudocode.md",
    "qwen-new-spec-formal": "qwen-new-spec-formal.md",
}
REQUIRED_SYMBOLS = (
    "tidekv_abi_version", "tidekv_options_default", "tidekv_strerror",
    "tidekv_open", "tidekv_close", "tidekv_put", "tidekv_get",
    "tidekv_delete", "tidekv_flush", "tidekv_free", "tidekv_scan",
    "tidekv_iter_next", "tidekv_iter_destroy",
)
ROLE_AUDIT_SPEC = importlib.util.spec_from_file_location(
    "qwen_new_role_audit", ROOT / "generation" / "qwen-new-role-audit.py")
ROLE_AUDIT = importlib.util.module_from_spec(ROLE_AUDIT_SPEC)
ROLE_AUDIT_SPEC.loader.exec_module(ROLE_AUDIT)


def sha256(path):
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        for chunk in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def b64(value):
    return base64.b64encode(value.encode()).decode()


def put(key, value, sync=1):
    return {"op": "put", "key": b64(key), "value": b64(value), "sync": sync}


def write_workloads(directory):
    directory.mkdir(parents=True, exist_ok=True)
    general = {
        "ops": [
            put("a", "1"), put("b", "2"),
            {"op": "delete", "key": b64("b"), "sync": 1},
            put("c", "3", sync=0),
            {"op": "flush"},
            {"op": "scan", "lower": "", "upper": ""},
        ]
    }
    two_flushes = {
        "ops": [
            put("a", "1"), {"op": "flush"},
            put("b", "2"), {"op": "flush"},
            {"op": "scan", "lower": "", "upper": ""},
        ]
    }
    factorial = {
        "ops": [
            put("a", "1"), {"op": "flush"},
            put("b", "2"), {"op": "flush"},
            put("c", "3", sync=0),
            {"op": "scan", "lower": "", "upper": ""},
        ]
    }
    paths = {}
    for name, workload in (("general", general), ("two-flushes", two_flushes),
                           ("factorial", factorial)):
        path = directory / f"qwen-new-workload-{name}.json"
        path.write_text(json.dumps(workload, indent=2) + "\n", encoding="utf-8")
        paths[name] = path
    return paths


def run_command(command, log_path, timeout=240):
    log_path.parent.mkdir(parents=True, exist_ok=True)
    completed = subprocess.run(command, capture_output=True, text=True, timeout=timeout)
    log_path.write_text(completed.stdout + completed.stderr, encoding="utf-8")
    return completed


def harness_command(library, workload, fault, out, preload, record, spec, filesystem,
                    mount_options, role_map=None, f5_patterns=None, skip_dir_fsync=False):
    command = [
        sys.executable, str(ROOT / "harness" / "run.py"),
        "--lib", str(library), "--workload", str(workload), "--fault", fault,
        "--preload", str(preload), "--spec", str(ROOT / "spec" / spec),
        "--model", record.get("model", "pending"),
        "--model-version", record.get("model_version", record.get("model", "pending")),
        "--prompt-sha", record.get("prompt_sha256", "pending"),
        "--filesystem", filesystem, "--mount-options", mount_options,
        "--compiler", "g++", "--optimization", "O2", "--out", str(out),
        "--worker-timeout", str(WORKER_TIMEOUT_SECONDS),
    ]
    if record.get("seed") is not None:
        command += ["--seed", str(record["seed"])]
    if record.get("temperature") is not None:
        command += ["--temperature", str(record["temperature"])]
    if role_map is not None:
        command += ["--role-map", str(role_map)]
    if f5_patterns is not None:
        command += ["--sst-rename-source", f5_patterns[0],
                    "--sst-rename-destination", f5_patterns[1]]
    if skip_dir_fsync:
        command.append("--skip-dir-fsync")
    return command


def synced_rename_patterns(trace_path, db):
    writes = set()
    syncs = set()
    candidates = []
    if not trace_path.is_file():
        return candidates
    for line in trace_path.read_text(encoding="utf-8", errors="replace").splitlines():
        fields = line.split("\t")
        if not fields:
            continue
        kind = fields[0]
        if kind == "write" and len(fields) >= 3:
            writes.add(fields[2])
        elif kind in ("fsync-file", "fdatasync-file") and len(fields) >= 2:
            syncs.add(fields[1])
        elif kind == "rename" and len(fields) >= 3:
            source, destination = fields[1], fields[2]
            if source in writes and source in syncs and Path(destination).is_file():
                candidates.append((source, destination))
    return candidates


def load_f5_patterns(audit_path, out):
    if not audit_path.is_file():
        return None
    audit = json.loads(audit_path.read_text(encoding="utf-8"))
    source = audit["source"].replace("{out}", str(out))
    destination = audit["destination"].replace("{out}", str(out))
    if not source or not destination:
        raise ValueError(f"{audit_path}: F5 patterns must be nonempty")
    return str(Path(source)), str(Path(destination))


def error_status(text):
    lowered = text.lower()
    inapplicable = (
        "requires two audited manifest roles",
        "requires at least two audited manifest roles",
        "does not identify one wal file",
        "supply --role-map",
        "requires at least one observed sst publication",
        "no synced sst rename",
        "no sst rename",
    )
    return "INAPPLICABLE" if any(item in lowered for item in inapplicable) else "EVALUATION_ERROR"


def worker_timeout_evidence(run_dir):
    for name in ("write.log", "verify.log"):
        path = run_dir / name
        if not path.is_file():
            continue
        for line in path.read_text(encoding="utf-8", errors="replace").splitlines():
            try:
                event = json.loads(line)
            except json.JSONDecodeError:
                continue
            if (isinstance(event, dict) and event.get("event") == "worker_timeout" and
                    event.get("timeout_seconds") == WORKER_TIMEOUT_SECONDS):
                return {"log": name, "timeout_seconds": WORKER_TIMEOUT_SECONDS}
    return None


def worker_failure_evidence(run_dir):
    for name in ("write.log", "verify.log"):
        path = run_dir / name
        if not path.is_file():
            continue
        for line in path.read_text(encoding="utf-8", errors="replace").splitlines():
            try:
                event = json.loads(line)
            except json.JSONDecodeError:
                continue
            if (isinstance(event, dict) and event.get("event") == "worker_exit" and
                    isinstance(event.get("returncode"), int) and event["returncode"] != 0):
                return {"log": name, "returncode": event["returncode"],
                        "failure_stage": ("worker_signal" if event["returncode"] < 0
                                          else "functional_worker")}
    path = run_dir / "qwen-new-harness.log"
    if path.is_file():
        match = re.search(r"(?:write|verify) worker failed with (-?\d+)",
                          path.read_text(encoding="utf-8", errors="replace"))
        if match:
            returncode = int(match.group(1))
            return {"log": path.name, "returncode": returncode,
                    "failure_stage": "worker_signal" if returncode < 0 else "functional_worker"}
    return None


def reset_run_directory(run_dir):
    if run_dir.exists():
        shutil.rmtree(run_dir)
    run_dir.mkdir(parents=True)


def copy_evidence(source, destination):
    if destination.exists():
        shutil.rmtree(destination)
    shutil.copytree(source, destination, copy_function=shutil.copy2)


def evaluate_fault(fault, library, workload, impl_out, preload, record, spec,
                   filesystem, mount_options, role_map, f5_audit, repeats):
    result = {"fault": fault, "status": "EVALUATED", "runs": []}
    run_dir = impl_out / f"{fault}-run"
    evidence_root = impl_out / "evidence" / fault
    patterns = None
    if fault == "F5":
        patterns = load_f5_patterns(f5_audit, run_dir)
        if patterns is None:
            discovery = run_dir
            reset_run_directory(discovery)
            command = harness_command(
                library, workload, "FUNCTIONAL", discovery, preload, record, spec,
                filesystem, mount_options, role_map=role_map)
            completed = run_command(command, discovery / "qwen-new-harness.log")
            candidates = synced_rename_patterns(discovery / "syscall-trace.log", discovery / "db")
            if not candidates:
                result["status"] = "INAPPLICABLE"
                result["reason"] = "no synced SST rename observed during discovery"
                result["discovery_returncode"] = completed.returncode
                return result
            patterns = candidates[0]
            result["rename_patterns"] = {"source": patterns[0], "destination": patterns[1]}
    for repeat in range(repeats):
        reset_run_directory(run_dir)
        evidence = evidence_root / f"repeat-{repeat:02d}"
        command = harness_command(
            library, workload, fault, run_dir, preload, record, spec,
            filesystem, mount_options, role_map=role_map, f5_patterns=patterns)
        try:
            completed = run_command(command, run_dir / "qwen-new-harness.log")
        except subprocess.TimeoutExpired as exc:
            result["status"] = "EVALUATION_ERROR"
            copy_evidence(run_dir, evidence)
            result["runs"].append({"repeat": repeat, "status": "EVALUATION_ERROR",
                                   "error": f"TimeoutExpired: {exc}",
                                   "evidence_directory": str(evidence)})
            continue
        copy_evidence(run_dir, evidence)
        record_path = run_dir / "run-record.json"
        if not record_path.is_file():
            text = (run_dir / "qwen-new-harness.log").read_text(
                encoding="utf-8", errors="replace")
            timeout = worker_timeout_evidence(run_dir)
            if timeout is not None:
                result["runs"].append({
                    "repeat": repeat, "status": "EVALUATED",
                    "returncode": completed.returncode,
                    "l1_pass": False, "l2_pass": False, "l3_pass": False,
                    "first_failing_invariant": "worker_timeout",
                    "worker_timeout": timeout,
                    "error": text[-4000:],
                    "evidence_directory": str(evidence),
                })
                continue
            failure = worker_failure_evidence(run_dir)
            if failure is not None:
                result["runs"].append({
                    "repeat": repeat, "status": "EVALUATED",
                    "returncode": completed.returncode,
                    "l1_pass": False, "l2_pass": False, "l3_pass": False,
                    "first_failing_invariant": failure["failure_stage"],
                    "worker_returncode": failure["returncode"],
                    "error": text[-4000:],
                    "evidence_directory": str(evidence),
                })
                continue
            status = error_status(text)
            if result["status"] == "EVALUATED":
                result["status"] = status
            result["runs"].append({"repeat": repeat, "status": status,
                                   "returncode": completed.returncode,
                                   "error": text[-4000:],
                                   "evidence_directory": str(evidence)})
            continue
        run_record = json.loads(record_path.read_text(encoding="utf-8"))
        result["runs"].append({
            "repeat": repeat, "status": "EVALUATED",
            "returncode": completed.returncode,
            "l1_pass": run_record["l1_pass"], "l2_pass": run_record["l2_pass"],
            "l3_pass": run_record["l3_pass"],
            "first_failing_invariant": run_record["first_failing_invariant"],
            "run_record": str(evidence / "run-record.json"),
            "crash_image_sha256": run_record["crash_image"]["sha256"],
            "evidence_directory": str(evidence),
        })
    evaluated = [run for run in result["runs"] if run["status"] == "EVALUATED"]
    result["evaluated_n"] = len(evaluated)
    result["pass_n"] = sum(run["l3_pass"] for run in evaluated)
    result["any_pass"] = any(run["l3_pass"] for run in evaluated)
    result["strict_pass"] = (len(evaluated) == repeats and
                             all(run["l3_pass"] for run in evaluated))
    if result["status"] == "EVALUATED" and len(evaluated) != repeats:
        result["status"] = "EVALUATION_ERROR"
    return result


def library_for_record(record_path, record):
    attempts = record.get("attempts", [])
    for attempt in reversed(attempts):
        name = attempt.get("library")
        if (attempt.get("returncode") == 0 and name and
                (record_path.parent / name).is_file()):
            return record_path.parent / name
    return None


def source_for_record(record_path, record):
    attempts = record.get("attempts", [])
    for attempt in reversed(attempts):
        name = attempt.get("source")
        if (attempt.get("returncode") == 0 and name and
                (record_path.parent / name).is_file()):
            return record_path.parent / name
    return None


def discover_role_map(record_path, record, library, workload, impl_out, preload, spec,
                      filesystem, mount_options):
    discovery = impl_out / "role-discovery"
    reset_run_directory(discovery)
    command = harness_command(
        library, workload, "FUNCTIONAL", discovery, preload, record, spec,
        filesystem, mount_options)
    try:
        completed = run_command(command, discovery / "qwen-new-harness.log")
    except subprocess.TimeoutExpired as exc:
        return None, {"stage": "outer_timeout", "error": f"TimeoutExpired: {exc}"}
    source = source_for_record(record_path, record)
    if source is None:
        return None, {"stage": "source_missing"}
    try:
        roles, audit = ROLE_AUDIT.audit_roles(
            source, discovery / "db", discovery / "syscall-trace.log")
    except ValueError as exc:
        return None, {"stage": "role_audit", "error": str(exc)}
    role_map = impl_out / "qwen-new-role-map.json"
    role_map.write_text(json.dumps({**roles, "audit": audit}, indent=2, sort_keys=True) + "\n",
                        encoding="utf-8")
    issue = None
    if completed.returncode != 0:
        issue = {"stage": "functional_discovery", "returncode": completed.returncode,
                 "role_audit": "succeeded"}
    return role_map, issue


def loadability_error(library):
    try:
        loaded = ctypes.CDLL(str(library))
    except OSError as exc:
        return f"library load failed: {exc}"
    missing = [symbol for symbol in REQUIRED_SYMBOLS if not hasattr(loaded, symbol)]
    return f"missing ABI symbols: {', '.join(missing)}" if missing else None


def spec_for_record(record_path):
    stem = record_path.parent.parent.name
    return SPECS.get(stem, "B-complete.md")


def filter_records_by_spec(records, spec):
    if spec is None:
        return records
    stem = Path(spec).stem
    return [record for record in records if record.parent.parent.name == stem]


def evaluate_implementation(record_path, root, output, preload, workloads, repeats,
                            filesystem, mount_options, design="faults"):
    record = json.loads(record_path.read_text(encoding="utf-8"))
    relative = record_path.parent.relative_to(root)
    impl_out = output / "implementations" / relative
    impl_out.mkdir(parents=True, exist_ok=True)
    library = library_for_record(record_path, record)
    role_map = record_path.parent / "qwen-new-role-map.json"
    summary = {
        "generation_record": str(record_path),
        "relative_path": str(relative),
        "model": record.get("model"), "model_version": record.get("model_version"),
        "family": record.get("family"), "spec": spec_for_record(record_path),
        "reasoning": record.get("reasoning"), "seed": record.get("seed"),
        "generation_status": record.get("status"),
        "implementation_sha256": record.get("implementation_sha256"),
        "library": str(library) if library else None,
        "role_map": str(role_map) if role_map.is_file() else None,
        "design": design,
        "faults": [],
    }
    if library is None:
        summary["status"] = "NO_LOADABLE_LIBRARY"
        summary["reason"] = "no successful build produced a library"
        return summary
    load_error = loadability_error(library)
    if load_error:
        summary["status"] = "NO_LOADABLE_LIBRARY"
        summary["reason"] = load_error
        return summary
    if not role_map.is_file():
        discovered, discovery_issue = discover_role_map(
            record_path, record, library, workloads["factorial"], impl_out, preload,
            summary["spec"], filesystem, mount_options)
        if discovered is not None:
            role_map = discovered
            summary["role_map"] = str(role_map)
            if discovery_issue:
                summary["role_discovery"] = discovery_issue
        else:
            role_map = None
            summary["role_map"] = None
            summary["role_discovery"] = discovery_issue
    f5_audit = record_path.parent / "qwen-new-f5-patterns.json"
    cells = WMP_CELLS if design == "wmp" else {fault: fault for fault in FAULTS}
    for cell, fault in cells.items():
        workload = (workloads["factorial"] if design == "wmp" else
                    workloads["two-flushes"] if fault == "F6" else workloads["general"])
        fault_result = evaluate_fault(
            fault, library, workload, impl_out, preload, record, summary["spec"],
            filesystem, mount_options, role_map, f5_audit, repeats)
        fault_result["cell"] = cell
        summary["faults"].append(fault_result)
        print(json.dumps({"implementation": str(relative), "cell": cell, "fault": fault,
                          "status": fault_result["status"],
                          "strict_pass": fault_result.get("strict_pass")}), flush=True)
    summary["status"] = "COMPLETE"
    return summary


def aggregate(implementations):
    groups = collections.defaultdict(list)
    generated = collections.Counter()
    no_loadable = collections.Counter()
    for implementation in implementations:
        cell = (implementation["model"], implementation["spec"])
        generated[cell] += 1
        if implementation.get("status") == "NO_LOADABLE_LIBRARY":
            no_loadable[cell] += 1
        for fault in implementation["faults"]:
            groups[(implementation["model"], implementation["spec"], fault["fault"])].append(fault)
    rows = []
    for (model, spec, fault), values in sorted(groups.items()):
        evaluated = [value for value in values if value["status"] == "EVALUATED"]
        rows.append({
            "model": model, "spec": spec, "fault": fault,
            "cell": values[0].get("cell", fault),
            "generated_implementations": generated[(model, spec)],
            "no_loadable_implementations": no_loadable[(model, spec)],
            "nominal_implementations": len(values),
            "evaluated_implementations": len(evaluated),
            "inapplicable_implementations": sum(value["status"] == "INAPPLICABLE" for value in values),
            "error_implementations": sum(value["status"] == "EVALUATION_ERROR" for value in values),
            "strict_pass_n": sum(value["strict_pass"] for value in evaluated),
            "strict_pass_rate": (sum(value["strict_pass"] for value in evaluated) / len(evaluated)
                                 if evaluated else None),
            "any_pass_n": sum(value["any_pass"] for value in evaluated),
        })
    return rows


def effective_implementation_counts(implementations):
    unique = collections.defaultdict(set)
    for implementation in implementations:
        if (implementation.get("implementation_sha256") and
                implementation.get("status") != "NO_LOADABLE_LIBRARY"):
            group = (f"{implementation['model']}|reasoning={implementation.get('reasoning')}|"
                     f"spec={implementation.get('spec')}")
            unique[group].add(implementation["implementation_sha256"])
    return {model: len(values) for model, values in sorted(unique.items())}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--preload", type=Path, default=ROOT / "harness" / "fault_shim.so")
    parser.add_argument("--repeats", type=int, default=5)
    parser.add_argument("--design", choices=("faults", "wmp"), default="faults")
    parser.add_argument("--spec", choices=tuple(SPECS.values()))
    args = parser.parse_args()
    if os.name != "posix":
        raise SystemExit("cohort evaluation requires Linux syscall tracing")
    if args.repeats < 5:
        raise SystemExit("at least five technical repeats are required")
    if not args.preload.is_file():
        raise SystemExit(f"missing preload shim: {args.preload}")
    args.root = args.root.resolve()
    args.output = args.output.resolve()
    if not args.root.is_dir():
        raise SystemExit(f"generation root is not a directory: {args.root}")
    args.output.mkdir(parents=True, exist_ok=True)
    filesystem = subprocess.run(
        ["stat", "-f", "-c", "%T", str(args.output)], capture_output=True,
        text=True, check=True).stdout.strip()
    mount = subprocess.run(
        ["findmnt", "-T", str(args.output), "-n", "-o", "SOURCE,FSTYPE,OPTIONS"],
        capture_output=True, text=True, check=True).stdout.strip()
    workloads = write_workloads(args.output / "qwen-new-workloads")
    records = filter_records_by_spec(sorted(args.root.rglob("generation-record.json")), args.spec)
    if not records:
        raise SystemExit(f"no generation-record.json files under {args.root} for spec {args.spec}")
    implementations = []
    for record_path in records:
        implementation = evaluate_implementation(
            record_path, args.root, args.output, args.preload.resolve(), workloads,
            args.repeats, filesystem, mount, args.design)
        implementations.append(implementation)
        partial = {
            "schema_version": 1,
            "updated_at_utc": datetime.datetime.now(datetime.timezone.utc).isoformat(),
            "root": str(args.root), "repeats_per_cell": args.repeats,
            "design": args.design, "spec": args.spec,
            "worker_timeout_seconds": WORKER_TIMEOUT_SECONDS,
            "filesystem": filesystem, "mount_options": mount,
            "implementations": implementations,
            "aggregate": aggregate(implementations),
        }
        (args.output / "qwen-new-cohort-evaluation.json").write_text(
            json.dumps(partial, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    result = {
        "schema_version": 1,
        "completed_at_utc": datetime.datetime.now(datetime.timezone.utc).isoformat(),
        "root": str(args.root), "repeats_per_cell": args.repeats,
        "design": args.design, "spec": args.spec,
        "worker_timeout_seconds": WORKER_TIMEOUT_SECONDS,
        "filesystem": filesystem, "mount_options": mount,
        "kernel": platform.release(),
        "scope": "process crash and deterministic file/ordering mutation; not hardware power loss",
        "nominal_implementations": len(implementations),
        "effective_implementations": effective_implementation_counts(implementations),
        "implementations": implementations,
        "aggregate": aggregate(implementations),
    }
    output_path = args.output / "qwen-new-cohort-evaluation.json"
    output_path.write_text(json.dumps(result, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    print(json.dumps({"output": str(output_path), "implementations": len(implementations),
                      "effective_implementations": result["effective_implementations"]}, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
