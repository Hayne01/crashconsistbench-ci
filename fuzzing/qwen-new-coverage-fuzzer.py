#!/usr/bin/env python3
"""Deterministic execution/oracle fuzzer with optional real gcov edge feedback.

Every iteration uses a fresh database and a separate C++ driver process. Controlled
abrupt exits are followed by a separate recovery process; they are not power-loss tests.
"""
from __future__ import annotations

import argparse
import base64
import copy
import ctypes
from dataclasses import dataclass, field
from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path
import platform
import random
import shutil
import signal
import subprocess
import sys
import time
from typing import Any, Iterable

HERE = Path(__file__).resolve().parent
ROOT = HERE.parent
DEFAULT_OUTPUT = HERE / "qwen-new-fuzz-result.json"
DEFAULT_RUN_DIR = HERE / "qwen-new-fuzz-run"
DEFAULT_DRIVER = HERE / "qwen-new-build" / ("qwen-new-fuzz-driver.exe" if os.name == "nt" else "qwen-new-fuzz-driver")
DEFAULT_LIBRARY = ROOT / "harness" / ("libtidekv.dll" if os.name == "nt" else "libtidekv.so")
DEFAULT_BUILD = HERE / "qwen-new-build" / "qwen-new-build.json"
MAX_OPS = 512
MAX_FILE_OPS = 64


def utc_now() -> str:
    return datetime.now(timezone.utc).isoformat()


def sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def sha256_file(path: Path) -> str:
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
    return buffer.value if length else str(path.resolve())


def write_json(path: Path, value: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(path.name + ".tmp")
    temporary.write_text(json.dumps(value, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    temporary.replace(path)


def read_json(path: Path) -> Any:
    return json.loads(path.read_text(encoding="utf-8"))


def encode_hex(data: bytes) -> str:
    return data.hex()


def mutation(op: str, key: bytes = b"", value: bytes = b"", sync: int = 1) -> dict[str, Any]:
    result: dict[str, Any] = {"op": op, "key": encode_hex(key)}
    if op == "put":
        result["value"] = encode_hex(value)
        result["sync"] = sync
    elif op == "delete":
        result["sync"] = sync
    return result


def scan(lower: bytes = b"", upper: bytes = b"") -> dict[str, Any]:
    return {"op": "scan", "lower": encode_hex(lower), "upper": encode_hex(upper)}


def file_op(path: str, action: str, **values: Any) -> dict[str, Any]:
    return {"before_reopen": 0, "path": path, "action": action, **values}


def boundary_seeds() -> list[tuple[str, dict[str, Any]]]:
    recovery_prefix = [
        mutation("put", b"x", b"one"),
        {"op": "flush"},
        mutation("put", b"y", b"two"),
        {"op": "flush"},
        mutation("put", b"z", b"three"),
    ]
    seeds: list[tuple[str, dict[str, Any]]] = [
        ("empty-key-value", {"ops": [
            mutation("put", b"", b""), {"op": "get", "key": ""}, scan(),
            mutation("delete", b""), {"op": "get", "key": ""}, scan(),
            {"op": "flush"}, {"op": "flush"}, {"op": "reopen"}, scan(),
        ]}),
        ("nul-binary-bounds", {"ops": [
            mutation("put", b"\x00", b"\x00\xff\x80"),
            mutation("put", b"\x80", b"high\x00"),
            mutation("put", b"a", b"A"), mutation("put", b"aa", b"AA"),
            mutation("delete", b"aa"), scan(b"a", b"a\x00"),
            scan(b"\x00", b"\x80"), {"op": "get", "key": "00"},
            {"op": "get", "key": "ff"}, {"op": "reopen"}, scan(),
        ]}),
        ("multiple-flush-reopen", {"ops": recovery_prefix + [
            {"op": "flush"}, {"op": "flush"}, {"op": "reopen"}, scan(),
            mutation("put", b"x", b"updated"), {"op": "flush"},
            {"op": "reopen"}, {"op": "get", "key": "78"}, scan(),
        ]}),
        ("empty-database-flush", {"ops": [{"op": "flush"}, {"op": "reopen"}, scan(), {"op": "get", "key": ""}]}),
        ("delete-flush-reopen", {"ops": [
            mutation("put", b"gone", b"old"), mutation("put", b"keep", b"yes"),
            mutation("delete", b"gone"), {"op": "flush"}, {"op": "reopen"},
            {"op": "get", "key": encode_hex(b"gone")}, scan(),
        ]}),
        ("wal-torn-tail", {"ops": recovery_prefix + [{"op": "reopen"}, scan()],
                           "file_ops": [file_op("@WAL", "append", data=encode_hex(b"torn!!"))]}),
        ("wal-bitflip-tail", {"ops": recovery_prefix + [{"op": "reopen"}, scan()],
                              "file_ops": [file_op("@WAL", "bitflip", offset=-1, mask="ff")]}),
        ("wal-truncate-tail", {"ops": recovery_prefix + [{"op": "reopen"}, scan()],
                               "file_ops": [file_op("@WAL", "truncate", remove=3)]}),
        ("manifest-a-bitflip", {"ops": recovery_prefix + [{"op": "reopen"}, scan()],
                                "file_ops": [file_op("@MANIFEST_A", "bitflip", offset=-1, mask="01")]}),
        ("manifest-b-bitflip", {"ops": recovery_prefix + [{"op": "reopen"}, scan()],
                                "file_ops": [file_op("@MANIFEST_B", "bitflip", offset=-1, mask="01")]}),
        ("newest-sst-bitflip", {"ops": recovery_prefix + [{"op": "reopen"}, scan()],
                                "file_ops": [file_op("@NEWEST_SST", "bitflip", offset=-1, mask="80")]}),
        ("manifest-and-wal-torn", {"ops": recovery_prefix + [{"op": "reopen"}, scan()],
                                   "file_ops": [file_op("@MANIFEST_B", "bitflip", offset=-1, mask="01"),
                                                file_op("@WAL", "append", data=encode_hex(b"partial"))]}),
        ("large-binary-value", {"ops": [
            mutation("put", bytes(range(64)), bytes(range(256)) * 128),
            {"op": "get", "key": encode_hex(bytes(range(64)))},
            {"op": "flush"}, {"op": "reopen"}, scan(),
        ]}),
    ]
    return seeds


def validate_workload(workload: dict[str, Any], max_input_bytes: int) -> None:
    if not isinstance(workload, dict) or not isinstance(workload.get("ops"), list):
        raise ValueError("workload must be an object with an ops array")
    if len(workload["ops"]) > MAX_OPS:
        raise ValueError(f"operation count exceeds {MAX_OPS}")
    if len(workload.get("file_ops", [])) > MAX_FILE_OPS:
        raise ValueError(f"file_ops count exceeds {MAX_FILE_OPS}")
    for index, op in enumerate(workload["ops"]):
        if not isinstance(op, dict) or op.get("op") not in {"put", "delete", "flush", "reopen", "scan", "get"}:
            raise ValueError(f"invalid operation at index {index}")
        for member in ("key", "value", "lower", "upper"):
            if member in op:
                value = op[member]
                if not isinstance(value, str) or len(value) % 2:
                    raise ValueError(f"invalid {member} hex at operation {index}")
                bytes.fromhex(value)
        if op.get("op") in {"put", "delete"} and op.get("sync", 1) not in (0, 1):
            raise ValueError(f"invalid sync at operation {index}")
    for op in workload.get("file_ops", []):
        if not isinstance(op, dict) or op.get("action") not in {"bitflip", "truncate", "append", "replace"}:
            raise ValueError("invalid file operation")
        if not isinstance(op.get("path"), str) or op.get("before_reopen", 0) < 0:
            raise ValueError("invalid file operation path/index")
        for member in ("data", "mask"):
            if member in op:
                bytes.fromhex(op[member])
    encoded = json.dumps(workload, separators=(",", ":"), sort_keys=True).encode("utf-8")
    if len(encoded) > max_input_bytes:
        raise ValueError(f"serialized input exceeds {max_input_bytes} bytes")


def key_pool(workload: dict[str, Any]) -> list[bytes]:
    keys = [b"", b"\x00", b"a", b"aa", b"\x80", b"\xff"]
    for op in workload["ops"]:
        if "key" in op:
            keys.append(bytes.fromhex(op["key"]))
        for member in ("lower", "upper"):
            if member in op:
                keys.append(bytes.fromhex(op[member]))
    return keys


def random_bytes(rng: random.Random, maximum: int, boundary: bool = True) -> bytes:
    length = rng.randrange(maximum + 1)
    if boundary and rng.random() < 0.55:
        alphabet = [0, 1, 0x7F, 0x80, 0xFF, ord("a"), ord("x")]
        return bytes(rng.choice(alphabet) for _ in range(length))
    return rng.randbytes(length)


def mutate_workload(parent: dict[str, Any], rng: random.Random) -> tuple[dict[str, Any], str]:
    workload = copy.deepcopy(parent)
    keys = key_pool(workload)
    choice = rng.randrange(9)
    ops = workload["ops"]
    if choice in (0, 1, 2):
        kind = rng.choice(["put", "put", "delete", "get", "scan", "flush", "reopen"])
        if kind == "put":
            key = rng.choice(keys) if rng.random() < 0.65 else random_bytes(rng, 24)
            value = random_bytes(rng, 96)
            op = mutation(kind, key, value, rng.randrange(2))
        elif kind == "delete":
            op = mutation(kind, rng.choice(keys), sync=rng.randrange(2))
        elif kind == "get":
            op = {"op": kind, "key": encode_hex(rng.choice(keys))}
        elif kind == "scan":
            lower, upper = rng.choice(keys), rng.choice(keys)
            op = scan(lower, upper)
        else:
            op = {"op": kind}
        position = rng.randrange(len(ops) + 1)
        ops.insert(position, op)
        description = f"insert:{kind}"
    elif choice == 3 and len(ops) > 1:
        del ops[rng.randrange(len(ops))]
        description = "delete-op"
    elif choice == 4:
        index = rng.randrange(len(ops))
        op = ops[index]
        if "key" in op:
            data = bytearray(bytes.fromhex(op["key"]))
            if data and rng.random() < 0.8:
                data[rng.randrange(len(data))] ^= 1 << rng.randrange(8)
            else:
                data.extend(random_bytes(rng, 4))
            op["key"] = encode_hex(bytes(data))
            description = "mutate-key"
        else:
            ops[index] = {"op": "flush"}
            description = "replace-flush"
    elif choice == 5:
        candidates = [op for op in ops if op["op"] == "put"]
        if candidates:
            op = rng.choice(candidates)
            data = bytearray(bytes.fromhex(op.get("value", "")))
            if data and rng.random() < 0.8:
                data[rng.randrange(len(data))] ^= 1 << rng.randrange(8)
            else:
                data.extend(random_bytes(rng, 16))
            op["value"] = encode_hex(bytes(data))
            description = "mutate-value"
        else:
            ops.insert(0, mutation("put", b"mutation", random_bytes(rng, 32)))
            description = "insert-put"
    elif choice == 6:
        writes = [op for op in ops if op["op"] in {"put", "delete"}]
        if writes:
            rng.choice(writes)["sync"] = 1 - rng.choice(writes).get("sync", 1)
            description = "toggle-sync"
        else:
            ops.append({"op": "flush"})
            description = "append-flush"
    elif choice == 7:
        if len(ops) > 2:
            start = rng.randrange(len(ops) - 1)
            end = rng.randrange(start + 1, len(ops) + 1)
            del ops[start:end]
            description = "delete-range"
        else:
            ops.append(scan())
            description = "append-scan"
    else:
        files = workload.setdefault("file_ops", [])
        action = rng.choice(["bitflip", "truncate", "append"])
        path = rng.choice(["@WAL", "@MANIFEST_A", "@MANIFEST_B", "@NEWEST_SST"])
        if action == "bitflip":
            op = file_op(path, action, offset=-rng.randrange(1, 33), mask=f"{rng.randrange(1, 256):02x}")
        elif action == "truncate":
            op = file_op(path, action, remove=rng.randrange(1, 33))
        else:
            op = file_op(path, action, data=encode_hex(rng.randbytes(rng.randrange(0, 17))))
        files.append(op)
        reopen_indices = [i for i, item in enumerate(ops) if item.get("op") == "reopen"]
        if reopen_indices:
            target = reopen_indices[-1]
            op["before_reopen"] = sum(1 for item in ops[:target] if item.get("op") == "reopen")
            if path == "@NEWEST_SST" and not any(item.get("op") == "flush" for item in ops[:target]):
                ops.insert(target, {"op": "flush"})
        else:
            ops.append({"op": "reopen"})
        description = f"file:{path}:{action}"
    if workload.get("file_ops"):
        reopen_indices = [i for i, item in enumerate(ops) if item.get("op") == "reopen"]
        if not reopen_indices:
            ops.append({"op": "reopen"})
            reopen_indices = [len(ops) - 1]
        target = reopen_indices[-1]
        if (any(item.get("path") == "@NEWEST_SST" for item in workload["file_ops"]) and
                not any(item.get("op") == "flush" for item in ops[:target])):
            ops.insert(target, {"op": "flush"})
            target += 1
        before = sum(1 for item in ops[:target] if item.get("op") == "reopen")
        for item in workload["file_ops"]:
            item["before_reopen"] = before
    if len(ops) > MAX_OPS:
        del ops[MAX_OPS:]
    if len(workload.get("file_ops", [])) > MAX_FILE_OPS:
        workload["file_ops"] = workload["file_ops"][-MAX_FILE_OPS:]
    return workload, description


def crash_point(workload: dict[str, Any]) -> int | None:
    count = 0
    for op in workload["ops"]:
        if op["op"] in {"put", "delete"}:
            if op.get("sync", 1) != 1:
                return count or None
            count += 1
    return count or None


@dataclass
class ProcessResult:
    returncode: int | None
    elapsed_seconds: float
    timed_out: bool = False
    stdout: str = ""
    stderr: str = ""


def run_process(command: list[str], cwd: Path, timeout: float, log_path: Path,
                environment: dict[str, str], phase: str) -> ProcessResult:
    log_path.parent.mkdir(parents=True, exist_ok=True)
    started = time.perf_counter()
    process: subprocess.Popen[str] | None = None
    stdout = stderr = ""
    timed_out = False
    kwargs: dict[str, Any] = {}
    if os.name == "nt":
        kwargs["creationflags"] = getattr(subprocess, "CREATE_NO_WINDOW", 0)
    else:
        kwargs["start_new_session"] = True
    try:
        process = subprocess.Popen(command, cwd=cwd, env=environment, stdout=subprocess.PIPE,
                                   stderr=subprocess.PIPE, text=True, errors="replace", **kwargs)
        stdout, stderr = process.communicate(timeout=timeout)
    except subprocess.TimeoutExpired:
        timed_out = True
        if process is not None:
            if os.name == "nt":
                process.kill()
            else:
                try:
                    os.killpg(process.pid, signal.SIGKILL)
                except ProcessLookupError:
                    process.kill()
            stdout, stderr = process.communicate()
    except OSError as exc:
        stderr = f"process launch failed: {exc}"
    elapsed = time.perf_counter() - started
    returncode = process.returncode if process is not None else None
    log = (f"PHASE: {phase}\nCOMMAND: {subprocess.list2cmdline(command)}\nCWD: {cwd}\n"
           f"TIMEOUT_SECONDS: {timeout}\nTIMED_OUT: {timed_out}\nEXIT: {returncode}\n"
           f"ELAPSED_SECONDS: {elapsed:.9f}\nSTDOUT:\n{stdout}\nSTDERR:\n{stderr}\n")
    log_path.write_text(log, encoding="utf-8")
    return ProcessResult(returncode, elapsed, timed_out, stdout, stderr)


def is_windows_exception(code: int | None) -> bool:
    return os.name == "nt" and code is not None and (code & 0xFFFFFFFF) >= 0xC0000000


def load_driver_result(path: Path) -> dict[str, Any]:
    if not path.is_file():
        return {}
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
        return value if isinstance(value, dict) else {}
    except (OSError, json.JSONDecodeError):
        return {}


def gcov_edges(document: dict[str, Any], source: Path) -> tuple[set[str], dict[str, int]]:
    edges: set[str] = set()
    counts: dict[str, int] = {}
    canonical_source = str(source.resolve())
    short_source = windows_short_path(source)
    source_names = {source.name.casefold(), Path(short_source).name.casefold()}
    for file_record in document.get("files", []):
        raw_filename = str(file_record.get("file", ""))
        filename = raw_filename.replace("\\", "/")
        try:
            resolved_filename = str(Path(raw_filename).resolve())
        except OSError:
            resolved_filename = filename
        if not (Path(filename).name.casefold() in source_names or
                os.path.normcase(resolved_filename) == os.path.normcase(canonical_source) or
                os.path.normcase(filename) == os.path.normcase(short_source.replace("\\", "/"))):
            continue
        source_id = canonical_source
        for function in file_record.get("functions", []):
            if int(function.get("execution_count", 0)) > 0:
                edge = f"function:{source_id}:{function.get('name', '?')}:{function.get('start_line', 0)}"
                edges.add(edge); counts[edge] = counts.get(edge, 0) + int(function["execution_count"])
        for line in file_record.get("lines", []):
            number = line.get("line_number", 0)
            count = int(line.get("count", 0))
            if count > 0:
                edge = f"block:{source_id}:{number}"
                edges.add(edge); counts[edge] = counts.get(edge, 0) + count
            for index, branch in enumerate(line.get("branches", [])):
                branch_count = int(branch.get("count", 0))
                if branch_count > 0:
                    edge = (f"branch:{source_id}:{number}:{index}:"
                            f"{int(branch.get('fallthrough', 0))}:{int(branch.get('throw', 0))}")
                    edges.add(edge); counts[edge] = counts.get(edge, 0) + branch_count
    return edges, counts


@dataclass
class CoverageResult:
    status: str
    edges: set[str] = field(default_factory=set)
    counts: dict[str, int] = field(default_factory=dict)
    diagnostics: list[str] = field(default_factory=list)
    commands: list[str] = field(default_factory=list)


class CoverageCollector:
    def __init__(self, notes: Iterable[Path], source: Path, gcov: str | None):
        self.notes = [Path(note) for note in notes]
        self.source = source
        self.gcov = gcov or shutil.which("gcov")
        self.reason = ""

    def collect(self, prefix: Path, work: Path) -> CoverageResult:
        diagnostics: list[str] = []
        commands: list[str] = []
        if not self.notes:
            return CoverageResult("unavailable", diagnostics=["no reference gcov notes supplied; coverage guidance disabled"])
        if not self.gcov:
            return CoverageResult("unavailable", diagnostics=["gcov executable not found"])
        work.mkdir(parents=True, exist_ok=True)
        all_edges: set[str] = set()
        all_counts: dict[str, int] = {}
        emitted = 0
        for index, note in enumerate(self.notes):
            if not note.is_file():
                diagnostics.append(f"missing gcov note: {note}")
                continue
            data_files = sorted(prefix.rglob(note.with_suffix(".gcda").name))
            if not data_files:
                diagnostics.append(f"no .gcda emitted for {note.name} under {prefix}")
                continue
            emitted += len(data_files)
            for data_index, data_file in enumerate(data_files):
                destination = work / f"qwen-new-gcov-{index:03d}-{data_index:03d}"
                destination.mkdir(parents=True, exist_ok=True)
                local_note = destination / note.name
                local_data = destination / data_file.name
                shutil.copy2(note, local_note)
                shutil.copy2(data_file, local_data)
                command = [self.gcov, "--branch-probabilities", "--json-format", "--stdout", local_note.name]
                commands.append(subprocess.list2cmdline(command))
                try:
                    result = subprocess.run(command, cwd=windows_short_path(destination), capture_output=True,
                                            text=True, errors="replace", timeout=30)
                except (OSError, subprocess.SubprocessError) as exc:
                    diagnostics.append(f"gcov launch failed for {note.name}: {exc}")
                    continue
                if result.stderr.strip():
                    diagnostics.append(f"gcov stderr ({note.name}): {result.stderr.strip()}")
                if result.returncode:
                    diagnostics.append(f"gcov exit {result.returncode} for {note.name}")
                    continue
                try:
                    document = json.loads(result.stdout)
                except json.JSONDecodeError as exc:
                    diagnostics.append(f"invalid gcov JSON for {note.name}: {exc}")
                    continue
                edges, counts = gcov_edges(document, self.source)
                if not edges:
                    diagnostics.append(f"gcov JSON had no executed reference blocks/branches for {note.name}")
                all_edges.update(edges)
                for edge, count in counts.items():
                    all_counts[edge] = all_counts.get(edge, 0) + count
        if not emitted:
            diagnostics.append("coverage unavailable: the instrumented target emitted no .gcda files")
            return CoverageResult("unavailable", diagnostics=diagnostics, commands=commands)
        if not all_edges:
            diagnostics.append("coverage unavailable: gcov produced no trustworthy executed reference edges")
            return CoverageResult("unavailable", diagnostics=diagnostics, commands=commands)
        return CoverageResult("available", all_edges, all_counts, diagnostics, commands)


@dataclass
class CorpusEntry:
    workload: dict[str, Any]
    path: Path
    digest: str
    parent: str | None = None
    mutation: str | None = None
    new_edges: int = 0
    selections: int = 0


class Supervisor:
    def __init__(self, args: argparse.Namespace):
        self.args = args
        self.driver = args.driver.resolve()
        self.library = args.lib.resolve()
        self.output = args.output.resolve()
        self.run_root = args.run_dir.resolve()
        self.rng = random.Random(args.seed)
        self.corpus: list[CorpusEntry] = []
        self.seen_edges: set[str] = set()
        self.edge_counts: dict[str, int] = {}
        self.records: list[dict[str, Any]] = []
        self.crashes: list[dict[str, Any]] = []
        self.coverage_diagnostics: list[str] = []
        self.collector: CoverageCollector
        build: dict[str, Any] = {}
        if args.build_json and args.build_json.is_file():
            build = read_json(args.build_json)
        self.source = Path(build.get("source", ROOT / "harness" / "reference_tidekv.cpp"))
        notes = [Path(path) for path in build.get("reference_gcno_files", build.get("gcno_files", []))] if build else []
        self.collector = CoverageCollector(notes, self.source, args.gcov)
        self.coverage_enabled = bool(notes)
        self.environment = dict(os.environ)
        if os.name == "nt" and build.get("compiler"):
            runtime_dir = str(Path(build["compiler"]).parent)
            self.environment["PATH"] = runtime_dir + os.pathsep + self.environment.get("PATH", "")
        self.environment["ASAN_OPTIONS"] = "abort_on_error=1:detect_leaks=0:symbolize=1"
        self.environment["UBSAN_OPTIONS"] = "halt_on_error=1:print_stacktrace=1"

    def add_corpus(self, workload: dict[str, Any], run_dir: Path, digest: str,
                   parent: str | None, mutation_kind: str | None, coverage: CoverageResult) -> bool:
        new_edges = coverage.edges - self.seen_edges
        is_seed = parent is None
        if self.coverage_enabled:
            if not is_seed and not new_edges:
                return False
        else:
            # Execution-only fallback: keep a bounded deterministic sample, never call it coverage guidance.
            if not is_seed and len(self.corpus) >= self.args.corpus_limit and self.rng.random() < 0.75:
                return False
        directory = self.run_root / "qwen-new-corpus"
        path = directory / f"qwen-new-corpus-{len(self.corpus):05d}.json"
        path.parent.mkdir(parents=True, exist_ok=True)
        write_json(path, workload)
        self.corpus.append(CorpusEntry(workload, path, digest, parent, mutation_kind, len(new_edges)))
        if len(self.corpus) > self.args.corpus_limit:
            # Retain seeds and newest edge discoveries; remove the oldest non-seed entry.
            remove_index = next((i for i, item in enumerate(self.corpus) if item.parent is not None), 0)
            removed = self.corpus.pop(remove_index)
            try:
                removed.path.unlink()
            except OSError:
                pass
        return True

    def process_failure(self, result: ProcessResult, driver_result: dict[str, Any]) -> str | None:
        if result.timed_out:
            return "timeout"
        if result.returncode is None:
            return "nonzero_exit"
        if is_windows_exception(result.returncode) or result.returncode < 0:
            return "crash"
        if driver_result.get("status") == "oracle_mismatch":
            return "oracle_mismatch"
        if result.returncode != 0:
            return "nonzero_exit"
        if driver_result.get("status") != "ok":
            return "oracle_mismatch"
        return None

    def save_crash_input(self, iteration: int, input_path: Path, record: dict[str, Any]) -> None:
        directory = self.run_root / "qwen-new-crashes"
        directory.mkdir(parents=True, exist_ok=True)
        destination = directory / f"qwen-new-crash-{iteration:05d}.json"
        shutil.copy2(input_path, destination)
        item = {"iteration": iteration, "input": str(destination), "sha256": record["input_sha256"],
                "phase": record["crash_phase"], "returncode": record["writer_returncode"]}
        write_json(directory / f"qwen-new-crash-{iteration:05d}-metadata.json", item)
        self.crashes.append(item)

    def execute_one(self, iteration: int, workload: dict[str, Any], parent: str | None,
                    mutation_kind: str | None, controlled_crash: bool) -> dict[str, Any]:
        run_dir = self.run_root / "qwen-new-runs" / f"qwen-new-run-{iteration:05d}"
        db = run_dir / "qwen-new-db"
        coverage_dir = run_dir / "qwen-new-coverage"
        coverage_work = run_dir / "qwen-new-gcov-work"
        run_dir.mkdir(parents=True, exist_ok=True)
        db.mkdir(parents=True, exist_ok=True)
        input_path = run_dir / "qwen-new-input.json"
        expected_path = run_dir / "qwen-new-expected-state.json"
        writer_output = run_dir / "qwen-new-writer-result.json"
        recover_output = run_dir / "qwen-new-recovery-result.json"
        encoded = json.dumps(workload, separators=(",", ":"), sort_keys=True).encode("utf-8")
        input_path.write_bytes(encoded)
        digest = sha256_bytes(encoded)

        environment = dict(self.environment)
        # Isolate libgcov output even in execution-only mode; an instrumented
        # driver must never append counters to its build directory.
        coverage_dir.mkdir(parents=True, exist_ok=True)
        environment["GCOV_PREFIX"] = windows_short_path(coverage_dir)
        environment["GCOV_PREFIX_STRIP"] = "64"
        mode = "execute"
        crash_after = None
        if controlled_crash:
            candidate = crash_point(workload)
            if candidate:
                mode = "crash"
                crash_after = candidate
                workload = copy.deepcopy(workload)
                workload.pop("file_ops", None)
                encoded = json.dumps(workload, separators=(",", ":"), sort_keys=True).encode("utf-8")
                input_path.write_bytes(encoded)
                digest = sha256_bytes(encoded)
                mutation_kind = (mutation_kind or "") + "+controlled-abrupt-exit"

        command = [str(self.driver), "--lib", str(self.library), "--input", str(input_path),
                   "--db", str(db), "--output", str(writer_output), "--mode", mode,
                   "--expected", str(expected_path)]
        if crash_after is not None:
            command += ["--crash-after", str(crash_after)]
        writer = run_process(command, run_dir, self.args.timeout, run_dir / "qwen-new-writer.log",
                             environment, f"writer-{mode}")
        writer_result = load_driver_result(writer_output)
        failure = self.process_failure(writer, writer_result)
        intentional = mode == "crash" and writer.returncode == 86 and not writer.timed_out
        if intentional:
            failure = None
        elif mode == "crash" and failure == "nonzero_exit":
            failure = "crash" if writer.returncode not in (0, 71, 72, 86) else failure
        recovery = None
        recovery_result: dict[str, Any] = {}
        if failure is None and expected_path.is_file():
            recover_command = [str(self.driver), "--lib", str(self.library), "--input", str(input_path),
                               "--db", str(db), "--output", str(recover_output), "--mode", "recover",
                               "--expected", str(expected_path)]
            recovery = run_process(recover_command, run_dir, self.args.timeout,
                                   run_dir / "qwen-new-recovery.log", environment, "out-of-process-recovery")
            recovery_result = load_driver_result(recover_output)
            failure = self.process_failure(recovery, recovery_result)
        elif failure is None:
            failure = "nonzero_exit"

        coverage = CoverageResult("disabled", diagnostics=["coverage collection not enabled"])
        if self.coverage_enabled:
            coverage = self.collector.collect(coverage_dir, coverage_work)
            gcov_log = run_dir / "qwen-new-gcov.log"
            gcov_log.write_text(
                "STATUS: " + coverage.status + "\n" +
                "".join(f"COMMAND: {command}\n" for command in coverage.commands) +
                "DIAGNOSTICS:\n" + "\n".join(coverage.diagnostics) + "\n", encoding="utf-8")
        new_edges = coverage.edges - self.seen_edges
        self.add_corpus(workload, run_dir, digest, parent, mutation_kind, coverage)
        self.seen_edges.update(coverage.edges)
        for edge, count in coverage.counts.items():
            self.edge_counts[edge] = self.edge_counts.get(edge, 0) + count

        first_invariant = (writer_result.get("first_failure_invariant") or
                           recovery_result.get("first_failure_invariant"))
        if failure and not first_invariant:
            first_invariant = {"timeout": "PROCESS_TIMEOUT", "crash": "PROCESS_CRASH",
                               "nonzero_exit": "PROCESS_NONZERO_EXIT"}[failure]
        elapsed = writer.elapsed_seconds + (recovery.elapsed_seconds if recovery else 0.0)
        db_files = []
        for path in sorted(db.rglob("*")):
            if path.is_file():
                db_files.append({"path": str(path), "size": path.stat().st_size, "sha256": sha256_file(path)})
        record: dict[str, Any] = {
            "iteration": iteration,
            "input": str(input_path),
            "input_sha256": digest,
            "parent_corpus_sha256": parent,
            "mutation": mutation_kind or "seed",
            "classification": failure or "pass",
            "first_failure_invariant": first_invariant,
            "crash_phase": ("writer" if failure in {"crash", "timeout", "nonzero_exit"} and
                            (writer.timed_out or writer.returncode not in (0, 86)) else
                            ("recovery" if failure and recovery and
                             (recovery.timed_out or recovery.returncode != 0) else None)),
            "writer_mode": mode,
            "controlled_abrupt_exit": intentional,
            "crash_after_mutations": crash_after,
            "writer_returncode": writer.returncode,
            "writer_timed_out": writer.timed_out,
            "writer_elapsed_seconds": round(writer.elapsed_seconds, 9),
            "recovery_returncode": recovery.returncode if recovery else None,
            "recovery_timed_out": recovery.timed_out if recovery else None,
            "recovery_elapsed_seconds": round(recovery.elapsed_seconds, 9) if recovery else None,
            "elapsed_seconds": round(elapsed, 9),
            "driver_detail": writer_result.get("detail") or recovery_result.get("detail"),
            "writer_log": str(run_dir / "qwen-new-writer.log"),
            "recovery_log": str(run_dir / "qwen-new-recovery.log") if recovery else None,
            "db_files": db_files,
            "coverage": {
                "status": coverage.status,
                "edge_count": len(coverage.edges),
                "new_edge_count": len(new_edges),
                "new_edges": sorted(new_edges),
                "diagnostics": coverage.diagnostics,
                "log": str(run_dir / "qwen-new-gcov.log") if self.coverage_enabled else None,
            },
            "out_of_process_recovery": recovery is not None,
            "persistence_proof": False,
        }
        self.records.append(record)
        if failure == "crash":
            self.save_crash_input(iteration, input_path, record)
        return record

    def run(self) -> dict[str, Any]:
        started = utc_now()
        start_clock = time.perf_counter()
        self.run_root.mkdir(parents=True, exist_ok=True)
        if not self.driver.is_file():
            raise FileNotFoundError(f"driver not found: {self.driver}; run qwen-new-build-instrumented.py")
        if not self.library.is_file():
            raise FileNotFoundError(f"library not found: {self.library}")
        seeds = boundary_seeds()
        selected_seeds = seeds[:min(len(seeds), self.args.iterations)]
        for index, (name, workload) in enumerate(selected_seeds, 1):
            validate_workload(workload, self.args.max_input_bytes)
            self.execute_one(index, workload, None, name, False)
        for iteration in range(len(selected_seeds) + 1, self.args.iterations + 1):
            parent_entry = self.rng.choice(self.corpus) if self.corpus else None
            parent = parent_entry.workload if parent_entry else {"ops": []}
            parent_digest = parent_entry.digest if parent_entry else None
            if parent_entry:
                parent_entry.selections += 1
            workload, description = mutate_workload(parent, self.rng)
            if not workload["ops"]:
                workload["ops"] = [{"op": "flush"}]
            validate_workload(workload, self.args.max_input_bytes)
            controlled = self.args.crash_every > 0 and iteration % self.args.crash_every == 0 and crash_point(workload) is not None
            self.execute_one(iteration, workload, parent_digest, description, controlled)

        counts: dict[str, int] = {}
        invariants: dict[str, int] = {}
        for record in self.records:
            classification = record["classification"]
            counts[classification] = counts.get(classification, 0) + 1
            invariant = record["first_failure_invariant"]
            if invariant:
                invariants[invariant] = invariants.get(invariant, 0) + 1
        coverage_status = "disabled"
        if self.coverage_enabled:
            statuses = {record["coverage"]["status"] for record in self.records}
            coverage_status = "available" if statuses == {"available"} else ("partial" if "available" in statuses else "unavailable")
        if coverage_status != "available":
            guidance = "disabled: real reference edge feedback was not available for every iteration"
        else:
            guidance = "enabled: new real gcov block/function/branch edges were retained in a bounded corpus"
        finished = utc_now()
        report = {
            "schema": "qwen-new-fuzz-report/v1",
            "status": "completed",
            "started_at_utc": started,
            "finished_at_utc": finished,
            "elapsed_seconds": round(time.perf_counter() - start_clock, 9),
            "rng_seed": self.args.seed,
            "deterministic_mutations": True,
            "config": {
                "iterations": self.args.iterations,
                "timeout_seconds_per_execution": self.args.timeout,
                "max_input_bytes": self.args.max_input_bytes,
                "corpus_limit": self.args.corpus_limit,
                "crash_every": self.args.crash_every,
                "driver": str(self.driver),
                "driver_sha256": sha256_file(self.driver),
                "library": str(self.library),
                "library_sha256": sha256_file(self.library),
                "build_metadata": str(self.args.build_json.resolve()) if self.args.build_json and self.args.build_json.is_file() else None,
                "run_directory": str(self.run_root),
            },
            "environment": {
                "platform": platform.platform(),
                "python": sys.version,
                "gcov": self.collector.gcov,
                "gcov_version": subprocess.run([self.collector.gcov, "--version"], capture_output=True,
                                               text=True, timeout=15).stdout.splitlines()[0] if self.collector.gcov else None,
            },
            "summary": {
                "total": len(self.records),
                "classifications": counts,
                "first_failure_invariants": invariants,
                "corpus_size": len(self.corpus),
                "crashing_inputs": len(self.crashes),
                "controlled_abrupt_exit_recoveries": sum(1 for record in self.records if record["controlled_abrupt_exit"]),
                "out_of_process_recoveries": sum(1 for record in self.records if record["out_of_process_recovery"]),
            },
            "coverage": {
                "status": coverage_status,
                "instrumentation_requested": self.coverage_enabled,
                "guidance": guidance,
                "unique_edges": len(self.seen_edges),
                "edge_kinds": {
                    kind: sum(1 for edge in self.seen_edges if edge.startswith(kind + ":"))
                    for kind in ("function", "block", "branch")
                },
                "edge_file": str(self.run_root / "qwen-new-coverage-edges.json"),
                "diagnostics": sorted({item for record in self.records for item in record["coverage"]["diagnostics"]}),
            },
            "corpus": [{"path": str(entry.path), "sha256": entry.digest, "parent": entry.parent,
                        "mutation": entry.mutation, "new_edges_at_admission": entry.new_edges,
                        "selections": entry.selections} for entry in self.corpus],
            "crashes": self.crashes,
            "runs": self.records,
            "scope": {
                "abi_execution_and_oracle_fuzzer": True,
                "out_of_process_reopen": True,
                "in_process_iteration_is_crash_test": False,
                "controlled_abrupt_exit_method": "C++ std::_Exit(86) after sync=1 mutations; no C++ destructors; separate recovery process",
                "power_loss_simulation": False,
                "persistence_proof": False,
                "not_a_persistence_proof": True,
            },
            "limitations": [
                "This is not a proof of durability, crash consistency, or filesystem correctness.",
                "Controlled process exit is not device-cache loss or power loss and is never labeled as an in-process crash test.",
                "File-byte corruption uses safety or exact-reference oracles; it does not model every physically possible torn write.",
                "gcov coverage is source block/function/branch coverage, not syscall-boundary or hardware persistence coverage.",
                "A bounded deterministic run cannot establish absence of bugs.",
            ],
        }
        write_json(self.output, report)
        edge_document = {"schema": "qwen-new-coverage-edges/v1", "source_edges_are_real_gcov": coverage_status != "unavailable",
                         "unique_edges": len(self.seen_edges), "edges": [
                             {"id": edge, "kind": edge.split(":", 1)[0], "aggregate_count": self.edge_counts.get(edge, 0)}
                             for edge in sorted(self.seen_edges)]}
        write_json(self.run_root / "qwen-new-coverage-edges.json", edge_document)
        return report


def positive_int(value: str) -> int:
    number = int(value)
    if number <= 0:
        raise argparse.ArgumentTypeError("must be positive")
    return number


def positive_float(value: str) -> float:
    number = float(value)
    if number <= 0:
        raise argparse.ArgumentTypeError("must be positive")
    return number


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--driver", type=Path, default=DEFAULT_DRIVER)
    parser.add_argument("--lib", type=Path, default=DEFAULT_LIBRARY)
    parser.add_argument("--build-json", type=Path, default=None,
                        help="instrumented build metadata; required to enable real gcov feedback")
    parser.add_argument("--gcov", default=None)
    parser.add_argument("--output", type=Path, default=DEFAULT_OUTPUT)
    parser.add_argument("--run-dir", type=Path, default=DEFAULT_RUN_DIR)
    parser.add_argument("--iterations", type=positive_int, default=100)
    parser.add_argument("--timeout", type=positive_float, default=5.0)
    parser.add_argument("--max-input-bytes", type=positive_int, default=1024 * 1024)
    parser.add_argument("--corpus-limit", type=positive_int, default=128)
    parser.add_argument("--crash-every", type=int, default=5,
                        help="attempt a controlled synced abrupt exit every Nth iteration; 0 disables")
    parser.add_argument("--seed", type=int, default=20261128)
    parser.add_argument("--dry-run", action="store_true")
    args = parser.parse_args()
    if args.crash_every < 0:
        parser.error("--crash-every cannot be negative")
    if args.dry_run:
        seeds = boundary_seeds()
        for name, workload in seeds[:args.iterations]:
            validate_workload(workload, args.max_input_bytes)
        print(json.dumps({"status": "dry-run", "seed_workloads": len(seeds), "planned_iterations": args.iterations,
                          "rng_seed": args.seed, "driver": str(args.driver.resolve()),
                          "library": str(args.lib.resolve()), "coverage_metadata": str(args.build_json) if args.build_json else None,
                          "timeout_seconds": args.timeout, "corpus_limit": args.corpus_limit}, indent=2))
        return 0
    if args.build_json is None and DEFAULT_BUILD.is_file() and args.lib.resolve() == (DEFAULT_BUILD.parent / (
            "qwen-new-libtidekv-cov.dll" if os.name == "nt" else "qwen-new-libtidekv-cov.so")).resolve():
        args.build_json = DEFAULT_BUILD
    supervisor = Supervisor(args)
    report = supervisor.run()
    print(json.dumps({"status": report["status"], "output": str(args.output.resolve()),
                      "summary": report["summary"], "coverage": report["coverage"]["status"],
                      "unique_edges": report["coverage"]["unique_edges"]}, indent=2))
    return 0 if report["summary"]["classifications"].get("pass", 0) == report["summary"]["total"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
