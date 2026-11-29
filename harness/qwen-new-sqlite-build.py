#!/usr/bin/env python3
"""Build qwen-new-sqlite-adapter with the system SQLite shared library."""
import argparse
import datetime
import hashlib
import json
import os
from pathlib import Path
import platform
import re
import shutil
import subprocess

HERE = Path(__file__).resolve().parent
SOURCE = HERE / "qwen-new-sqlite-adapter.cpp"
HEADER = HERE / "tidekv.h"


def sha256(path):
    digest = hashlib.sha256()
    with open(path, "rb") as stream:
        for chunk in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def run_capture(command):
    completed = subprocess.run(command, check=True, text=True, capture_output=True)
    return completed.stdout.strip()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--compiler", help="g++ executable (default: g++ on PATH)")
    parser.add_argument("--target", choices=("auto", "windows", "linux"), default="auto")
    args = parser.parse_args()
    host = "windows" if os.name == "nt" else "linux"
    target = host if args.target == "auto" else args.target
    compiler = args.compiler or shutil.which("g++")
    if not compiler:
        raise SystemExit("g++ not found; pass --compiler or add MSYS2 UCRT64/bin to PATH")
    pkg_config = shutil.which("pkg-config")
    if not pkg_config:
        raise SystemExit("pkg-config not found; install the MSYS2 sqlite3 development package")
    prefix = Path(run_capture([pkg_config, "--variable=prefix", "sqlite3"]))
    include_dir = Path(run_capture([pkg_config, "--variable=includedir", "sqlite3"]))
    lib_dir = Path(run_capture([pkg_config, "--variable=libdir", "sqlite3"]))
    sqlite_header = include_dir / "sqlite3.h"
    sqlite_shared = lib_dir / ("sqlite3.dll" if target == "windows" else "libsqlite3.so")
    sqlite_library = sqlite_shared if target == "linux" else lib_dir / "libsqlite3.a"
    for required in (SOURCE, HEADER, sqlite_header, sqlite_library):
        if not required.is_file():
            raise SystemExit(f"Required build input not found: {required}")
    text = sqlite_header.read_text(encoding="utf-8", errors="replace")
    version_match = re.search(r'^#define SQLITE_VERSION\s+"([^"]+)"', text, re.MULTILINE)
    source_match = re.search(r'^#define SQLITE_SOURCE_ID\s+"([^"]+)"', text, re.MULTILINE)
    if not version_match or not source_match:
        raise SystemExit("Could not read SQLITE_VERSION/SQLITE_SOURCE_ID from sqlite3.h")

    windows = target == "windows"
    output = HERE / ("qwen-new-sqlite-adapter.dll" if windows else "qwen-new-sqlite-adapter.so")
    command = [str(compiler), "-std=c++17", "-O2", "-Wall", "-Wextra", "-Wpedantic",
               "-fvisibility=hidden", "-shared", f"-I{include_dir}", str(SOURCE),
               "-o", str(output), str(sqlite_library)]
    if windows:
        # Fully static MinGW runtimes let ordinary Windows Python load the DLL
        # without adding MSYS2 UCRT64/bin to PATH.
        command += ["-static", "-Wl,--no-insert-timestamp"]
    else:
        command += ["-fPIC", "-pthread", "-ldl", "-lm"]
    print("+", subprocess.list2cmdline(command), flush=True)
    subprocess.run(command, check=True)

    metadata = {
        "schema_version": 1,
        "built_at_utc": datetime.datetime.now(datetime.timezone.utc).isoformat(),
        "target": target,
        "host_platform": platform.platform(),
        "source": str(SOURCE),
        "source_sha256": sha256(SOURCE),
        "header": str(HEADER),
        "header_sha256": sha256(HEADER),
        "compiler": str(compiler),
        "compiler_version": run_capture([str(compiler), "--version"]),
        "command": command,
        "output": str(output),
        "output_sha256": sha256(output),
        "sqlite": {
            "version": version_match.group(1),
            "source_id": source_match.group(1),
            "prefix": str(prefix),
            "include_dir": str(include_dir),
            "header": str(sqlite_header),
            "header_sha256": sha256(sqlite_header),
            "library": str(sqlite_library),
            "library_sha256": sha256(sqlite_library),
            "pkg_config": str(pkg_config),
            "pkg_config_version": run_capture([pkg_config, "--modversion", "sqlite3"]),
            "linkage": ("system shared libsqlite3.so" if target == "linux"
                        else "SQLite libsqlite3.a linked directly into the adapter"),
        },
    }
    metadata_path = HERE / "qwen-new-sqlite-build.json"
    temporary = metadata_path.with_suffix(".json.tmp")
    temporary.write_text(json.dumps(metadata, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    temporary.replace(metadata_path)
    print(f"Built {output}")
    print(f"SQLite {metadata['sqlite']['version']}; SHA256 {metadata['output_sha256']}")
    print(f"Wrote {metadata_path}")


if __name__ == "__main__":
    main()
