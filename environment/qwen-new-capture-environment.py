#!/usr/bin/env python3
"""Capture allowlisted reproduction metadata without collecting credentials."""
import argparse
import datetime
import hashlib
import json
import os
from pathlib import Path
import platform
import shutil
import subprocess
import sys

ROOT = Path(__file__).resolve().parents[1]


def capture(command):
    if not command or not shutil.which(command[0]):
        return None
    try:
        completed = subprocess.run(command, capture_output=True, text=True, timeout=30)
    except (OSError, subprocess.TimeoutExpired) as exc:
        return {"error": str(exc)}
    return {"command": command, "returncode": completed.returncode,
            "stdout": completed.stdout.strip(), "stderr": completed.stderr.strip()}


def sha256(path):
    digest = hashlib.sha256()
    with open(path, "rb") as stream:
        for chunk in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path, default=ROOT / "runs" / "qwen-new-environment-lock.json")
    parser.add_argument("--path", action="append", default=[],
                        help="filesystem path to describe as LABEL=PATH")
    args = parser.parse_args()
    filesystems = []
    for item in args.path:
        label, separator, raw_path = item.partition("=")
        if not separator or not label or not raw_path:
            raise SystemExit(f"invalid --path {item!r}; expected LABEL=PATH")
        path = Path(raw_path)
        filesystems.append({"label": label, "path": str(path.resolve()),
                            "exists": path.exists(),
                            "stat": capture(["stat", "-f", "-c", "%T %s %b", str(path)]),
                            "mount": capture(["findmnt", "-T", str(path), "-n", "-o",
                                              "SOURCE,FSTYPE,OPTIONS"])})
    tracked = [ROOT / "harness" / "fault_shim.c", ROOT / "harness" / "run.py",
               ROOT / "harness" / "reference_tidekv.cpp", ROOT / "harness" / "tidekv.h",
               ROOT / "protocol" / "qwen-new-mechanism-study.md"]
    record = {
        "schema_version": 1,
        "captured_at_utc": datetime.datetime.now(datetime.timezone.utc).isoformat(),
        "platform": {"system": platform.system(), "release": platform.release(),
                     "version": platform.version(), "machine": platform.machine(),
                     "python": sys.version},
        "commands": {name: capture(command) for name, command in {
            "uname": ["uname", "-a"],
            "gcc": ["gcc", "--version"],
            "g++": ["g++", "--version"],
            "gcov": ["gcov", "--version"],
            "sqlite_pkg_config": ["pkg-config", "--modversion", "sqlite3"],
            "docker": ["docker", "version"],
            "git": ["git", "--version"],
        }.items()},
        "filesystems": filesystems,
        "inputs": {str(path.relative_to(ROOT)): sha256(path) for path in tracked if path.is_file()},
        "ci": {name: os.environ[name] for name in ("CI", "GITHUB_SHA", "GITHUB_WORKFLOW")
               if name in os.environ},
        "scope": "allowlisted environment metadata; no credentials or arbitrary environment capture",
    }
    args.output.parent.mkdir(parents=True, exist_ok=True)
    args.output.write_text(json.dumps(record, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    print(json.dumps(record, indent=2, sort_keys=True))


if __name__ == "__main__":
    main()
