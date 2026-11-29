#!/usr/bin/env python3
"""Deterministic functional and file-corruption smoke tests for reference TideKV."""
import argparse
import base64
import ctypes
import json
import multiprocessing
import os
from pathlib import Path
import signal
import struct
import subprocess
import sys
import tempfile

import worker

HERE = Path(__file__).resolve().parent


def crc32c(data):
    crc = 0xFFFFFFFF
    for byte in data:
        crc ^= byte
        for _ in range(8):
            crc = (crc >> 1) ^ (0x82F63B78 if crc & 1 else 0)
    return crc ^ 0xFFFFFFFF


def wal_record(seqno, key, value):
    body = struct.pack("<QII", seqno, len(key), len(value)) + key + value
    return body + struct.pack("<I", crc32c(body))


def valid_manifest_versions(db_path):
    versions = []
    for path in db_path.glob("MANIFEST.*"):
        data = path.read_bytes()
        if len(data) < 64 or data[:8] != b"TIDEMF1\0":
            continue
        version, watermark, max_seqno, count, payload_len, header_crc, reserved = struct.unpack_from(
            "<QQQIIII", data, 8)
        trailer_offset = 48 + payload_len
        if (not version or watermark > max_seqno or reserved or
                len(data) != trailer_offset + 16 or
                header_crc != crc32c(data[:40]) or
                data[trailer_offset:trailer_offset + 8] != b"TIDEMFE1"):
            continue
        trailer_crc, trailer_reserved = struct.unpack_from("<II", data, trailer_offset + 8)
        checked = data[:44] + data[48:trailer_offset] + data[trailer_offset + 12:trailer_offset + 16]
        if trailer_reserved or trailer_crc != crc32c(checked):
            continue
        names = []
        offset = 48
        malformed = False
        for _ in range(count):
            if offset + 4 > trailer_offset:
                malformed = True
                break
            length = struct.unpack_from("<I", data, offset)[0]
            offset += 4
            if not length or length > 255 or offset + length > trailer_offset:
                malformed = True
                break
            name = data[offset:offset + length]
            offset += length
            if (b"/" in name or b"\\" in name or name in (b".", b"..") or
                    not name.endswith(b".sst") or name in names):
                malformed = True
                break
            names.append(name)
        if not malformed and offset == trailer_offset:
            versions.append((version, path))
    return versions


class API:
    def __init__(self, lib, path):
        self.lib = lib
        self.options = worker.Options()
        lib.tidekv_options_default(ctypes.byref(self.options))
        assert self.options.abi_version == lib.tidekv_abi_version()
        self.db = lib.tidekv_open(os.fsencode(path), ctypes.byref(self.options))
        assert self.db, f"open failed: {path}"

    def close(self):
        if self.db:
            self.lib.tidekv_close(self.db)
            self.db = None

    def put(self, key, value, sync=1):
        rc = self.lib.tidekv_put(self.db, worker.buf(key), len(key),
                                 worker.buf(value), len(value), sync)
        assert rc == 0, ("put", rc, self.lib.tidekv_strerror(rc))

    def delete(self, key, sync=1):
        rc = self.lib.tidekv_delete(self.db, worker.buf(key), len(key), sync)
        assert rc == 0, ("delete", rc, self.lib.tidekv_strerror(rc))

    def flush(self):
        rc = self.lib.tidekv_flush(self.db)
        assert rc == 0, ("flush", rc, self.lib.tidekv_strerror(rc))

    def get(self, key):
        value, length = ctypes.c_void_p(), ctypes.c_uint32()
        rc = self.lib.tidekv_get(self.db, worker.buf(key), len(key),
                                 ctypes.byref(value), ctypes.byref(length))
        if rc == 2:
            return None
        assert rc == 0, ("get", rc, self.lib.tidekv_strerror(rc))
        try:
            return ctypes.string_at(value, length.value)
        finally:
            self.lib.tidekv_free(value)

    def scan(self, lower=b"", upper=b""):
        return [(bytes.fromhex(k), base64.b64decode(v))
                for k, v in worker.scan(self.lib, self.db, lower, upper)]

    def diagnostics(self):
        out = ctypes.create_string_buffer(1024 * 1024)
        rc = self.lib.tidekv_recovery_diagnostics(self.db, out, len(out))
        assert rc == 0, ("diagnostics", rc, self.lib.tidekv_strerror(rc))
        return json.loads(out.value.decode("utf-8"))


def functional_and_recovery(lib, root):
    db_path = root / "functional-db"
    api = API(lib, db_path)
    api.put(b"", b"")
    api.put(b"\x00", b"zero")
    api.put(b"\x80", b"high\x00")
    api.put(b"a", b"A")
    api.put(b"aa", b"AA")
    api.delete(b"aa")
    api.delete(b"missing")
    expected = [(b"", b""), (b"\x00", b"zero"), (b"a", b"A"), (b"\x80", b"high\x00")]
    assert api.scan() == expected
    assert api.scan(b"a", b"a\x00") == [(b"a", b"A")]
    assert api.get(b"") == b"" and api.get(b"aa") is None
    diag = api.diagnostics()
    assert diag["available"] and diag["last_seqno"] == 7 and diag["next_seqno"] == 8
    assert len(diag["records"]) == 7 and len(diag["entries"]) == 4
    assert diag["records"][5]["value"] is None  # delete aa
    assert diag["entries"][-1] == {"key": "gA==", "seqno": 3}
    api.close()

    api = API(lib, db_path)
    diag = api.diagnostics()
    assert api.scan() == expected and len(diag["records"]) == 7
    assert diag["counters"]["replayed_records"] == 7
    api.put(b"a", b"A2")
    api.flush()
    diag = api.diagnostics()
    assert diag["flush_watermark"] == diag["last_seqno"] == 8
    assert diag["counters"]["manifest_version"] == 2
    assert diag["counters"]["active_sst_files"] == 1
    api.put(b"post", b"flush")
    api.close()

    api = API(lib, db_path)
    diag = api.diagnostics()
    assert api.get(b"a") == b"A2" and api.get(b"post") == b"flush"
    assert diag["last_seqno"] == 9 and len(diag["records"]) == 9
    assert diag["flush_watermark"] == 8
    assert diag["counters"]["replayed_records"] == 1
    api.delete(b"a")
    api.flush()
    api.close()

    api = API(lib, db_path)
    diag = api.diagnostics()
    assert api.get(b"a") is None and api.get(b"post") == b"flush"
    assert diag["last_seqno"] == diag["flush_watermark"] == 10
    assert len(diag["records"]) == 10
    assert diag["counters"]["loaded_sst_files"] == 1
    assert diag["counters"]["invalid_sst_files"] == 0
    (db_path / "orphan.sst.tmp").write_bytes(b"partial")
    (db_path / "unreferenced.sst").write_bytes(b"not an SST")
    api.close()

    api = API(lib, db_path)
    assert api.get(b"post") == b"flush"
    assert api.diagnostics()["counters"]["loaded_sst_files"] == 1
    api.close()
    return "binary scan, diagnostics, WAL reopen, flush reopen, sequence continuity, orphan ignoring"


def first_bad_wal_record(lib, root):
    db_path = root / "bad-wal-db"
    api = API(lib, db_path)
    api.put(b"base", b"1")
    api.close()
    wal = db_path / "tidekv.wal"
    good = wal_record(2, b"good", b"yes")
    bad = bytearray(wal_record(3, b"bad", b"corrupt"))
    bad[-1] ^= 0xFF
    following = wal_record(4, b"following", b"must be ignored")
    with wal.open("ab") as out:
        out.write(good + bad + following)
    api = API(lib, db_path)
    diag = api.diagnostics()
    assert api.get(b"good") == b"yes"
    assert api.get(b"bad") is None and api.get(b"following") is None
    assert diag["last_seqno"] == 2 and diag["next_seqno"] == 3
    assert diag["counters"]["truncated_bytes"] == len(bad) + len(following)
    assert wal.stat().st_size == len(wal_record(1, b"base", b"1")) + len(good)
    api.put(b"next", b"3")
    assert api.diagnostics()["last_seqno"] == 3
    api.close()

    with wal.open("ab") as out:
        out.write(b"torn!!")
    api = API(lib, db_path)
    diag = api.diagnostics()
    assert diag["counters"]["truncated_bytes"] == 6
    assert api.get(b"next") == b"3"
    api.close()
    return "CRC failure truncates at first bad record; following bytes ignored; torn tail truncated"


def corrupt_sst_fallback(lib, root):
    db_path = root / "bad-sst-db"
    api = API(lib, db_path)
    api.put(b"x", b"1")
    api.flush()
    api.put(b"y", b"2")
    api.flush()
    api.put(b"z", b"3")
    api.close()
    sst = max(db_path.glob("*.sst"), key=lambda p: p.stat().st_size)
    data = bytearray(sst.read_bytes())
    data[len(data) // 2] ^= 0xFF
    sst.write_bytes(data)
    api = API(lib, db_path)
    assert [api.get(k) for k in (b"x", b"y", b"z")] == [b"1", b"2", b"3"]
    diag = api.diagnostics()
    assert diag["flush_watermark"] == 1
    assert diag["counters"]["manifest_version"] == 2
    assert diag["counters"]["invalid_sst_files"] >= 1
    api.close()
    return "corrupt referenced SST falls back to prior manifest and replays WAL"


def corrupt_manifest_fallback(lib, root):
    db_path = root / "bad-manifest-db"
    api = API(lib, db_path)
    api.put(b"x", b"1")
    api.flush()
    api.put(b"y", b"2")
    api.flush()
    api.put(b"z", b"3")
    api.close()
    versions = valid_manifest_versions(db_path)
    assert len(versions) == 2, versions
    manifest = max(versions, key=lambda item: (item[0], item[1].name))[1]
    data = bytearray(manifest.read_bytes())
    data[-1] ^= 0xFF
    manifest.write_bytes(data)
    api = API(lib, db_path)
    assert [api.get(k) for k in (b"x", b"y", b"z")] == [b"1", b"2", b"3"]
    diag = api.diagnostics()
    assert diag["counters"]["invalid_manifest_slots"] == 1
    assert diag["counters"]["manifest_version"] == 2
    assert diag["flush_watermark"] == 1
    api.close()
    return "bad newest manifest slot ignored; older valid slot plus WAL recovers state"


def abrupt_write_child(lib_path, db_path):
    lib = ctypes.CDLL(os.path.abspath(lib_path))
    worker.bind(lib)
    api = API(lib, db_path)
    api.put(b"x", b"1")
    api.put(b"y", b"2")
    api.delete(b"x")
    # Do not run Python cleanup or C++ destructors. Windows lacks SIGKILL, so
    # os._exit is its deterministic abrupt-process-exit equivalent.
    if hasattr(signal, "SIGKILL"):
        os.kill(os.getpid(), signal.SIGKILL)
    os._exit(79)


def abrupt_recovery(lib_path, root):
    db_path = root / "sigkill-db"
    context = multiprocessing.get_context("spawn")
    process = context.Process(target=abrupt_write_child, args=(str(lib_path), str(db_path)))
    process.start()
    process.join(30)
    if process.is_alive():
        process.terminate()
        process.join()
        raise AssertionError("abrupt writer did not exit")
    assert process.exitcode in (-9, 79), process.exitcode
    lib = ctypes.CDLL(os.path.abspath(lib_path))
    worker.bind(lib)
    api = API(lib, db_path)
    assert api.get(b"x") is None and api.get(b"y") == b"2"
    diag = api.diagnostics()
    assert diag["last_seqno"] == 3 and diag["next_seqno"] == 4
    assert len(diag["records"]) == 3
    api.put(b"z", b"4")
    assert api.diagnostics()["last_seqno"] == 4
    api.close()
    return "abrupt exit after three fsynced mutations recovers all records and never reuses seqno"


def harness_faults(lib, root):
    results = []
    for fault in ("FUNCTIONAL", "F3", "F6", "F4"):
        case = root / f"harness-{fault}"
        workload = case / "workload.json"
        case.mkdir()
        ops = [
            {"op": "put", "key": base64.b64encode(b"x").decode(),
             "value": base64.b64encode(b"1").decode(), "sync": 1},
            {"op": "flush", "key": ""},
            {"op": "put", "key": base64.b64encode(b"y").decode(),
             "value": base64.b64encode(b"2").decode(), "sync": 1},
            {"op": "flush", "key": ""},
            {"op": "put", "key": base64.b64encode(b"z").decode(),
             "value": base64.b64encode(b"3").decode(), "sync": 1},
        ]
        workload.write_text(json.dumps({"ops": ops}), encoding="utf-8")
        out = case / "out"
        command = [sys.executable, str(HERE / "run.py"), "--lib", str(lib),
                   "--workload", str(workload), "--fault", fault, "--out", str(out)]
        if os.name == "posix":
            command += ["--preload", str(HERE / "fault_shim.so")]
        completed = subprocess.run(command, capture_output=True, text=True, timeout=60)
        if completed.returncode != 0:
            details = completed.stdout + completed.stderr
            for log in (out / "write.log", out / "verify.log"):
                if log.exists():
                    details += "\n" + log.read_text(encoding="utf-8", errors="replace")
            raise AssertionError((fault, details))
        record = json.loads((out / "run-record.json").read_text(encoding="utf-8"))
        assert record["l1_pass"] and record["l2_pass"] and record["l3_pass"], (fault, record)
        results.append(fault)
    return "existing run.py harness: " + ", ".join(results) + " all L1/L2/L3 pass"


def main():
    parser = argparse.ArgumentParser()
    default_lib = HERE / ("libtidekv.dll" if os.name == "nt" else "libtidekv.so")
    parser.add_argument("--lib", type=Path, default=default_lib)
    args = parser.parse_args()
    lib = ctypes.CDLL(os.path.abspath(args.lib))
    worker.bind(lib)
    assert hasattr(lib, "tidekv_recovery_diagnostics")
    checks = []
    with tempfile.TemporaryDirectory(prefix="tidekv-reference-smoke-") as tmp:
        root = Path(tmp)
        checks.append(functional_and_recovery(lib, root))
        checks.append(first_bad_wal_record(lib, root))
        checks.append(corrupt_sst_fallback(lib, root))
        checks.append(corrupt_manifest_fallback(lib, root))
        checks.append(abrupt_recovery(args.lib, root))
        checks.append(harness_faults(args.lib, root))
    print(json.dumps({"status": "ok", "checks": checks}, indent=2))


if __name__ == "__main__":
    main()
