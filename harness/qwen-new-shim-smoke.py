#!/usr/bin/env python3
"""Linux positive/negative controls for the crash-consistency fault shim."""
import argparse
import base64
import ctypes
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile

HERE = Path(__file__).resolve().parent


def run(command, env=None, timeout=60):
    return subprocess.run(command, capture_output=True, text=True, timeout=timeout, env=env)


def require_success(completed, label):
    if completed.returncode != 0:
        raise AssertionError(f"{label}: rc={completed.returncode}\n{completed.stdout}\n{completed.stderr}")


def write_workload(path):
    ops = []
    for index in range(4):
        key = f"key-{index}".encode()
        value = bytes([0, index, 255]) * (index + 1)
        ops.append({"op": "put", "key": base64.b64encode(key).decode(),
                    "value": base64.b64encode(value).decode(), "sync": 1})
    ops.append({"op": "flush"})
    path.write_text(json.dumps({"ops": ops}), encoding="utf-8")


def worker_case(root, library, name, overrides, expect_success):
    case = root / name
    case.mkdir()
    workload = case / "workload.json"
    write_workload(workload)
    trace = case / "trace.log"
    env = os.environ.copy()
    env.update({"LD_PRELOAD": str(root / "qwen-new-fault-shim.so"),
                "CCB_TRACE": str(trace), **overrides})
    output = case / "write.json"
    command = [sys.executable, str(HERE / "worker.py"), "--lib", str(library),
               "--db", str(case / "db"), "--mode", "write", "--workload",
               str(workload), "--output", str(output)]
    completed = run(command, env=env)
    if expect_success:
        require_success(completed, name)
        if not output.is_file():
            raise AssertionError(f"{name}: missing successful worker output")
    elif completed.returncode == 0:
        raise AssertionError(f"{name}: injected failure was silently acknowledged")
    events = trace.read_text(encoding="utf-8") if trace.exists() else ""
    return {"returncode": completed.returncode, "trace": events,
            "stdout": completed.stdout, "stderr": completed.stderr}


def probe_case(root, operation, fault_kind, fault, index=1, expect_success=True):
    name = f"{operation}-{fault_kind}-{index}"
    target = root / f"{name}.bin"
    trace = root / f"{name}.trace"
    env = os.environ.copy()
    env.update({"LD_PRELOAD": str(root / "qwen-new-fault-shim.so"),
                "CCB_TRACE": str(trace), f"CCB_{fault_kind.upper()}_FAULT": fault,
                f"CCB_{fault_kind.upper()}_INDEX": str(index),
                f"CCB_{fault_kind.upper()}_PATH": target.name})
    completed = run([str(root / "qwen-new-shim-probe"), operation, str(target)], env=env)
    if expect_success:
        require_success(completed, name)
    elif completed.returncode == 0:
        raise AssertionError(f"{name}: injected failure was silently acknowledged")
    events = trace.read_text(encoding="utf-8") if trace.exists() else ""
    return {"returncode": completed.returncode, "trace": events,
            "target_size": target.stat().st_size if target.exists() else None,
            "target_hex": target.read_bytes().hex() if target.exists() else None}


def fd_leak_child(library, directory):
    import worker
    lib = ctypes.CDLL(str(library))
    worker.bind(lib)
    options = worker.Options()
    lib.tidekv_options_default(ctypes.byref(options))

    def count_fds():
        return len(os.listdir("/proc/self/fd"))

    def cycle(index):
        path = Path(directory) / f"db-{index}"
        db = lib.tidekv_open(os.fsencode(path), ctypes.byref(options))
        if not db:
            raise RuntimeError("open failed")
        try:
            key = f"k{index}".encode()
            value = b"v" * (index + 1)
            rc = lib.tidekv_put(db, worker.buf(key), len(key), worker.buf(value),
                                len(value), 1)
            if rc != 0:
                raise RuntimeError(f"put failed: {rc}")
            iterator = ctypes.c_void_p()
            rc = lib.tidekv_scan(db, None, 0, None, 0, ctypes.byref(iterator))
            if rc != 0:
                raise RuntimeError(f"scan failed: {rc}")
            try:
                key_ptr, value_ptr = ctypes.c_void_p(), ctypes.c_void_p()
                key_len, value_len = ctypes.c_uint32(), ctypes.c_uint32()
                rc = lib.tidekv_iter_next(iterator, ctypes.byref(key_ptr),
                                          ctypes.byref(key_len), ctypes.byref(value_ptr),
                                          ctypes.byref(value_len))
                if rc not in (0, 2):
                    raise RuntimeError(f"iteration failed: {rc}")
                if rc == 0:
                    lib.tidekv_free(key_ptr)
                    lib.tidekv_free(value_ptr)
            finally:
                lib.tidekv_iter_destroy(iterator)
        finally:
            lib.tidekv_close(db)

    cycle(0)
    before = count_fds()
    for index in range(1, 101):
        cycle(index)
    after = count_fds()
    print(json.dumps({"before": before, "after": after, "cycles": 100}))
    if after != before:
        raise RuntimeError(f"file descriptor count changed: {before} -> {after}")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path)
    args = parser.parse_args()
    if os.name != "posix" or not Path("/proc/self/fd").is_dir():
        result = {"status": "SKIP", "reason": "Linux /proc and LD_PRELOAD are required"}
        if args.output:
            args.output.write_text(json.dumps(result, indent=2) + "\n", encoding="utf-8")
        print(json.dumps(result))
        return
    with tempfile.TemporaryDirectory(prefix="qwen-new-shim-smoke-") as temporary:
        root = Path(temporary)
        library = root / "libtidekv.so"
        shim = root / "qwen-new-fault-shim.so"
        probe = root / "qwen-new-shim-probe"
        require_success(run(["g++", "-std=c++17", "-O2", "-Wall", "-Wextra", "-Wpedantic",
                             "-fvisibility=hidden", "-shared", "-fPIC",
                             str(HERE / "reference_tidekv.cpp"), "-o", str(library)]),
                        "reference build")
        require_success(run(["gcc", "-std=c11", "-O2", "-Wall", "-Wextra", "-Werror",
                             "-fPIC", "-shared", str(HERE / "fault_shim.c"),
                             "-o", str(shim), "-ldl", "-pthread"]), "shim build")
        require_success(run(["gcc", "-std=c11", "-O2", "-Wall", "-Wextra", "-Werror",
                             str(HERE / "qwen-new-shim-probe.c"), "-o", str(probe)]), "probe build")
        checks = {}
        for fault in ("short", "eintr", "eio", "enospc"):
            result = worker_case(root, library, f"reference-write-{fault}",
                                 {"CCB_WRITE_FAULT": fault, "CCB_WRITE_INDEX": "1",
                                  "CCB_WRITE_PATH": "tidekv.wal"}, fault in ("short", "eintr"))
            expected = "injected:" + ("short" if fault == "short" else fault.upper())
            if expected not in result["trace"]:
                raise AssertionError(f"missing {expected} trace for {fault}")
            checks[f"reference_write_{fault}"] = result
        for fault in ("eintr", "eio"):
            result = worker_case(root, library, f"reference-sync-{fault}",
                                 {"CCB_SYNC_FAULT": fault, "CCB_SYNC_INDEX": "1",
                                  "CCB_SYNC_PATH": "tidekv.wal"}, fault == "eintr")
            if f"injected:{fault.upper()}" not in result["trace"]:
                raise AssertionError(f"missing sync fault trace for {fault}")
            checks[f"reference_sync_{fault}"] = result
        publication = worker_case(
            root, library, "reference-f5-publication",
            {"CCB_FAULT": "F5", "CCB_RENAME_INDEX": "1",
             "CCB_SST_RENAME_SOURCE": str(root / "reference-f5-publication" / "db" / "*.tmp"),
             "CCB_SST_RENAME_DESTINATION": str(root / "reference-f5-publication" / "db" / "*.sst")},
            expect_success=False)
        if publication["returncode"] != 86 or "crash\tafter-sst-rename\t" not in publication["trace"]:
            raise AssertionError("F5 did not stop at the audited publication target")
        checks["reference_f5_publication"] = publication
        for operation in ("writev", "pwritev"):
            for fault in ("short", "eintr", "eio", "enospc"):
                result = probe_case(root, operation, "write", fault, expect_success=True)
                expected = "injected:" + ("short" if fault == "short" else fault.upper())
                if expected not in result["trace"]:
                    raise AssertionError(f"{operation}/{fault}: missing {expected} trace")
                if fault in ("short", "eintr") and result["target_hex"] != b"abcdef".hex():
                    raise AssertionError(f"{operation}/{fault}: content mismatch")
                if fault in ("eio", "enospc") and result["target_size"] != 0:
                    raise AssertionError(f"{operation}/{fault}: failed write changed the file")
                checks[f"{operation}_{fault}"] = result
        for operation in ("fsync", "fdatasync"):
            for fault in ("eintr", "eio"):
                result = probe_case(root, operation, "sync", fault, expect_success=True)
                event = "fdatasync-file" if operation == "fdatasync" else "fsync-file"
                if fault == "eintr" and event not in result["trace"]:
                    raise AssertionError(f"{operation}: missing {event} trace")
                if fault == "eio" and "injected:EIO" not in result["trace"]:
                    raise AssertionError(f"{operation}: missing injected sync error")
                if operation == "fdatasync" and "fsync-file" in result["trace"]:
                    raise AssertionError("fdatasync was mislabeled as fsync")
                checks[f"{operation}_{fault}"] = result
        leak = run([sys.executable, str(Path(__file__).resolve()), "--fd-child",
                    str(library), str(root / "fd-leak")])
        require_success(leak, "fd leak child")
        checks["fd_leak"] = json.loads(leak.stdout)
        result = {"status": "PASS", "platform": sys.platform,
                  "scope": "process-level syscall fault injection; not power-loss simulation",
                  "checks": checks}
        if args.output:
            args.output.write_text(json.dumps(result, indent=2, sort_keys=True) + "\n",
                                   encoding="utf-8")
        print(json.dumps(result, indent=2, sort_keys=True))


if __name__ == "__main__":
    if len(sys.argv) == 4 and sys.argv[1] == "--fd-child":
        fd_leak_child(Path(sys.argv[2]), sys.argv[3])
    else:
        main()
