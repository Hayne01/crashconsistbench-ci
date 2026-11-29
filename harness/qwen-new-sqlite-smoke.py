#!/usr/bin/env python3
"""Exercise the SQLite tidekv adapter via ctypes, including abrupt child exit."""
import argparse
import ctypes
import faulthandler
import json
import os
from pathlib import Path
import signal
import sqlite3
import subprocess
import sys
import tempfile

HERE = Path(__file__).resolve().parent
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
    signatures = {
        "tidekv_abi_version": ([], ctypes.c_uint32),
        "tidekv_options_default": ([ctypes.POINTER(Options)], None),
        "tidekv_strerror": ([ctypes.c_int], ctypes.c_char_p),
        "tidekv_open": ([ctypes.c_char_p, ctypes.POINTER(Options)], ctypes.c_void_p),
        "tidekv_close": ([ctypes.c_void_p], None),
        "tidekv_put": ([ctypes.c_void_p, ctypes.c_void_p, ctypes.c_uint32,
                        ctypes.c_void_p, ctypes.c_uint32, ctypes.c_int], ctypes.c_int),
        "tidekv_get": ([ctypes.c_void_p, ctypes.c_void_p, ctypes.c_uint32,
                        ctypes.POINTER(ctypes.c_void_p), ctypes.POINTER(ctypes.c_uint32)], ctypes.c_int),
        "tidekv_delete": ([ctypes.c_void_p, ctypes.c_void_p, ctypes.c_uint32, ctypes.c_int], ctypes.c_int),
        "tidekv_flush": ([ctypes.c_void_p], ctypes.c_int),
        "tidekv_scan": ([ctypes.c_void_p, ctypes.c_void_p, ctypes.c_uint32,
                        ctypes.c_void_p, ctypes.c_uint32, ctypes.POINTER(ctypes.c_void_p)], ctypes.c_int),
        "tidekv_iter_next": ([ctypes.c_void_p, ctypes.POINTER(ctypes.c_void_p),
                              ctypes.POINTER(ctypes.c_uint32), ctypes.POINTER(ctypes.c_void_p),
                              ctypes.POINTER(ctypes.c_uint32)], ctypes.c_int),
        "tidekv_iter_destroy": ([ctypes.c_void_p], None),
        "tidekv_free": ([ctypes.c_void_p], None),
        "tidekv_recovery_diagnostics": ([ctypes.c_void_p, ctypes.c_void_p, ctypes.c_size_t], ctypes.c_int),
    }
    for name, (argtypes, restype) in signatures.items():
        function = getattr(lib, name)
        function.argtypes = argtypes
        function.restype = restype


def blob(data):
    if not data:
        return None
    return ctypes.create_string_buffer(data, len(data))


def load_library(path):
    lib = ctypes.CDLL(str(path.resolve()))
    bind(lib)
    return lib


def defaults(lib):
    options = Options()
    lib.tidekv_options_default(ctypes.byref(options))
    assert options.abi_version == lib.tidekv_abi_version() == 1
    assert options.sync_mode == 1 and options.flags == 0
    assert options.memtable_bytes > 0 and options.wal_segment_bytes > 0
    return options


def open_db(lib, directory, options=None):
    options = options or defaults(lib)
    db = lib.tidekv_open(os.fsencode(directory), ctypes.byref(options))
    assert db, "tidekv_open failed"
    return db


def status_ok(lib, rc, operation):
    assert rc == STATUS_OK, f"{operation}: rc={rc} {lib.tidekv_strerror(rc)!r}"


def put(lib, db, key, value, sync=1):
    rc = lib.tidekv_put(db, blob(key), len(key), blob(value), len(value), sync)
    status_ok(lib, rc, f"put {key!r}")


def delete(lib, db, key, sync=1):
    rc = lib.tidekv_delete(db, blob(key), len(key), sync)
    status_ok(lib, rc, f"delete {key!r}")


def get(lib, db, key):
    value_ptr = ctypes.c_void_p()
    value_len = ctypes.c_uint32()
    rc = lib.tidekv_get(db, blob(key), len(key), ctypes.byref(value_ptr), ctypes.byref(value_len))
    if rc == STATUS_NOT_FOUND:
        assert not value_ptr.value and value_len.value == 0
        return None
    status_ok(lib, rc, f"get {key!r}")
    try:
        assert value_ptr.value, "non-empty ownership result must not be NULL"
        return ctypes.string_at(value_ptr, value_len.value)
    finally:
        lib.tidekv_free(value_ptr)


def scan(lib, db, lower=b"", upper=b""):
    iterator = ctypes.c_void_p()
    rc = lib.tidekv_scan(db, blob(lower), len(lower), blob(upper), len(upper), ctypes.byref(iterator))
    status_ok(lib, rc, f"scan [{lower!r}, {upper!r})")
    assert iterator.value, "even an empty scan must return a destroyable iterator"
    records = []
    try:
        while True:
            key_ptr = ctypes.c_void_p()
            value_ptr = ctypes.c_void_p()
            key_len = ctypes.c_uint32()
            value_len = ctypes.c_uint32()
            rc = lib.tidekv_iter_next(iterator, ctypes.byref(key_ptr), ctypes.byref(key_len),
                                      ctypes.byref(value_ptr), ctypes.byref(value_len))
            if rc == STATUS_NOT_FOUND:
                assert not key_ptr.value and not value_ptr.value
                break
            status_ok(lib, rc, "iter_next")
            assert key_ptr.value and value_ptr.value
            try:
                records.append((ctypes.string_at(key_ptr, key_len.value),
                                ctypes.string_at(value_ptr, value_len.value)))
            finally:
                lib.tidekv_free(key_ptr)
                lib.tidekv_free(value_ptr)
    finally:
        lib.tidekv_iter_destroy(iterator)
    return records


def diagnostics(lib, db):
    output = ctypes.create_string_buffer(4096)
    rc = lib.tidekv_recovery_diagnostics(db, output, len(output))
    status_ok(lib, rc, "recovery_diagnostics")
    result = json.loads(output.value.decode("utf-8"))
    assert result["available"] is False
    assert result["engine"] == "sqlite"
    assert not ({"records", "entries", "counters", "last_seqno", "next_seqno", "flush_watermark"} & result.keys())
    return result


def exercise_functional(lib, directory):
    options = defaults(lib)
    bad = Options()
    lib.tidekv_options_default(ctypes.byref(bad))
    bad.abi_version += 1
    assert not lib.tidekv_open(os.fsencode(directory / "bad-abi"), ctypes.byref(bad))
    assert not lib.tidekv_open(None, ctypes.byref(options))

    db = open_db(lib, directory, options)
    try:
        assert lib.tidekv_put(None, None, 0, None, 0, 1) == 1
        assert lib.tidekv_get(db, None, 0, None, None) == 1
        assert lib.tidekv_scan(db, None, 0, None, 0, None) == 1
        assert lib.tidekv_delete(db, None, 1, 1) == 1
        assert lib.tidekv_recovery_diagnostics(db, None, 100) == 1
        tiny = ctypes.create_string_buffer(8)
        assert lib.tidekv_recovery_diagnostics(db, tiny, len(tiny)) == 1
        for code in range(7):
            assert isinstance(lib.tidekv_strerror(code), bytes) and lib.tidekv_strerror(code)
        assert b"unknown" in lib.tidekv_strerror(999)

        # Binary ordering, embedded NULs, empty key/value, both sync modes.
        put(lib, db, b"\xff", b"last")
        put(lib, db, b"", b"", sync=1)
        put(lib, db, b"b", b"", sync=0)
        put(lib, db, b"a\x00", b"nul")
        put(lib, db, b"a", b"old")
        put(lib, db, b"a", b"new", sync=0)
        put(lib, db, b"c", b"deleted")
        delete(lib, db, b"c")
        delete(lib, db, b"missing", sync=0)
        expected = [(b"", b""), (b"a", b"new"), (b"a\x00", b"nul"), (b"b", b""), (b"\xff", b"last")]
        assert scan(lib, db) == expected
        assert scan(lib, db, b"a", b"b") == expected[1:3]
        assert scan(lib, db, b"z", b"a") == []
        assert get(lib, db, b"a") == b"new"
        assert get(lib, db, b"") == b""
        assert get(lib, db, b"b") == b""
        assert get(lib, db, b"c") is None

        report = diagnostics(lib, db)
        database_path = directory / "qwen-new-sqlite.db"
        wal_path = directory / "qwen-new-sqlite.db-wal"
        assert database_path.is_file()
        assert wal_path.is_file() and wal_path.stat().st_size > 0, "put should populate WAL"
        # Independent read-only inspection of the actual on-disk schema.
        connection = sqlite3.connect(f"file:{database_path.as_posix()}?mode=ro", uri=True)
        try:
            mode = connection.execute("PRAGMA journal_mode").fetchone()[0].lower()
            schema = connection.execute("SELECT sql FROM sqlite_master WHERE name='kv'").fetchone()[0].upper()
            assert mode == "wal", mode
            assert "WITHOUT ROWID" in schema and "KEY BLOB PRIMARY KEY" in schema
        finally:
            connection.close()

        # Active iterator prevents TRUNCATE; no false successful checkpoint.
        iterator = ctypes.c_void_p()
        status_ok(lib, lib.tidekv_scan(db, None, 0, None, 0, ctypes.byref(iterator)), "scan before busy flush")
        assert lib.tidekv_flush(db) != STATUS_OK
        lib.tidekv_iter_destroy(iterator)
        status_ok(lib, lib.tidekv_flush(db), "wal_checkpoint(TRUNCATE)")
        assert wal_path.stat().st_size == 0
        assert scan(lib, db) == expected
    finally:
        lib.tidekv_close(db)

    # close() must safely release live iterators; destroy() after close is valid.
    db = open_db(lib, directory, options)
    iterator = ctypes.c_void_p()
    status_ok(lib, lib.tidekv_scan(db, None, 0, None, 0, ctypes.byref(iterator)), "reopen scan")
    lib.tidekv_close(db)
    key_ptr, value_ptr = ctypes.c_void_p(), ctypes.c_void_p()
    key_len, value_len = ctypes.c_uint32(), ctypes.c_uint32()
    assert lib.tidekv_iter_next(iterator, ctypes.byref(key_ptr), ctypes.byref(key_len),
                                ctypes.byref(value_ptr), ctypes.byref(value_len)) != STATUS_OK
    lib.tidekv_iter_destroy(iterator)

    db = open_db(lib, directory, options)
    try:
        assert scan(lib, db) == expected
        assert diagnostics(lib, db)["available"] is False
    finally:
        lib.tidekv_close(db)
    return {"writes": "put/update/delete passed", "binary_and_empty_blobs": True,
            "bounded_and_empty_scans": True, "reopen": True,
            "checkpoint": "TRUNCATE passed; busy reader rejected; WAL size returned to zero",
            "diagnostics": report, "close_with_live_iterator": True}


def crash_child(lib, directory):
    db = open_db(lib, directory)
    try:
        put(lib, db, b"stable", b"first", sync=1)
        put(lib, db, b"stable", b"acknowledged", sync=1)
        put(lib, db, b"gone", b"temporary", sync=1)
        delete(lib, db, b"gone", sync=1)
        status_ok(lib, lib.tidekv_flush(db), "child checkpoint")
        # sync_write=0 is deliberately not part of the acknowledged set.
        put(lib, db, b"unsynced", b"not-acknowledged-durable", sync=0)
        print("ACK stable=acknowledged gone=deleted; SIGKILL next", flush=True)
        os.kill(os.getpid(), signal.SIGKILL)
    finally:
        # SIGKILL must bypass this block on supported hosts.
        lib.tidekv_close(db)


def exercise_crash(lib, directory):
    command = [sys.executable, str(Path(__file__).resolve()), "--child", str(directory.resolve())]
    completed = subprocess.run(command, capture_output=True, text=True, timeout=30)
    if os.name == "nt":
        # CPython maps SIGKILL to process termination on Windows. Do not assume
        # a POSIX negative return code there.
        killed = completed.returncode != 0 and "ACK " in completed.stdout
    else:
        killed = completed.returncode == -signal.SIGKILL
    assert killed, (completed.returncode, completed.stdout, completed.stderr)

    db = open_db(lib, directory)
    try:
        assert get(lib, db, b"stable") == b"acknowledged"
        assert get(lib, db, b"gone") is None
        assert diagnostics(lib, db)["available"] is False
        recovered = dict(scan(lib, db))
        unsynced_survived = recovered.get(b"unsynced") == b"not-acknowledged-durable"
    finally:
        lib.tidekv_close(db)
    return {"child_returncode": completed.returncode,
            "child_acknowledgement": completed.stdout.strip(),
            "acknowledged_put_update_recovered": True,
            "acknowledged_delete_not_resurrected": True,
            "sync_write_0_value_survived_this_process_kill": unsynced_survived,
            "scope": "abrupt child process termination only; not power loss or OS crash"}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--child", type=Path, help=argparse.SUPPRESS)
    args = parser.parse_args()
    if args.child:
        crash_child(load_library(library_path()), args.child)
        return
    path = library_path()
    lib = load_library(path)
    defaults(lib)
    faulthandler.dump_traceback_later(60, exit=True)
    try:
        with tempfile.TemporaryDirectory(prefix="qwen-new-sqlite-smoke-") as temporary:
            root = Path(temporary)
            functional = exercise_functional(lib, root / "functional")
            crash = exercise_crash(lib, root / "crash")
    finally:
        faulthandler.cancel_dump_traceback_later()
    print(json.dumps({"status": "PASS", "library": str(path), "functional": functional,
                      "process_crash": crash}, indent=2, sort_keys=True))


def library_path():
    name = "qwen-new-sqlite-adapter.dll" if os.name == "nt" else "qwen-new-sqlite-adapter.so"
    return HERE / name


if __name__ == "__main__":
    main()
