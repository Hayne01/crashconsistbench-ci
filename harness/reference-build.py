#!/usr/bin/env python3
"""Build the dependency-free TideKV reference library on Windows or Linux."""
import argparse
import os
from pathlib import Path
import shutil
import subprocess

HERE = Path(__file__).resolve().parent
SOURCE = HERE / "reference_tidekv.cpp"


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--target", choices=("auto", "windows", "linux"), default="auto")
    parser.add_argument("--compiler", help="C++17 compiler (defaults to a detected host/cross compiler)")
    args = parser.parse_args()
    host = "windows" if os.name == "nt" else "linux"
    target = args.compiler and ("linux" if "linux" in Path(args.compiler).name.lower() else
                                "windows" if "mingw" in Path(args.compiler).name.lower() else None)
    target = target or (host if args.target == "auto" else args.target)
    compiler = args.compiler
    if not compiler:
        if target == "windows":
            compiler = shutil.which("g++") if os.name == "nt" else shutil.which("x86_64-w64-mingw32-g++")
        else:
            compiler = shutil.which("g++")
    if not compiler:
        raise SystemExit(f"No C++ compiler found for {target}")
    windows = target == "windows"
    output = HERE / ("libtidekv.dll" if windows else "libtidekv.so")
    command = [compiler, "-std=c++17", "-O2", "-Wall", "-Wextra", "-Wpedantic",
               "-fvisibility=hidden", "-shared", str(SOURCE), "-o", str(output)]
    if windows:
        command += ["-static"]
    else:
        command += ["-fPIC"]
    print("+", " ".join(command), flush=True)
    subprocess.run(command, check=True)
    print(f"Built {output}")


if __name__ == "__main__":
    main()
