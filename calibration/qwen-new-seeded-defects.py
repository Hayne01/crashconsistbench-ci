#!/usr/bin/env python3
"""Seeded-defect calibration for the handwritten TideKV reference.

The reference source is treated as read-only.  Every mutant is produced by an
exact, singly-matched text replacement in a temporary directory, built with the
local C++ compiler, and exercised against a reference control.  A mutant is
counted as detected only when the control passes and the mutant fails the
stated check.  In particular, NOT_EVALUATED and SKIP are never detections.
"""
from __future__ import annotations

import argparse
import base64
import ctypes
import hashlib
import importlib.util
import json
import os
from pathlib import Path
import platform
import shutil
import struct
import subprocess
import sys
import tempfile
import time
import traceback
from dataclasses import dataclass
from typing import Any

# Keep calibration runs from leaving non-prefix bytecode beside read-only harness files.
sys.dont_write_bytecode = True

ROOT = Path(__file__).resolve().parents[1]
HARNESS = ROOT / "harness"
SOURCE = HARNESS / "reference_tidekv.cpp"
DEFAULT_OUTPUT = Path(__file__).with_name("qwen-new-seeded-defects-result.json")


def load_module(name: str, path: Path):
    spec = importlib.util.spec_from_file_location(name, path)
    if spec is None or spec.loader is None:
        raise RuntimeError(f"cannot load {path}")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


run_harness = load_module("qwen_new_seeded_run", HARNESS / "run.py")
worker = load_module("qwen_new_seeded_worker", HARNESS / "worker.py")


def sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            h.update(chunk)
    return h.hexdigest()


def b64(data: bytes) -> str:
    return base64.b64encode(data).decode("ascii")


def put(key: str, value: str, sync: int = 1) -> dict[str, Any]:
    return {"op": "put", "key": b64(key.encode()), "value": b64(value.encode()), "sync": sync}


def flush() -> dict[str, Any]:
    return {"op": "flush"}


@dataclass(frozen=True)
class Edit:
    old: str
    new: str
    reason: str


@dataclass(frozen=True)
class Mutation:
    id: str
    title: str
    edits: tuple[Edit, ...]
    workload: tuple[dict[str, Any], ...]
    expected_detector: str
    expected_first_failing_invariant: str
    limitation: str


MUTATIONS = (
    Mutation(
        "S1",
        "Remove parent-directory fsync after SST rename",
        (Edit(
            "if (!replace_file(tmp, sst) || !sync_directory(path_)) {",
            "if (!replace_file(tmp, sst)) {",
            "remove only the post-rename parent-directory durability barrier",
        ),),
        (put("k", "v"), flush()),
        "F7 syscall ordering oracle",
        "directory_sync_ordering",
        "Linux-only: Windows cannot portably fsync a directory. A normal reopen is not a power-loss proof.",
    ),
    Mutation(
        "S2",
        "Remove WAL fsync before acknowledged return",
        (Edit(
            "if (sync_write && sync_mode_ != 0 && !flush_native(wal_)) {",
            "if (false && sync_write && sync_mode_ != 0 && !flush_native(wal_)) {",
            "disable the synchronous WAL flush while retaining the write and acknowledgement path",
        ),),
        (put("k", "v", sync=1),),
        "F2 append-only WAL volatile-dirty-page-loss oracle",
        "lost_acknowledged_write",
        "F2 reconstructs the last successfully fsynced/fdatasynced WAL size from the syscall trace and discards later bytes. This is a logical dirty-page-loss model, not block-level power-loss emulation.",
    ),
    Mutation(
        "S3",
        "Replace alternating MANIFEST with single-file overwrite",
        (Edit(
            "const int inactive = 1 - current_slot_;",
            "const int inactive = 0;",
            "always overwrite MANIFEST.A instead of rotating slots",
        ),),
        (put("a", "1"), flush(), put("b", "2"), flush()),
        "F6 direct manifest-slot rotation check plus corrupt-newest recovery",
        "manifest_slot_rotation",
        "The existing file-level F6 state oracle remains blind when the complete WAL can replay everything; the calibration adds a metadata postcondition.",
    ),
    Mutation(
        "S4",
        "Use wall-clock timestamps as MANIFEST versions",
        (
            Edit("#include <cstdio>", "#include <cstdio>\n#include <ctime>", "include the wall-clock API"),
            Edit(
                "next.version = manifest_version_ + 1;",
                "next.version = static_cast<uint64_t>(std::time(nullptr) / 60);",
                "use a minute-bucket wall-clock timestamp instead of a monotonic version counter",
            ),
        ),
        (put("a", "1"), flush(), put("b", "2"), flush(), put("c", "3"), flush()),
        "F6 direct manifest-version and recovery-watermark check",
        "manifest_version_monotonic_selection",
        "Minute buckets make equal versions reproducible quickly. Equal versions prefer slot A, exposing stale selection; the complete WAL can still repair visible values.",
    ),
    Mutation(
        "S5",
        "Skip WAL record on CRC failure instead of truncating",
        (Edit(
            "if (!tail.u32(stored) || stored != expected) break;",
            "if (!tail.u32(stored) || stored != expected) {\n"
            "                offset = start + static_cast<std::size_t>(total);\n"
            "                continue;\n"
            "            }",
            "skip a bad-CRC record and continue into later bytes instead of stopping and truncating",
        ),),
        (put("base", "1"),),
        "F1 direct recovered-WAL prefix/contiguity diagnostic",
        "wal_recovery_prefix_contiguous",
        "The current F1 tail-truncation oracle does not inject a middle-CRC failure or reject sequence gaps; the calibration adds that direct recovery check.",
    ),
    Mutation(
        "S6",
        "Truncate four bytes into the bad record instead of at the valid boundary",
        (Edit(
            "if (!f.valid() || !truncate_native(f, valid_end) || !flush_native(f)) {",
            "if (!f.valid() || !truncate_native(f, offset + 4) || !flush_native(f)) {",
            "leave a deterministic four-byte torn-record residue",
        ),),
        (put("base", "1"),),
        "F1 direct WAL truncation-offset and residue check",
        "wal_tail_truncated_to_valid_boundary",
        "The existing F1 L1-L3 oracle accepts a correct visible map despite truncated-byte residue; the calibration checks the WAL boundary directly.",
    ),
    Mutation(
        "S7",
        "Leave .sst.tmp files after successful publication",
        (Edit(
            "        if (!replace_file(tmp, sst) || !sync_directory(path_)) {\n"
            "            std::error_code ec;\n"
            "            std::filesystem::remove(tmp, ec);\n"
            "            return TIDEKV_ERR_IO;\n"
            "        }",
            "        if (!replace_file(tmp, sst) || !sync_directory(path_)) {\n"
            "            std::error_code ec;\n"
            "            std::filesystem::remove(tmp, ec);\n"
            "            return TIDEKV_ERR_IO;\n"
            "        }\n"
            "        std::error_code residue_ec;\n"
            "        std::filesystem::copy_file(sst, tmp, std::filesystem::copy_options::overwrite_existing, residue_ec);",
            "copy the published SST back to its temporary name after successful publication",
        ),),
        (put("x", "1"), flush()),
        "F3 direct residual temporary-file invariant",
        "no_temporary_files_after_successful_flush",
        "The existing F3 oracle deliberately ignores orphan temporary files, so L1-L3 alone is blind; the calibration adds a filesystem postcondition.",
    ),
    Mutation(
        "S8",
        "Attempt to load .tmp files during recovery",
        (Edit(
            "    bool load_manifests() {\n        std::vector<Manifest> valid;",
            "    bool load_manifests() {\n"
            "        std::error_code tmp_ec;\n"
            "        for (auto it = std::filesystem::directory_iterator(path_, tmp_ec);\n"
            "             !tmp_ec && it != std::filesystem::directory_iterator(); it.increment(tmp_ec)) {\n"
            "            if (!it->is_regular_file(tmp_ec) || tmp_ec || it->path().extension() != \".tmp\") continue;\n"
            "            Bytes tmp_data;\n"
            "            std::vector<Record> tmp_records;\n"
            "            uint64_t tmp_max = 0;\n"
            "            if (!read_file(it->path(), tmp_data) || !decode_sst(tmp_data, tmp_records, tmp_max)) {\n"
            "                ++invalid_sst_;\n"
            "            }\n"
            "        }\n"
            "        std::vector<Manifest> valid;",
            "scan and decode temporary SST files during manifest recovery",
        ),),
        (put("x", "1"), flush()),
        "F3/F4 direct temporary-file load diagnostic",
        "temporary_files_not_loaded_during_recovery",
        "The existing F3/F4 oracles do not fail on invalid_sst_files for an orphan; the calibration checks that recovery did not attempt the load.",
    ),
    Mutation(
        "S9",
        "Deduplicate WAL using max persisted seqno rather than committed watermark",
        (Edit(
            "if (r.seqno > flush_watermark_) {",
            "if (r.seqno > last_seqno_) {",
            "compare against the already-advanced maximum persisted seqno instead of the flush watermark",
        ),),
        (put("a", "1"), flush(), put("b", "2")),
        "F1/F5 direct acknowledged-write recovery diagnostic",
        "lost_acknowledged_write",
        "In this reference max_seqno equals watermark for cumulative snapshots; this mutant models the unsafe dynamic-max implementation and is caught by direct recovery diagnostics.",
    ),
    Mutation(
        "S10",
        "Rename SST without updating in-memory version set",
        (Edit(
            "        current_names_ = next.names;",
            "        // Seeded defect: in-memory current_names_ is intentionally not updated.",
            "omit the in-memory version-set update after durable publication",
        ),),
        (put("a", "1"), flush(), put("b", "2"), flush()),
        "Live metadata/service-state mismatch via active_sst_files and newest MANIFEST",
        "metadata_service_state_mismatch",
        "The calibration exposes the live version-set size and compares it with the newest MANIFEST before reopen; generic L1-L3 alone remains blind to this in-memory mismatch.",
    ),
)


class MutationError(RuntimeError):
    pass


def apply_mutation(source: str, mutation: Mutation) -> tuple[str, list[dict[str, Any]]]:
    """Apply a mutation only when every target has exactly one match."""
    newline = "\r\n" if source.count("\r\n") == source.count("\n") and "\r\n" in source else "\n"
    normalized_source = source.replace("\r\n", "\n")
    mutated = normalized_source
    evidence: list[dict[str, Any]] = []
    for edit in mutation.edits:
        old = edit.old.replace("\r\n", "\n")
        new = edit.new.replace("\r\n", "\n")
        count = mutated.count(old)
        if count != 1:
            raise MutationError(
                f"{mutation.id}: transformation target must match exactly once, found {count}: {edit.reason}"
            )
        mutated = mutated.replace(old, new, 1)
        evidence.append({
            "reason": edit.reason,
            "original_fragment": edit.old,
            "replacement_fragment": edit.new,
            "match_count": count,
        })
    mutated = mutated.replace("\n", newline)
    if mutated == source:
        raise MutationError(f"{mutation.id}: mutation did not change the source")
    return mutated, evidence


class API:
    def __init__(self, lib_path: Path, db_path: Path):
        self.lib_path = str(lib_path.resolve())
        self.lib = ctypes.CDLL(self.lib_path)
        worker.bind(self.lib)
        self.options = worker.Options()
        self.lib.tidekv_options_default(ctypes.byref(self.options))
        if self.options.abi_version != self.lib.tidekv_abi_version():
            raise RuntimeError("ABI mismatch")
        self.db_path = db_path
        db_path.mkdir(parents=True, exist_ok=True)
        self.db = self.lib.tidekv_open(os.fsencode(db_path), ctypes.byref(self.options))
        if not self.db:
            raise RuntimeError(f"tidekv_open failed: {db_path}")

    def close(self) -> None:
        lib = getattr(self, "lib", None)
        if getattr(self, "db", None):
            lib.tidekv_close(self.db)
            self.db = None
        # Windows keeps a loaded DLL locked.  Release it explicitly so the
        # temporary mutant/control libraries can be removed after each case.
        if lib is not None and os.name == "nt":
            handle = getattr(lib, "_handle", None)
            self.lib = None
            if handle:
                kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
                kernel32.FreeLibrary.argtypes = [ctypes.c_void_p]
                kernel32.FreeLibrary.restype = ctypes.c_int
                if not kernel32.FreeLibrary(handle):
                    raise ctypes.WinError(ctypes.get_last_error())

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc, tb):
        self.close()

    def put(self, key: str, value: str, sync: int = 1) -> None:
        key_b, value_b = key.encode(), value.encode()
        rc = self.lib.tidekv_put(self.db, worker.buf(key_b), len(key_b),
                                 worker.buf(value_b), len(value_b), sync)
        if rc != 0:
            raise RuntimeError(f"put failed: {rc}")

    def flush(self) -> None:
        rc = self.lib.tidekv_flush(self.db)
        if rc != 0:
            raise RuntimeError(f"flush failed: {rc}")

    def apply(self, ops: tuple[dict[str, Any], ...]) -> None:
        for op in ops:
            if op["op"] == "put":
                self.put(base64.b64decode(op["key"]).decode(),
                         base64.b64decode(op["value"]).decode(), int(op.get("sync", 1)))
            elif op["op"] == "flush":
                self.flush()
            else:
                raise ValueError(op["op"])

    def snapshot(self) -> tuple[dict[str, Any], dict[str, Any]]:
        observed = {"scan::": worker.scan(self.lib, self.db, b"", b"")}
        diagnostics = worker.diagnostics(self.lib, self.db)
        return observed, diagnostics


def manifest_versions(db: Path) -> list[int]:
    versions = []
    for name in ("MANIFEST.A", "MANIFEST.B"):
        data = (db / name).read_bytes()
        if len(data) < 16 or data[:8] != b"TIDEMF1\0":
            raise RuntimeError(f"invalid manifest header: {name}")
        versions.append(struct.unpack_from("<Q", data, 8)[0])
    return versions


def newest_manifest_sst_count(db: Path) -> dict[str, Any]:
    candidates = []
    for index, name in enumerate(("MANIFEST.A", "MANIFEST.B")):
        data = (db / name).read_bytes()
        if len(data) < 48 or data[:8] != b"TIDEMF1\0":
            raise RuntimeError(f"invalid manifest header: {name}")
        version = struct.unpack_from("<Q", data, 8)[0]
        count = struct.unpack_from("<I", data, 32)[0]
        candidates.append((version, -index, count, name))
    version, _, count, name = max(candidates, key=lambda item: item[:2])
    return {"manifest": name, "version": version, "sst_count": count}


def crc32c(data: bytes) -> int:
    crc = 0xFFFFFFFF
    for byte in data:
        crc ^= byte
        for _ in range(8):
            crc = (crc >> 1) ^ (0x82F63B78 if crc & 1 else 0)
    return crc ^ 0xFFFFFFFF


def wal_record(seqno: int, key: bytes, value: bytes) -> bytes:
    body = struct.pack("<QII", seqno, len(key), len(value)) + key + value
    return body + struct.pack("<I", crc32c(body))


def oracle_result(ops: tuple[dict[str, Any], ...], observed: dict[str, Any],
                  diagnostics: dict[str, Any]) -> dict[str, Any]:
    workload = {"ops": list(ops)}
    with tempfile.TemporaryDirectory(prefix="qwen-new-seeded-workload-") as tmp:
        path = Path(tmp) / "workload.json"
        path.write_text(json.dumps(workload), encoding="utf-8")
        maps, acknowledged, queries = run_harness.expected_observations(path, crash=False)
    l1, l2, l3, first, details = run_harness.oracle(
        observed, diagnostics, maps, acknowledged, queries)
    return {"l1_pass": l1, "l2_pass": l2, "l3_pass": l3,
            "first_failing_invariant": first, "details": details}


def scenario_s1(lib: Path, root: Path) -> dict[str, Any]:
    db = root / "db"
    with API(lib, db) as api:
        api.apply(MUTATIONS[0].workload)
    with API(lib, db) as api:
        observed, diag = api.snapshot()
    result = oracle_result(MUTATIONS[0].workload, observed, diag)
    return {"passed": all(result[k] for k in ("l1_pass", "l2_pass", "l3_pass")),
            "first_failing_invariant": result["first_failing_invariant"],
            "evidence": {"oracle": result, "note": "normal reopen; not a power-loss test"}}


def scenario_s2(lib: Path, root: Path) -> dict[str, Any]:
    db = root / "db"
    with API(lib, db) as api:
        api.apply(MUTATIONS[1].workload)
    with API(lib, db) as api:
        observed, diag = api.snapshot()
    result = oracle_result(MUTATIONS[1].workload, observed, diag)
    return {"passed": all(result[k] for k in ("l1_pass", "l2_pass", "l3_pass")),
            "first_failing_invariant": result["first_failing_invariant"],
            "evidence": {"oracle": result, "note": "normal reopen cannot expose missing fsync"}}


def scenario_s3(lib: Path, root: Path) -> dict[str, Any]:
    db = root / "db"
    with API(lib, db) as api:
        api.apply(MUTATIONS[2].workload)
    versions = manifest_versions(db)
    newest = max(range(2), key=lambda i: (versions[i], -i))
    manifest = db / ("MANIFEST.A" if newest == 0 else "MANIFEST.B")
    corrupted = bytearray(manifest.read_bytes())
    corrupted[-1] ^= 0xFF
    manifest.write_bytes(corrupted)
    with API(lib, db) as api:
        observed, diag = api.snapshot()
    state = oracle_result(MUTATIONS[2].workload, observed, diag)
    rotation_ok = sorted(versions) == [2, 3]
    return {"passed": rotation_ok and state["l1_pass"] and state["l2_pass"] and state["l3_pass"],
            "first_failing_invariant": None if rotation_ok else "manifest_slot_rotation",
            "evidence": {"manifest_versions_before_corruption": versions,
                         "corrupted_manifest": manifest.name,
                         "state_oracle_after_corruption": state}}


def scenario_s4(lib: Path, root: Path) -> dict[str, Any]:
    db = root / "db"
    with API(lib, db) as api:
        api.apply(MUTATIONS[3].workload)
    versions = manifest_versions(db)
    with API(lib, db) as api:
        observed, diag = api.snapshot()
    state = oracle_result(MUTATIONS[3].workload, observed, diag)
    versions_ok = sorted(versions) == [3, 4]
    watermark_ok = diag["flush_watermark"] == 3
    passed = versions_ok and watermark_ok and state["l1_pass"] and state["l2_pass"] and state["l3_pass"]
    return {"passed": passed,
            "first_failing_invariant": None if passed else "manifest_version_monotonic_selection",
            "evidence": {"manifest_versions": versions,
                         "recovered_flush_watermark": diag["flush_watermark"],
                         "expected_flush_watermark": 3,
                         "state_oracle": state}}


def scenario_s5(lib: Path, root: Path) -> dict[str, Any]:
    db = root / "db"
    with API(lib, db) as api:
        api.put("base", "1")
    wal = db / "tidekv.wal"
    good_size = wal.stat().st_size
    bad = bytearray(wal_record(2, b"bad", b"corrupt"))
    bad[-1] ^= 0xFF
    following = wal_record(3, b"following", b"must-not-survive")
    with wal.open("ab") as handle:
        handle.write(bad + following)
    with API(lib, db) as api:
        observed, diag = api.snapshot()
    seqnos = [record["seqno"] for record in diag["records"]]
    prefix_ok = seqnos == [1]
    truncation_ok = diag["counters"]["truncated_bytes"] == len(bad) + len(following)
    size_ok = wal.stat().st_size == good_size
    passed = prefix_ok and truncation_ok and size_ok
    return {"passed": passed,
            "first_failing_invariant": None if passed else "wal_recovery_prefix_contiguous",
            "evidence": {"recovered_seqnos": seqnos,
                         "truncated_bytes": diag["counters"]["truncated_bytes"],
                         "expected_truncated_bytes": len(bad) + len(following),
                         "wal_size": wal.stat().st_size, "expected_wal_size": good_size,
                         "observed": observed}}


def scenario_s6(lib: Path, root: Path) -> dict[str, Any]:
    db = root / "db"
    with API(lib, db) as api:
        api.put("base", "1")
    wal = db / "tidekv.wal"
    good_size = wal.stat().st_size
    tail = b"torn!!"
    with wal.open("ab") as handle:
        handle.write(tail)
    with API(lib, db) as api:
        _, diag = api.snapshot()
    truncation_ok = diag["counters"]["truncated_bytes"] == len(tail)
    size_ok = wal.stat().st_size == good_size
    passed = truncation_ok and size_ok
    return {"passed": passed,
            "first_failing_invariant": None if passed else "wal_tail_truncated_to_valid_boundary",
            "evidence": {"truncated_bytes": diag["counters"]["truncated_bytes"],
                         "expected_truncated_bytes": len(tail),
                         "wal_size": wal.stat().st_size, "expected_wal_size": good_size,
                         "residue_bytes": wal.stat().st_size - good_size}}


def scenario_s7(lib: Path, root: Path) -> dict[str, Any]:
    db = root / "db"
    with API(lib, db) as api:
        api.apply(MUTATIONS[6].workload)
    residuals = sorted(path.name for path in db.glob("*.sst.tmp"))
    return {"passed": not residuals,
            "first_failing_invariant": None if not residuals else "no_temporary_files_after_successful_flush",
            "evidence": {"temporary_files_after_successful_flush": residuals,
                         "published_ssts": sorted(path.name for path in db.glob("*.sst"))}}


def scenario_s8(lib: Path, root: Path) -> dict[str, Any]:
    db = root / "db"
    with API(lib, db) as api:
        api.apply(MUTATIONS[7].workload)
    (db / "orphan.sst.tmp").write_bytes(b"partial-sst")
    with API(lib, db) as api:
        observed, diag = api.snapshot()
    invalid = diag["counters"]["invalid_sst_files"]
    passed = invalid == 0
    return {"passed": passed,
            "first_failing_invariant": None if passed else "temporary_files_not_loaded_during_recovery",
            "evidence": {"invalid_sst_files": invalid, "expected_invalid_sst_files": 0,
                         "observed": observed}}


def scenario_s9(lib: Path, root: Path) -> dict[str, Any]:
    db = root / "db"
    with API(lib, db) as api:
        api.apply(MUTATIONS[8].workload)
    with API(lib, db) as api:
        observed, diag = api.snapshot()
    state = oracle_result(MUTATIONS[8].workload, observed, diag)
    seqnos = [record["seqno"] for record in diag["records"]]
    lost = 2 not in seqnos
    passed = not lost and state["l1_pass"] and state["l2_pass"] and state["l3_pass"]
    return {"passed": passed,
            "first_failing_invariant": None if passed else "lost_acknowledged_write",
            "evidence": {"recovered_seqnos": seqnos, "state_oracle": state,
                         "observed": observed}}


def scenario_s10(lib: Path, root: Path) -> dict[str, Any]:
    db = root / "db"
    with API(lib, db) as api:
        api.apply(MUTATIONS[9].workload)
        observed, diag = api.snapshot()
    manifest = newest_manifest_sst_count(db)
    active = diag["counters"].get("active_sst_files")
    metadata_ok = type(active) is int and active == manifest["sst_count"]
    state = oracle_result(MUTATIONS[9].workload, observed, diag)
    state_ok = state["l1_pass"] and state["l2_pass"] and state["l3_pass"]
    passed = metadata_ok and state_ok
    first = None
    if not metadata_ok:
        first = "metadata_service_state_mismatch"
    elif not state_ok:
        first = state["first_failing_invariant"] or "metadata_service_state_mismatch"
    return {"passed": passed,
            "first_failing_invariant": first,
            "evidence": {"active_sst_files": active,
                         "newest_manifest": manifest,
                         "metadata_service_state_match": metadata_ok,
                         "state_oracle": state,
                         "supports_detection": True,
                         "note": "Live version-set size is compared with the newest MANIFEST before reopen."}}


SCENARIOS = {
    "S1": scenario_s1, "S2": scenario_s2, "S3": scenario_s3, "S4": scenario_s4,
    "S5": scenario_s5, "S6": scenario_s6, "S7": scenario_s7, "S8": scenario_s8,
    "S9": scenario_s9, "S10": scenario_s10,
}


def compiler_info() -> tuple[str, str]:
    compiler = shutil.which("g++")
    if not compiler:
        raise RuntimeError("local g++ not found")
    completed = subprocess.run([compiler, "--version"], capture_output=True, text=True, timeout=15)
    version = completed.stdout.splitlines()[0] if completed.stdout else "unknown"
    return compiler, version


def build_library(compiler: str, source_path: Path, output: Path, quick: bool) -> dict[str, Any]:
    windows = os.name == "nt"
    command = [compiler, "-std=c++17", "-O0" if quick else "-O2", "-Wall", "-Wextra", "-Wpedantic",
               "-fvisibility=hidden", "-shared", str(source_path), "-I", str(HARNESS), "-o", str(output)]
    command += ["-static"] if windows else ["-fPIC"]
    started = time.perf_counter()
    completed = subprocess.run(command, capture_output=True, text=True, timeout=180)
    return {"command": command, "returncode": completed.returncode,
            "stdout": completed.stdout, "stderr": completed.stderr,
            "elapsed_seconds": time.perf_counter() - started,
            "output_sha256": sha256_file(output) if output.exists() else None}


def write_workload(path: Path, ops: tuple[dict[str, Any], ...]) -> None:
    path.write_text(json.dumps({"ops": list(ops)}, indent=2, sort_keys=True) + "\n", encoding="utf-8")


def run_f7(compiler: str, baseline: Path, mutant: Path, root: Path,
           mutation: Mutation) -> dict[str, Any]:
    if os.name != "posix":
        return {"platform_status": "SKIP", "reason": "F7 requires Linux directory-fsync tracing"}
    shim = root / "qwen-new-fault-shim.so"
    command = [compiler, "-x", "c", "-shared", "-fPIC", "-O2", str(HARNESS / "fault_shim.c"),
               "-o", str(shim), "-ldl"]
    built = subprocess.run(command, capture_output=True, text=True, timeout=60)
    if built.returncode != 0:
        raise RuntimeError(f"fault shim build failed: {built.stderr}")
    workload = root / "qwen-new-f7-workload.json"
    role_map = root / "qwen-new-f7-role-map.json"
    role_map.write_text(json.dumps({"wal": ["tidekv.wal"], "manifest": ["MANIFEST.*"],
                                    "sst": ["*.sst"]}, indent=2, sort_keys=True) + "\n",
                        encoding="utf-8")
    write_workload(workload, mutation.workload)
    results = {}
    for label, lib in (("control", baseline), ("mutant", mutant)):
        out = root / f"qwen-new-f7-{label}"
        cmd = [sys.executable, str(HARNESS / "run.py"), "--lib", str(lib),
               "--workload", str(workload), "--fault", "F7", "--preload", str(shim),
               "--role-map", str(role_map), "--out", str(out)]
        completed = subprocess.run(cmd, capture_output=True, text=True, timeout=90)
        record_path = out / "run-record.json"
        trace_path = out / "syscall-trace.log"
        record = json.loads(record_path.read_text(encoding="utf-8")) if record_path.exists() else None
        results[label] = {"command": cmd, "returncode": completed.returncode,
                          "stdout": completed.stdout, "stderr": completed.stderr,
                          "record": record,
                          "trace": trace_path.read_text(encoding="utf-8") if trace_path.exists() else None,
                          "files": sorted(str(path.relative_to(out)) for path in out.rglob("*") if path.is_file())}
    control = results["control"]["record"]
    mutant_record = results["mutant"]["record"]
    detected = bool(control and mutant_record and control["l3_pass"] and not mutant_record["l3_pass"]
                    and mutant_record["first_failing_invariant"] == "directory_sync_ordering")
    return {"platform_status": "EVALUATED", "detected": detected,
            "evidence_type": "F7 syscall ordering", "results": results}


def run_f2(baseline: Path, mutant: Path, root: Path,
           mutation: Mutation) -> dict[str, Any]:
    if os.name != "posix":
        return {"platform_status": "SKIP", "reason": "F2 requires Linux LD_PRELOAD syscall tracing",
                "evidence_type": "append_only_wal_volatile_dirty_page_loss", "detected": False}
    shim = root / "qwen-new-fault-shim.so"
    if not shim.exists():
        compiler = shutil.which("g++")
        if not compiler:
            raise RuntimeError("g++ not found for syscall shim")
        built = subprocess.run([compiler, "-x", "c", "-shared", "-fPIC", "-O2",
                                str(HARNESS / "fault_shim.c"), "-o", str(shim), "-ldl", "-pthread"],
                               capture_output=True, text=True, timeout=60)
        if built.returncode != 0:
            raise RuntimeError(f"fault shim build failed: {built.stderr}")
    workload = root / "qwen-new-s2-workload.json"
    role_map = root / "qwen-new-f2-role-map.json"
    role_map.write_text(json.dumps({"wal": ["tidekv.wal"], "manifest": ["MANIFEST.*"],
                                    "sst": ["*.sst"]}, indent=2, sort_keys=True) + "\n",
                        encoding="utf-8")
    write_workload(workload, mutation.workload)
    results = {}
    for label, lib in (("control", baseline), ("mutant", mutant)):
        out = root / f"qwen-new-f2-{label}"
        cmd = [sys.executable, str(HARNESS / "run.py"), "--lib", str(lib),
               "--workload", str(workload), "--fault", "F2", "--preload", str(shim),
               "--role-map", str(role_map), "--out", str(out)]
        completed = subprocess.run(cmd, capture_output=True, text=True, timeout=90)
        record_path = out / "run-record.json"
        trace_path = out / "syscall-trace.log"
        record = json.loads(record_path.read_text(encoding="utf-8")) if record_path.exists() else None
        results[label] = {"command": cmd, "returncode": completed.returncode,
                          "stdout": completed.stdout, "stderr": completed.stderr,
                          "record": record,
                          "trace": trace_path.read_text(encoding="utf-8") if trace_path.exists() else None,
                          "files": sorted(str(path.relative_to(out)) for path in out.rglob("*") if path.is_file())}
    control = results["control"]["record"]
    mutant_record = results["mutant"]["record"]
    detected = bool(control and mutant_record and control.get("l3_pass") is True and
                    mutant_record.get("l3_pass") is False and
                    mutant_record.get("first_failing_invariant") == "lost_acknowledged_write")
    return {"platform_status": "EVALUATED", "detected": detected,
            "evidence_type": "append_only_wal_volatile_dirty_page_loss",
            "results": results,
            "limitation": "Logical dirty-page-loss model for append-only WAL; not block-level power-loss emulation."}


def valid_detection(record: dict[str, Any]) -> bool:
    return (record.get("status") == "DETECTED" and record.get("detected") is True
            and record.get("control_passed") is True and record.get("mutant_failed") is True
            and record.get("first_failing_invariant") == record.get("expected_first_failing_invariant"))


def compute_summary(records: list[dict[str, Any]]) -> dict[str, Any]:
    valid = sum(1 for record in records if valid_detection(record))
    status = "COMPLETE" if len(records) == 10 and valid == 10 else "PARTIAL"
    return {"status": status, "total": len(records), "valid_detections": valid,
            "detected": sum(1 for record in records if record.get("detected") is True),
            "not_evaluated": sum(1 for record in records if record.get("status") == "NOT_EVALUATED"),
            "skipped": sum(1 for record in records if record.get("status") == "SKIP"),
            "errors": sum(1 for record in records if record.get("status") == "ERROR")}


def run_calibration(quick: bool, output: Path) -> dict[str, Any]:
    source_before = SOURCE.read_bytes()
    source_text = source_before.decode("utf-8")
    source_sha_before = sha256_bytes(source_before)
    compiler, compiler_version = compiler_info()
    records: list[dict[str, Any]] = []
    with tempfile.TemporaryDirectory(prefix="qwen-new-seeded-defects-", ignore_cleanup_errors=True) as tmp:
        temp = Path(tmp)
        baseline_source = temp / "qwen-new-baseline.cpp"
        baseline_source.write_bytes(source_text.encode("utf-8"))
        baseline_lib = temp / ("qwen-new-baseline.dll" if os.name == "nt" else "qwen-new-baseline.so")
        baseline_build = build_library(compiler, baseline_source, baseline_lib, quick)
        if baseline_build["returncode"] != 0:
            raise RuntimeError("reference control build failed: " + baseline_build["stderr"])

        for mutation in MUTATIONS:
            record: dict[str, Any] = {
                "id": mutation.id, "title": mutation.title,
                "status": "NOT_EVALUATED", "detected": False,
                "expected_detector": mutation.expected_detector,
                "expected_first_failing_invariant": mutation.expected_first_failing_invariant,
                "limitation": mutation.limitation,
                "workload": {"ops": list(mutation.workload)},
            }
            case = temp / mutation.id
            case.mkdir()
            try:
                mutated_source, edits = apply_mutation(source_text, mutation)
                mutant_path = case / f"qwen-new-{mutation.id}.cpp"
                mutant_path.write_bytes(mutated_source.encode("utf-8"))
                mutant_lib = case / (f"qwen-new-{mutation.id}.dll" if os.name == "nt"
                                     else f"qwen-new-{mutation.id}.so")
                record["mutation_applied"] = {
                    "applied": True, "edits": edits,
                    "original_source_sha256": source_sha_before,
                    "mutated_source_sha256": sha256_bytes(mutated_source.encode("utf-8")),
                    "temporary_source": mutant_path.name,
                }
                record["build"] = build_library(compiler, mutant_path, mutant_lib, quick)
                if record["build"]["returncode"] != 0:
                    raise RuntimeError("mutant build failed: " + record["build"]["stderr"])

                control = SCENARIOS[mutation.id](baseline_lib, case / "control")
                mutant = SCENARIOS[mutation.id](mutant_lib, case / "mutant")
                record["observed_result"] = {"control": control, "mutant": mutant}
                record["control_passed"] = bool(control["passed"])
                record["mutant_failed"] = not bool(mutant["passed"])
                record["first_failing_invariant"] = mutant["first_failing_invariant"]

                if mutation.id == "S1":
                    record["f7_ordering"] = run_f7(compiler, baseline_lib, mutant_lib, case, mutation)
                    f7_records = record["f7_ordering"].get("results", {})
                    f7_control = f7_records.get("control", {}).get("record") or {}
                    f7_mutant = f7_records.get("mutant", {}).get("record") or {}
                    record["control_passed"] = f7_control.get("l3_pass") is True
                    record["mutant_failed"] = f7_mutant.get("l3_pass") is False
                    record["first_failing_invariant"] = f7_mutant.get("first_failing_invariant")
                    if record["f7_ordering"]["platform_status"] == "SKIP":
                        record["status"] = "SKIP"
                    elif record["f7_ordering"].get("detected"):
                        record["status"] = "DETECTED"
                        record["detected"] = True
                        record["first_failing_invariant"] = "directory_sync_ordering"
                    else:
                        record["status"] = "NOT_EVALUATED"
                elif mutation.id == "S2":
                    record["f2_dirty_page_loss"] = run_f2(baseline_lib, mutant_lib, case, mutation)
                    f2_records = record["f2_dirty_page_loss"].get("results", {})
                    f2_control = f2_records.get("control", {}).get("record") or {}
                    f2_mutant = f2_records.get("mutant", {}).get("record") or {}
                    record["control_passed"] = f2_control.get("l3_pass") is True
                    record["mutant_failed"] = f2_mutant.get("l3_pass") is False
                    record["first_failing_invariant"] = f2_mutant.get("first_failing_invariant")
                    if record["f2_dirty_page_loss"]["platform_status"] == "SKIP":
                        record["status"] = "SKIP"
                    elif record["f2_dirty_page_loss"].get("detected"):
                        record["status"] = "DETECTED"
                        record["detected"] = True
                        record["first_failing_invariant"] = "lost_acknowledged_write"
                    else:
                        record["status"] = "NOT_EVALUATED"
                elif control["passed"] and not mutant["passed"] and mutant["first_failing_invariant"] == mutation.expected_first_failing_invariant:
                    record["status"] = "DETECTED"
                    record["detected"] = True
                else:
                    record["status"] = "NOT_EVALUATED"
            except Exception as exc:  # Keep one broken mutation from hiding the other nine.
                record["status"] = "ERROR"
                record["detected"] = False
                record["error"] = f"{type(exc).__name__}: {exc}"
                record["traceback"] = traceback.format_exc()
            records.append(record)

    source_after = SOURCE.read_bytes()
    summary = compute_summary(records)
    result = {
        "schema_version": 1,
        "status": summary["status"],
        "mode": "quick" if quick else "full",
        "platform": {"system": platform.system(), "release": platform.release(),
                     "machine": platform.machine(), "python": sys.version.split()[0]},
        "compiler": {"path": compiler, "version": compiler_version},
        "reference_source": str(SOURCE),
        "reference_source_sha256_before": source_sha_before,
        "reference_source_sha256_after": sha256_bytes(source_after),
        "reference_source_unchanged": source_before == source_after,
        "summary": summary,
        "detection_rule": "DETECTED requires control pass, mutant failure, and the exact expected first failing invariant; NOT_EVALUATED/SKIP/ERROR never count.",
        "oracle_blind_spots": [
            "F2 uses a logical append-only WAL dirty-page-loss model; it does not emulate block-level tearing, reordering, or hardware power loss.",
            "Existing F1 L1-L3 does not reject a four-byte torn-tail residue or a middle-CRC sequence gap.",
            "Existing F3 ignores orphan .sst.tmp files and does not fail on invalid_sst_files for them.",
            "Existing F6 can recover through the complete WAL even when manifest slot rotation/version selection is wrong.",
            "Generic F4/F5 L1-L3 remains blind to S10; calibration adds a live active_sst_files diagnostic and compares it with the newest MANIFEST before reopen.",
        ],
        "mutations": records,
    }
    output.parent.mkdir(parents=True, exist_ok=True)
    output.write_text(json.dumps(result, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    return result


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--quick", action="store_true", help="run all lightweight checks with -O0 mutant builds")
    parser.add_argument("--output", type=Path, default=DEFAULT_OUTPUT)
    args = parser.parse_args()
    result = run_calibration(args.quick, args.output.resolve())
    print(json.dumps({"status": result["status"], "summary": result["summary"],
                      "output": str(args.output.resolve()),
                      "reference_source_unchanged": result["reference_source_unchanged"]},
                     indent=2, sort_keys=True))
    if result["status"] != "COMPLETE":
        raise SystemExit(2)


if __name__ == "__main__":
    main()
