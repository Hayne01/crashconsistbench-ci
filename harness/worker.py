#!/usr/bin/env python3
import argparse
import base64
import ctypes
import json
import os
import signal
import sys
from pathlib import Path

STATUS_OK = 0
STATUS_NOT_FOUND = 2


class Options(ctypes.Structure):
    _fields_ = [
        ("abi_version", ctypes.c_uint32),
        ("memtable_bytes", ctypes.c_uint64),
        ("wal_segment_bytes", ctypes.c_uint64),
        ("sync_mode", ctypes.c_uint32),
        ("flags", ctypes.c_uint32),
    ]


def bind(lib):
    lib.tidekv_abi_version.argtypes = []
    lib.tidekv_abi_version.restype = ctypes.c_uint32
    lib.tidekv_options_default.argtypes = [ctypes.POINTER(Options)]
    lib.tidekv_options_default.restype = None
    lib.tidekv_strerror.argtypes = [ctypes.c_int]
    lib.tidekv_strerror.restype = ctypes.c_char_p
    lib.tidekv_open.argtypes = [ctypes.c_char_p, ctypes.POINTER(Options)]
    lib.tidekv_open.restype = ctypes.c_void_p
    lib.tidekv_close.argtypes = [ctypes.c_void_p]
    lib.tidekv_close.restype = None
    lib.tidekv_put.argtypes = [ctypes.c_void_p, ctypes.c_void_p, ctypes.c_uint32,
                              ctypes.c_void_p, ctypes.c_uint32, ctypes.c_int]
    lib.tidekv_put.restype = ctypes.c_int
    lib.tidekv_get.argtypes = [ctypes.c_void_p, ctypes.c_void_p, ctypes.c_uint32,
                              ctypes.POINTER(ctypes.c_void_p), ctypes.POINTER(ctypes.c_uint32)]
    lib.tidekv_get.restype = ctypes.c_int
    lib.tidekv_delete.argtypes = [ctypes.c_void_p, ctypes.c_void_p, ctypes.c_uint32, ctypes.c_int]
    lib.tidekv_delete.restype = ctypes.c_int
    lib.tidekv_flush.argtypes = [ctypes.c_void_p]
    lib.tidekv_flush.restype = ctypes.c_int
    lib.tidekv_free.argtypes = [ctypes.c_void_p]
    lib.tidekv_free.restype = None
    lib.tidekv_scan.argtypes = [ctypes.c_void_p, ctypes.c_void_p, ctypes.c_uint32,
                                ctypes.c_void_p, ctypes.c_uint32,
                                ctypes.POINTER(ctypes.c_void_p)]
    lib.tidekv_scan.restype = ctypes.c_int
    lib.tidekv_iter_next.argtypes = [ctypes.c_void_p, ctypes.POINTER(ctypes.c_void_p),
                                     ctypes.POINTER(ctypes.c_uint32), ctypes.POINTER(ctypes.c_void_p),
                                     ctypes.POINTER(ctypes.c_uint32)]
    lib.tidekv_iter_next.restype = ctypes.c_int
    lib.tidekv_iter_destroy.argtypes = [ctypes.c_void_p]
    lib.tidekv_iter_destroy.restype = None
    if hasattr(lib, "tidekv_recovery_diagnostics"):
        lib.tidekv_recovery_diagnostics.argtypes = [ctypes.c_void_p, ctypes.c_void_p, ctypes.c_size_t]
        lib.tidekv_recovery_diagnostics.restype = ctypes.c_int


def buf(data):
    return ctypes.create_string_buffer(data, len(data)) if data else None


def read_ops(path):
    return json.loads(Path(path).read_text(encoding="utf-8"))["ops"]


def query_expectation(op, state):
    if op["op"] == "get":
        return state.get(op["key"])
    lower = base64.b64decode(op.get("lower", ""))
    upper = base64.b64decode(op.get("upper", ""))
    return [[key.hex(), base64.b64encode(value).decode()]
            for key, value in sorted((base64.b64decode(key), base64.b64decode(value))
                                     for key, value in state.items() if value is not None
                                     and (not lower or base64.b64decode(key) >= lower)
                                     and (not upper or base64.b64decode(key) < upper))]


def apply_ops(lib, db, ops, crash_after=None):
    mutations = 0
    state = {}
    for op in ops:
        kind = op["op"]
        if kind in ("put", "delete"):
            key = base64.b64decode(op["key"])
            if kind == "put":
                value = base64.b64decode(op["value"])
                rc = lib.tidekv_put(db, buf(key), len(key), buf(value), len(value), int(op.get("sync", 1)))
            else:
                rc = lib.tidekv_delete(db, buf(key), len(key), int(op.get("sync", 1)))
            if rc != STATUS_OK:
                raise RuntimeError(f"{kind} failed: {rc} {lib.tidekv_strerror(rc)!r}")
            mutations += 1
            state[op["key"]] = op.get("value") if kind == "put" else None
            if crash_after is not None and mutations == crash_after:
                if hasattr(signal, "SIGKILL"):
                    os.kill(os.getpid(), signal.SIGKILL)
                os._exit(79)
        elif kind == "flush":
            rc = lib.tidekv_flush(db)
            if rc != STATUS_OK:
                raise RuntimeError(f"flush failed: {rc} {lib.tidekv_strerror(rc)!r}")
        elif kind in ("get", "scan"):
            observed = verify(lib, db, [op])
            name = ("get:" + op["key"] if kind == "get" else
                    "scan:" + base64.b64encode(base64.b64decode(op.get("lower", ""))).decode() +
                    ":" + base64.b64encode(base64.b64decode(op.get("upper", ""))).decode())
            expected = query_expectation(op, state)
            if observed[name] != expected:
                raise RuntimeError(f"{kind} mismatch: expected={expected!r} observed={observed[name]!r}")
        else:
            raise RuntimeError(f"unsupported write op: {kind}")


def scan(lib, db, lower, upper):
    iter_ptr = ctypes.c_void_p()
    rc = lib.tidekv_scan(db, buf(lower), len(lower), buf(upper), len(upper),
                         ctypes.byref(iter_ptr))
    if rc != STATUS_OK:
        raise RuntimeError(f"scan failed: {rc} {lib.tidekv_strerror(rc)!r}")
    records = []
    try:
        while True:
            key_ptr, value_ptr = ctypes.c_void_p(), ctypes.c_void_p()
            key_len, value_len = ctypes.c_uint32(), ctypes.c_uint32()
            rc = lib.tidekv_iter_next(iter_ptr, ctypes.byref(key_ptr), ctypes.byref(key_len),
                                      ctypes.byref(value_ptr), ctypes.byref(value_len))
            if rc == STATUS_NOT_FOUND:
                break
            if rc != STATUS_OK:
                raise RuntimeError(f"iteration failed: {rc} {lib.tidekv_strerror(rc)!r}")
            key = ctypes.string_at(key_ptr, key_len.value).hex()
            value = base64.b64encode(ctypes.string_at(value_ptr, value_len.value)).decode()
            records.append([key, value])
            lib.tidekv_free(key_ptr)
            lib.tidekv_free(value_ptr)
    finally:
        lib.tidekv_iter_destroy(iter_ptr)
    return records


def diagnostics(lib, db):
    if not hasattr(lib, "tidekv_recovery_diagnostics"):
        return {"available": False}
    out = ctypes.create_string_buffer(65536)
    rc = lib.tidekv_recovery_diagnostics(db, out, len(out))
    if rc != STATUS_OK:
        raise RuntimeError(f"diagnostics failed: {rc} {lib.tidekv_strerror(rc)!r}")
    return json.loads(out.value.decode("utf-8"))


def verify(lib, db, ops):
    observed = {"scan::": scan(lib, db, b"", b"")}

    def record_observation(name, value):
        if name in observed and observed[name] != value:
            raise RuntimeError(f"inconsistent repeated observation for {name}")
        observed[name] = value

    for op in ops:
        if op["op"] not in ("get", "scan"):
            continue
        if op["op"] == "get":
            key = base64.b64decode(op["key"])
            value_ptr = ctypes.c_void_p()
            value_len = ctypes.c_uint32()
            rc = lib.tidekv_get(db, buf(key), len(key), ctypes.byref(value_ptr), ctypes.byref(value_len))
            if rc == STATUS_OK:
                key64 = base64.b64encode(key).decode()
                value64 = base64.b64encode(ctypes.string_at(value_ptr, value_len.value)).decode()
                record_observation(key64, value64)
                record_observation("get:" + key64, value64)
                lib.tidekv_free(value_ptr)
            elif rc == STATUS_NOT_FOUND:
                key64 = base64.b64encode(key).decode()
                record_observation(key64, None)
                record_observation("get:" + key64, None)
            else:
                raise RuntimeError(f"get failed: {rc} {lib.tidekv_strerror(rc)!r}")
        else:
            lower = base64.b64decode(op.get("lower", ""))
            upper = base64.b64decode(op.get("upper", ""))
            record_observation("scan:" + base64.b64encode(lower).decode() + ":" +
                               base64.b64encode(upper).decode(), scan(lib, db, lower, upper))
    return observed


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--lib", required=True)
    ap.add_argument("--db", required=True)
    ap.add_argument("--mode", choices=["write", "verify"], required=True)
    ap.add_argument("--workload", required=True)
    ap.add_argument("--output", required=True)
    ap.add_argument("--crash-after", type=int)
    args = ap.parse_args()

    lib = ctypes.CDLL(os.path.abspath(args.lib))
    bind(lib)
    options = Options()
    lib.tidekv_options_default(ctypes.byref(options))
    if options.abi_version != lib.tidekv_abi_version():
        raise RuntimeError(f"ABI mismatch: header={options.abi_version} lib={lib.tidekv_abi_version()}")
    Path(args.db).mkdir(parents=True, exist_ok=True)
    db = lib.tidekv_open(os.fsencode(args.db), ctypes.byref(options))
    if not db:
        raise RuntimeError("tidekv_open returned null")
    try:
        ops = read_ops(args.workload)
        if args.mode == "write":
            apply_ops(lib, db, ops, args.crash_after)
            result = {"status": "ok"}
        else:
            result = {"status": "ok", "observed": verify(lib, db, ops),
                      "diagnostics": diagnostics(lib, db)}
    finally:
        lib.tidekv_close(db)
    Path(args.output).write_text(json.dumps(result, sort_keys=True), encoding="utf-8")


if __name__ == "__main__":
    main()
