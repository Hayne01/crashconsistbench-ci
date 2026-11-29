#!/usr/bin/env python3
"""Build a runtime-loaded, gcov-instrumented TideKV target and C++ fuzz driver."""
from __future__ import annotations

import argparse
import ctypes
import hashlib
import json
import os
from pathlib import Path
import platform
import shutil
import subprocess
import sys

HERE = Path(__file__).resolve().parent
ROOT = HERE.parent


def sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        for chunk in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def windows_short_path(path: Path) -> str:
    if os.name != "nt":
        return str(path.resolve())
    buffer = ctypes.create_unicode_buffer(32768)
    length = ctypes.windll.kernel32.GetShortPathNameW(str(path.resolve()), buffer, len(buffer))
    if length:
        return buffer.value
    return str(path.resolve())


def tool_version(executable: str) -> str:
    try:
        result = subprocess.run([executable, "--version"], capture_output=True, text=True, timeout=15)
        return (result.stdout or result.stderr).splitlines()[0]
    except (OSError, subprocess.SubprocessError, IndexError) as exc:
        return f"unavailable: {exc}"


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--source", type=Path, default=ROOT / "harness" / "reference_tidekv.cpp")
    parser.add_argument("--header", type=Path, default=ROOT / "harness" / "tidekv.h")
    parser.add_argument("--driver", type=Path, default=HERE / "qwen-new-fuzz-driver.cpp")
    parser.add_argument("--output-dir", type=Path, default=HERE / "qwen-new-build")
    parser.add_argument("--sanitize", choices=["none", "address", "undefined", "address,undefined"], default="none")
    parser.add_argument("--no-coverage", action="store_true")
    parser.add_argument("--gcc", default="g++")
    args = parser.parse_args()

    for required in (args.source, args.header, args.driver):
        if not required.is_file():
            parser.error(f"missing input: {required}")
    compiler = shutil.which(args.gcc)
    if not compiler:
        parser.error(f"compiler not found: {args.gcc}")
    args.output_dir.mkdir(parents=True, exist_ok=True)
    output = args.output_dir.resolve()
    # Never merge a previous invocation's counters into a new build/run.
    for stale_data in output.glob("*.gcda"):
        stale_data.unlink()

    suffix = ".exe" if os.name == "nt" else ""
    dll_suffix = ".dll" if os.name == "nt" else ".so"
    ref_object = output / "qwen-new-reference_tidekv.o"
    driver_object = output / "qwen-new-fuzz-driver.o"
    library = output / f"qwen-new-libtidekv-cov{dll_suffix}"
    driver = output / f"qwen-new-fuzz-driver{suffix}"
    metadata_path = output / "qwen-new-build.json"

    common = [compiler, "-std=c++17", "-O1", "-g", "-fno-omit-frame-pointer", "-Wall", "-Wextra"]
    if not args.no_coverage:
        common.append("--coverage")
    sanitizer_flags = []
    if args.sanitize != "none":
        sanitizer_flags = [f"-fsanitize={value}" for value in args.sanitize.split(",")]
    include = ["-I", windows_short_path(args.header.parent)]

    commands = [
        common + sanitizer_flags + include + ["-fPIC", "-c", windows_short_path(args.source), "-o", str(ref_object)],
        common + sanitizer_flags + include + ["-DQWEN_NEW_GCOV=1", "-c", windows_short_path(args.driver), "-o", str(driver_object)],
    ]
    library_command = [compiler, "-shared"]
    if not args.no_coverage:
        library_command.append("--coverage")
    library_command += sanitizer_flags + [windows_short_path(ref_object), "-o", windows_short_path(library)]
    if os.name != "nt":
        library_command += ["-Wl,-soname,libtidekv.so"]
    elif args.sanitize == "none":
        library_command += ["-static-libgcc", "-static-libstdc++", "-Wl,-Bstatic", "-lwinpthread", "-Wl,-Bdynamic"]
    commands.append(library_command)

    driver_command = common + sanitizer_flags + [windows_short_path(driver_object), "-o", windows_short_path(driver)]
    if os.name != "nt":
        driver_command += ["-ldl", "-Wl,-rpath,$ORIGIN"]
    elif args.sanitize == "none":
        driver_command += ["-static", "-static-libgcc", "-static-libstdc++"]
    commands.append(driver_command)

    logs: list[str] = []
    log_path = output / "qwen-new-build.log"
    for index, command in enumerate(commands, 1):
        rendered = subprocess.list2cmdline(command)
        logs.append(f"COMMAND {index}: {rendered}\nCWD: {output}\n")
        try:
            result = subprocess.run(command, cwd=output, capture_output=True, text=True, timeout=180)
        except (OSError, subprocess.SubprocessError) as exc:
            logs.append(f"ERROR: {exc}\n")
            log_path.write_text("".join(logs), encoding="utf-8")
            print(log_path.read_text(encoding="utf-8"), file=sys.stderr)
            return 2
        logs.append(f"EXIT: {result.returncode}\nSTDOUT:\n{result.stdout}\nSTDERR:\n{result.stderr}\n")
        log_path.write_text("".join(logs), encoding="utf-8")
        if result.returncode:
            print(log_path.read_text(encoding="utf-8"), file=sys.stderr)
            return result.returncode

    notes = sorted(str(path.resolve()) for path in output.glob("*.gcno")) if not args.no_coverage else []
    reference_notes = [str(ref_object.with_suffix(".gcno"))] if ref_object.with_suffix(".gcno").is_file() else notes
    metadata = {
        "schema": "qwen-new-instrumented-build/v1",
        "status": "ok",
        "platform": platform.platform(),
        "compiler": compiler,
        "compiler_version": tool_version(compiler),
        "gcov": shutil.which("gcov"),
        "gcov_version": tool_version("gcov"),
        "sanitizers": args.sanitize,
        "coverage_instrumented": not args.no_coverage,
        "source": str(args.source.resolve()),
        "source_sha256": sha256(args.source),
        "header": str(args.header.resolve()),
        "header_sha256": sha256(args.header),
        "driver_source": str(args.driver.resolve()),
        "driver_source_sha256": sha256(args.driver),
        "driver": str(driver),
        "driver_sha256": sha256(driver),
        "library": str(library),
        "library_sha256": sha256(library),
        "gcno_files": notes,
        "reference_gcno_files": reference_notes,
        "log": str(log_path),
        "commands": [subprocess.list2cmdline(command) for command in commands],
    }
    metadata_path.write_text(json.dumps(metadata, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    print(json.dumps({"status": "ok", "driver": str(driver), "library": str(library),
                      "metadata": str(metadata_path), "coverage_notes": len(notes)}, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
