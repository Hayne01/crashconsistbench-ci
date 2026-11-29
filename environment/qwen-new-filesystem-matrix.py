#!/usr/bin/env python3
"""Run reference process-crash controls on explicitly supplied filesystem mounts."""
import argparse
import base64
import datetime
import json
import os
from pathlib import Path
import platform
import shutil
import subprocess
import sys
import tempfile

ROOT = Path(__file__).resolve().parents[1]


def run(command, env=None):
    return subprocess.run(command, capture_output=True, text=True, timeout=120, env=env)


def describe(path):
    stat = run(["stat", "-f", "-c", "%T", str(path)])
    mount = run(["findmnt", "-T", str(path), "-n", "-o", "SOURCE,FSTYPE,OPTIONS"])
    filesystem = stat.stdout.strip() if stat.returncode == 0 else "unknown"
    if filesystem == "ext2/ext3":
        filesystem = "ext4-compatible"
    return filesystem, mount.stdout.strip() if mount.returncode == 0 else "unknown"


def workload(path):
    ops = []
    for index, key in enumerate((b"a", b"b", b"c")):
        ops.append({"op": "put", "key": base64.b64encode(key).decode(),
                    "value": base64.b64encode(bytes([index, 0, 255])).decode(), "sync": 1})
    ops.append({"op": "delete", "key": base64.b64encode(b"b").decode(), "sync": 1})
    ops.append({"op": "flush"})
    ops.append({"op": "scan", "lower": "", "upper": ""})
    path.write_text(json.dumps({"ops": ops}), encoding="utf-8")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--target", action="append", required=True,
                        help="LABEL=PATH; PATH must already be on the intended filesystem")
    parser.add_argument("--library", type=Path, default=ROOT / "harness" / "libtidekv.so")
    parser.add_argument("--preload", type=Path, default=ROOT / "harness" / "fault_shim.so")
    parser.add_argument("--repeats", type=int, default=5)
    parser.add_argument("--output", type=Path, default=ROOT / "runs" / "qwen-new-filesystem-matrix.json")
    args = parser.parse_args()
    if os.name != "posix":
        raise SystemExit("filesystem matrix requires Linux syscall tracing")
    if args.repeats < 5:
        raise SystemExit("at least five technical repeats are required")
    if not args.library.is_file() or not args.preload.is_file():
        raise SystemExit("build libtidekv.so and fault_shim.so before running the matrix")
    args.output = args.output.resolve()
    output_root = args.output.parent / "qwen-new-filesystem-matrix-runs"
    output_root.mkdir(parents=True, exist_ok=True)
    matrix = {"schema_version": 1,
              "captured_at_utc": datetime.datetime.now(datetime.timezone.utc).isoformat(),
              "kernel": platform.release(), "repeats_per_cell": args.repeats,
              "scope": "process crash and deterministic ordering injection; not hardware power loss",
              "targets": []}
    for target in args.target:
        label, separator, raw_path = target.partition("=")
        if not separator or not label or not raw_path:
            raise SystemExit(f"invalid --target {target!r}; expected LABEL=PATH")
        path = Path(raw_path)
        if not path.is_dir():
            raise SystemExit(f"target does not exist or is not a directory: {path}")
        filesystem, mount = describe(path)
        target_record = {"label": label, "path": str(path.resolve()),
                         "filesystem": filesystem, "mount": mount,
                         "durable_claim_allowed": filesystem not in ("tmpfs", "unknown"),
                         "cells": {}}
        work_root = Path(tempfile.mkdtemp(prefix="qwen-new-ccb-matrix-", dir=path))
        workload_path = output_root / f"{label}-workload.json"
        workload(workload_path)
        for fault in ("F5", "F7"):
            runs = []
            for repeat in range(args.repeats):
                out = work_root / f"{fault}-{repeat}"
                evidence = output_root / f"{label}-{fault}-{repeat}"
                command = [sys.executable, str(ROOT / "harness" / "run.py"),
                           "--lib", str(args.library.resolve()), "--workload", str(workload_path),
                           "--fault", fault, "--preload", str(args.preload.resolve()),
                           "--filesystem", filesystem, "--mount-options", mount,
                           "--compiler", "g++", "--optimization", "O2",
                           "--seed", str(repeat), "--out", str(out)]
                if fault == "F5":
                    command += ["--sst-rename-source", str(out.resolve() / "db" / "flush-*.sst.tmp"),
                                "--sst-rename-destination", str(out.resolve() / "db" / "flush-*.sst")]
                completed = run(command)
                record_path = out / "run-record.json"
                if not record_path.is_file():
                    raise RuntimeError(f"{label}/{fault}/{repeat}: no run record\n"
                                       f"{completed.stdout}\n{completed.stderr}")
                record = json.loads(record_path.read_text(encoding="utf-8"))
                if evidence.exists():
                    shutil.rmtree(evidence)
                shutil.copytree(out, evidence, copy_function=shutil.copy2)
                runs.append({"repeat": repeat, "returncode": completed.returncode,
                             "l1_pass": record["l1_pass"], "l2_pass": record["l2_pass"],
                             "l3_pass": record["l3_pass"],
                             "first_failing_invariant": record["first_failing_invariant"],
                             "run_record": str((evidence / "run-record.json").relative_to(ROOT)),
                             "crash_image_sha256": record["crash_image"]["sha256"]})
            passed = sum(item["l3_pass"] for item in runs)
            target_record["cells"][fault] = {"pass_n": passed, "n": len(runs),
                                              "pass_rate": passed / len(runs), "runs": runs}
        negative = work_root / "F7-negative"
        negative_evidence = output_root / f"{label}-F7-negative"
        completed = run([sys.executable, str(ROOT / "harness" / "run.py"),
                         "--lib", str(args.library.resolve()), "--workload", str(workload_path),
                         "--fault", "F7", "--preload", str(args.preload.resolve()),
                         "--skip-dir-fsync", "--filesystem", filesystem,
                         "--mount-options", mount, "--compiler", "g++",
                         "--optimization", "O2", "--out", str(negative)])
        negative_record = json.loads((negative / "run-record.json").read_text(encoding="utf-8"))
        if negative_evidence.exists():
            shutil.rmtree(negative_evidence)
        shutil.copytree(negative, negative_evidence, copy_function=shutil.copy2)
        target_record["negative_control"] = {
            "returncode": completed.returncode, "l3_pass": negative_record["l3_pass"],
            "first_failing_invariant": negative_record["first_failing_invariant"],
            "run_record": str((negative_evidence / "run-record.json").relative_to(ROOT))}
        if target_record["negative_control"]["l3_pass"]:
            raise RuntimeError(f"{label}: F7 negative control unexpectedly passed")
        shutil.rmtree(work_root)
        matrix["targets"].append(target_record)
    args.output.write_text(json.dumps(matrix, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    print(json.dumps(matrix, indent=2, sort_keys=True))


if __name__ == "__main__":
    main()
