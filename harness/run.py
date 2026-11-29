#!/usr/bin/env python3
import argparse
import base64
import binascii
import hashlib
import json
import os
import platform
import shutil
import subprocess
import sys
import tempfile
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
WORKER = Path(__file__).with_name("worker.py")


def sha256(path):
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1024 * 1024), b""):
            h.update(chunk)
    return h.hexdigest()


def tree_manifest(root):
    root = Path(root)
    entries = []
    for path in sorted(item for item in root.rglob("*") if item.is_file()):
        entries.append({"path": path.relative_to(root).as_posix(),
                        "size": path.stat().st_size, "sha256": sha256(path)})
    payload = json.dumps(entries, sort_keys=True, separators=(",", ":")).encode()
    return {"files": entries, "sha256": hashlib.sha256(payload).hexdigest()}


def freeze_crash_image(source, destination):
    source, destination = Path(source), Path(destination)
    if destination.exists():
        shutil.rmtree(destination)
    shutil.copytree(source, destination, copy_function=shutil.copy2)
    before = tree_manifest(source)
    after = tree_manifest(destination)
    if before != after:
        raise RuntimeError("crash image copy does not match the mutated database")
    manifest = destination.parent / "crash-image-manifest.json"
    manifest.write_text(json.dumps(after, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    return {"directory": destination.name, "manifest": manifest.name,
            "sha256": after["sha256"], "file_count": len(after["files"])}


def run_worker(lib, db, mode, workload, output, crash_after=None, log=None, env=None,
               timeout=60):
    cmd = [sys.executable, str(WORKER), "--lib", str(lib), "--db", str(db),
           "--mode", mode, "--workload", str(workload), "--output", str(output)]
    if crash_after is not None:
        cmd += ["--crash-after", str(crash_after)]
    child_env = os.environ.copy()
    if env:
        child_env.update(env)
    started = time.perf_counter()
    with open(log, "wb") as lf:
        start = {"event": "worker_start", "unix_time": time.time(),
                 "mode": mode, "command": cmd, "environment_overrides": sorted(env or {})}
        lf.write((json.dumps(start, sort_keys=True) + "\n").encode())
        lf.flush()
        try:
            completed = subprocess.run(cmd, stdout=lf, stderr=subprocess.STDOUT, timeout=timeout,
                                       env=child_env)
        except subprocess.TimeoutExpired as exc:
            if exc.output:
                lf.write(exc.output)
            lf.write((json.dumps({"event": "worker_timeout", "timeout_seconds": timeout}) + "\n").encode())
            raise
        finish = {"event": "worker_exit", "returncode": completed.returncode,
                  "elapsed_seconds": time.perf_counter() - started}
        lf.write((json.dumps(finish, sort_keys=True) + "\n").encode())
        return completed.returncode


def truncate_file(path, keep_bytes):
    data = path.read_bytes()
    path.write_bytes(data[:keep_bytes])


def trace_events(path):
    if not Path(path).is_file():
        return []
    events = []
    for index, line in enumerate(Path(path).read_text(encoding="utf-8").splitlines()):
        if not line:
            continue
        fields = line.split("\t")
        events.append({"index": index, "kind": fields[0],
                       "a": fields[1] if len(fields) > 1 else "",
                       "b": fields[2] if len(fields) > 2 else ""})
    return events


def _normal_trace_path(value, db):
    path = Path(value)
    if not path.is_absolute():
        path = db / path
    return path.resolve()


def _relative_file(path, db):
    path = Path(path).resolve()
    try:
        return path.relative_to(db).as_posix()
    except ValueError:
        return None


def _role_patterns(db, value):
    values = [value] if isinstance(value, str) else value
    if not isinstance(values, list) or not all(isinstance(item, str) and item for item in values):
        raise RuntimeError("role map entries must be path strings or lists of path strings")
    matched = []
    for pattern in values:
        candidate = Path(pattern)
        paths = list(db.glob(pattern)) if any(ch in pattern for ch in "*?[") else [db / candidate]
        for path in paths:
            if path.is_file():
                resolved = path.resolve()
                if resolved not in matched:
                    matched.append(resolved)
    return matched


def bind_file_roles(db, trace_path=None, role_map=None):
    db = Path(db).resolve()
    if role_map is not None:
        if not isinstance(role_map, dict):
            raise RuntimeError("role map must be a JSON object")
        roles = {name: [_relative_file(path, db) for path in _role_patterns(db, role_map.get(name, []))]
                 for name in ("wal", "manifest", "sst")}
        if any(path is None for paths in roles.values() for path in paths):
            raise RuntimeError("role map resolves outside the database directory")
        if not roles["wal"]:
            raise RuntimeError("role map must resolve at least one WAL file")
        audit = {"method": "explicit_role_map", "audited": True, "roles": roles,
                 "evidence": "user-supplied per-implementation layout audit"}
        if isinstance(role_map.get("audit"), dict):
            audit.update(role_map["audit"])
            audit["roles"] = roles
        return roles, audit

    events = trace_events(trace_path) if trace_path else []
    if not events:
        files = [path for path in sorted(db.rglob("*")) if path.is_file()]
        wal = [path for path in files if "wal" in path.name.lower() or path.suffix in (".log", ".wal")]
        manifests = [path for path in files if "manifest" in path.name.lower()]
        sst = [path for path in files if path.suffix == ".sst"]
        roles = {"wal": [_relative_file(path, db) for path in wal],
                 "manifest": [_relative_file(path, db) for path in manifests],
                 "sst": [_relative_file(path, db) for path in sst]}
        return roles, {"method": "filename_heuristic", "audited": False, "roles": roles,
                       "evidence": "no syscall trace or explicit role map; not valid for generated-implementation claims"}

    stats = {}
    renames = []
    for event in events:
        kind = event["kind"]
        if kind == "open":
            path = _normal_trace_path(event["a"], db)
            item = stats.setdefault(path, {"open_flags": [], "writes": [], "syncs": [],
                                           "last_event": event["index"]})
            try:
                item["open_flags"].append(int(event["b"].split(":", 1)[1], 16))
            except (IndexError, ValueError):
                item["open_flags"].append(0)
            item["last_event"] = event["index"]
        elif kind == "write":
            path = _normal_trace_path(event["b"], db)
            item = stats.setdefault(path, {"open_flags": [], "writes": [], "syncs": [],
                                           "last_event": event["index"]})
            detail = dict(part.split(":", 1) for part in event["a"].split(",") if ":" in part)
            item["writes"].append({"bytes": int(detail.get("bytes", 0)),
                                   "offset": int(detail.get("offset", 0)),
                                   "index": event["index"]})
            item["last_event"] = event["index"]
        elif kind in ("fsync-file", "fdatasync-file"):
            path = _normal_trace_path(event["a"], db)
            item = stats.setdefault(path, {"open_flags": [], "writes": [], "syncs": [],
                                           "last_event": event["index"]})
            size = int(event["b"].split(":", 1)[1]) if event["b"].startswith("size:") else None
            item["syncs"].append({"size": size, "kind": kind, "index": event["index"]})
            item["last_event"] = event["index"]
        elif kind == "rename":
            old = _normal_trace_path(event["a"], db)
            new = _normal_trace_path(event["b"], db)
            renames.append({"old": old, "new": new, "index": event["index"]})
            for path in (old, new):
                item = stats.setdefault(path, {"open_flags": [], "writes": [], "syncs": [],
                                               "last_event": event["index"]})
                item["last_event"] = event["index"]

    existing = [path for path in sorted(db.rglob("*")) if path.is_file()]
    sst_paths = []
    sst_sources = set()
    for rename in renames:
        source = stats.get(rename["old"], {})
        if source.get("writes") and source.get("syncs") and rename["new"].exists():
            sst_paths.append(rename["new"])
            sst_sources.add(rename["old"])
    non_sst = [path for path in existing if path not in sst_paths and path not in sst_sources]

    written_non_sst = [path for path in non_sst if stats.get(path, {}).get("writes")]

    def append_like(path):
        writes = sorted(stats.get(path, {}).get("writes", []), key=lambda item: item["index"])
        if not writes:
            return False
        if len(written_non_sst) == 1:
            return True
        if len(writes) < 2:
            return False
        return all(writes[index]["offset"] >= writes[index - 1]["offset"] + writes[index - 1]["bytes"]
                   for index in range(1, len(writes)))

    wal_candidates = [path for path in non_sst if append_like(path)]
    if len(wal_candidates) != 1:
        raise RuntimeError(f"syscall trace does not identify one WAL file; candidates={len(wal_candidates)}; "
                           "supply --role-map after auditing the implementation layout")
    wal = wal_candidates[0]
    manifest_candidates = [path for path in non_sst if path != wal and
                           stats.get(path, {}).get("writes") and stats.get(path, {}).get("syncs")]
    if len(manifest_candidates) > 2:
        raise RuntimeError(f"syscall trace identifies {len(manifest_candidates)} metadata files; "
                           "supply --role-map after auditing the implementation layout")
    manifest_candidates.sort(key=lambda path: stats[path]["last_event"], reverse=True)
    sst_paths = sorted(set(sst_paths), key=lambda path: stats[path]["last_event"], reverse=True)
    roles = {"wal": [_relative_file(wal, db)],
             "manifest": [_relative_file(path, db) for path in manifest_candidates],
             "sst": [_relative_file(path, db) for path in sst_paths]}
    evidence = {}
    for path in existing:
        item = stats.get(path, {"open_flags": [], "writes": [], "syncs": [], "last_event": -1})
        evidence[_relative_file(path, db)] = {
            "open_count": len(item["open_flags"]),
            "write_bytes": sum(write["bytes"] for write in item["writes"]),
            "write_offsets": [write["offset"] for write in item["writes"]],
            "sync_count": len(item["syncs"]),
            "last_event_index": item["last_event"],
        }
    audit = {"method": "syscall_trace", "audited": True, "roles": roles,
             "trace_sha256": sha256(trace_path), "evidence": evidence,
             "rule": "SSTs are synced rename destinations; WAL is the sole append-like non-SST file; "
                     "MANIFEST candidates are the remaining written-and-synced metadata files"}
    return roles, audit


def _role_target(db, roles, role, fallback):
    candidates = [Path(db) / value for value in roles.get(role, [])]
    if not candidates:
        return fallback()
    return candidates[0]


def durable_wal_size(trace_path, wal_path, db):
    wal_path = Path(wal_path).resolve()
    db = Path(db).resolve()
    durable = 0
    syncs = []
    for event in trace_events(trace_path):
        if event["kind"] not in ("fsync-file", "fdatasync-file"):
            continue
        if _normal_trace_path(event["a"], db) != wal_path:
            continue
        if not event["b"].startswith("size:"):
            raise RuntimeError("file-sync trace lacks durable size; rebuild the Linux shim")
        size = int(event["b"].split(":", 1)[1])
        durable = size
        syncs.append({"kind": event["kind"], "size": size, "index": event["index"]})
    return durable, syncs


def fault_components(kind):
    return [] if kind == "FUNCTIONAL" else kind.split("+")


def fault_classes(components):
    classes = []
    for component in components:
        fault_class = ("data" if component == "F1" else
                       "ordering" if component in ("F2", "F5", "F7") else "metadata")
        if fault_class not in classes:
            classes.append(fault_class)
    return classes


def apply_fault(db, fault, roles=None, role_audit=None, trace_path=None):
    kind = fault["id"]
    components = fault_components(kind)
    if len(components) > 1:
        return {"id": kind, "details": {"components": [
            apply_fault(db, {"id": component,
                             "drop_bytes": fault.get("drop_bytes", 7),
                             "rename_index": fault.get("rename_index", 1),
                             "skip_dir_fsync": fault.get("skip_dir_fsync", False),
                             "sst_rename_source": fault.get("sst_rename_source"),
                             "sst_rename_destination": fault.get("sst_rename_destination")},
                        roles=roles, role_audit=role_audit, trace_path=trace_path)
            for component in components]}}
    mutation = {"id": kind, "details": {}}
    files = sorted(Path(db).glob("**/*"))
    if kind == "FUNCTIONAL":
        return mutation
    if kind == "F1":
        def fallback():
            wal = [p for p in files if p.is_file() and ("wal" in p.name.lower() or p.suffix in (".log", ".wal"))]
            if not wal:
                raise RuntimeError("F1 requires at least one WAL file")
            return max(wal, key=lambda p: (p.stat().st_mtime_ns, p.stat().st_size))
        target = _role_target(db, roles or {}, "wal", fallback)
        size = target.stat().st_size
        keep = max(0, size - int(fault.get("drop_bytes", 7)))
        truncate_file(target, keep)
        mutation["details"] = {"file": str(target), "old_size": size, "new_size": keep,
                               "role_binding": role_audit}
        return mutation
    if kind == "F2":
        if not roles or len(roles.get("wal", [])) != 1 or not trace_path:
            raise RuntimeError("F2 requires one audited WAL role and a Linux syscall trace")
        target = Path(db) / roles["wal"][0]
        durable, syncs = durable_wal_size(trace_path, target, Path(db))
        old_size = target.stat().st_size
        truncate_file(target, durable)
        mutation["details"] = {
            "file": str(target), "old_size": old_size, "durable_size": durable,
            "new_size": target.stat().st_size, "discarded_bytes": old_size - durable,
            "model": "append_only_wal_volatile_dirty_page_loss",
            "semantics": "discard bytes after the last successful fsync/fdatasync; not block-level power-loss emulation",
            "sync_events": syncs, "role_binding": role_audit,
        }
        return mutation
    if kind == "F3":
        tmp = Path(db) / "orphan.sst.tmp"
        tmp.write_bytes(b"partial-sst")
        mutation["details"] = {"file": str(tmp), "bytes": len(b"partial-sst")}
        return mutation
    if kind == "F4":
        def fallback():
            sst = [p for p in files if p.is_file() and p.suffix == ".sst"]
            if not sst:
                raise RuntimeError("F4 requires at least one SST file")
            return max(sst, key=lambda p: (p.stat().st_mtime_ns, p.stat().st_size))
        target = _role_target(db, roles or {}, "sst", fallback)
        data = bytearray(target.read_bytes())
        offset = len(data) // 2
        old_byte = data[offset] if data else None
        if data:
            data[offset] ^= 0xFF
        target.write_bytes(data)
        mutation["details"] = {"file": str(target), "size": len(data),
                               "byte_offset": offset, "old_byte": old_byte,
                               "new_byte": data[offset] if data else None,
                               "role_binding": role_audit}
        return mutation
    if kind == "F6":
        def fallback():
            manifests = [p for p in files if p.is_file() and "manifest" in p.name.lower()]
            if len(manifests) < 2:
                raise RuntimeError("F6 requires two MANIFEST files")
            return max(manifests, key=lambda p: p.stat().st_mtime_ns)
        if roles and len(roles.get("manifest", [])) < 2:
            raise RuntimeError("F6 requires two audited MANIFEST roles")
        target = _role_target(db, roles or {}, "manifest", fallback)
        data = bytearray(target.read_bytes())
        offset = max(0, len(data) - 1)
        old_byte = data[offset] if data else None
        if data:
            data[offset] ^= 0xFF
        target.write_bytes(data)
        mutation["details"] = {"file": str(target), "size": len(data),
                               "byte_offset": offset, "old_byte": old_byte,
                               "new_byte": data[offset] if data else None,
                               "role_binding": role_audit}
        return mutation
    if kind == "F5":
        mutation["details"] = {"boundary": "after_sst_rename",
                               "rename_index": fault.get("rename_index", 1),
                               "rename_patterns": {"source": fault.get("sst_rename_source"),
                                                   "destination": fault.get("sst_rename_destination")}}
        return mutation
    if kind == "F7":
        mutation["details"] = {"boundary": "rename_to_manifest_sync",
                               "directory_fsync_suppressed": bool(fault.get("skip_dir_fsync"))}
        return mutation
    raise RuntimeError(f"fault {kind} is not implemented by the minimal file-level harness")


def expected_observations(workload, crash=False):
    ops = json.loads(Path(workload).read_text(encoding="utf-8"))["ops"]
    state = {}
    acknowledged = []
    acknowledged_state = {}
    queries = []
    next_seqno = 1
    for op in ops:
        kind = op["op"]
        if kind in ("put", "delete"):
            state[op["key"]] = op.get("value") if kind == "put" else None
            seqno = next_seqno
            next_seqno += 1
            if op.get("sync", 1):
                acknowledged_state = dict(state)
                acknowledged.append({"seqno": seqno, "key": op["key"],
                                     "value": op.get("value") if kind == "put" else None})
        elif kind in ("get", "scan"):
            queries.append(op)
    if not crash:
        return {k: v for k, v in state.items() if v is not None}, acknowledged, queries

    candidates = [acknowledged_state]
    unacknowledged_suffix = []
    for op in reversed(ops):
        if op["op"] not in ("put", "delete"):
            continue
        if op.get("sync", 1):
            break
        unacknowledged_suffix.append(op)
    for op in reversed(unacknowledged_suffix):
        updated = dict(candidates[-1])
        updated[op["key"]] = op.get("value") if op["op"] == "put" else None
        candidates.append(updated)
    allowed = []
    for candidate in candidates:
        allowed_map = {k: v for k, v in candidate.items() if v is not None}
        allowed_queries = {}
        for op in queries:
            if op["op"] == "get":
                allowed_queries["get:" + op["key"]] = allowed_map.get(op["key"])
                continue
            lower = base64.b64decode(op.get("lower", ""))
            upper = base64.b64decode(op.get("upper", ""))
            name = "scan:" + base64.b64encode(lower).decode() + ":" + base64.b64encode(upper).decode()
            allowed_queries[name] = [[k.hex(), base64.b64encode(v).decode()]
                                     for k, v in sorted((base64.b64decode(k), base64.b64decode(v))
                                                        for k, v in allowed_map.items()
                                                        if (not lower or base64.b64decode(k) >= lower)
                                                        and (not upper or base64.b64decode(k) < upper))]
        allowed.append((allowed_map, allowed_queries))
    return allowed, acknowledged, queries


def queries_for_state(queries, state):
    result = {}
    for op in queries:
        if op["op"] == "get":
            result["get:" + op["key"]] = state.get(op["key"])
            continue
        lower = base64.b64decode(op.get("lower", ""))
        upper = base64.b64decode(op.get("upper", ""))
        name = "scan:" + base64.b64encode(lower).decode() + ":" + base64.b64encode(upper).decode()
        result[name] = [[k.hex(), base64.b64encode(v).decode()]
                        for k, v in sorted((base64.b64decode(k), base64.b64decode(v))
                                           for k, v in state.items() if v is not None
                                           and (not lower or base64.b64decode(k) >= lower)
                                           and (not upper or base64.b64decode(k) < upper))]
    return result


def syscall_ordering(trace_path, roles, db):
    if not trace_path.is_file():
        return {"evaluated": False, "pass": False, "publications": 0, "violations": []}
    db = Path(db).resolve()
    sst_paths = {_normal_trace_path(Path(db) / value, db) for value in roles.get("sst", [])}
    manifest_paths = {_normal_trace_path(Path(db) / value, db) for value in roles.get("manifest", [])}
    events = [line.split("\t") for line in trace_path.read_text(encoding="utf-8").splitlines() if line]
    violations = []
    publications = 0
    for index, event in enumerate(events):
        if (event[0] != "rename" or len(event) < 3 or
                _normal_trace_path(event[2], db) not in sst_paths):
            continue
        publications += 1
        parent = _normal_trace_path(event[2], db).parent
        manifest_sync = next((i for i in range(index + 1, len(events))
                              if events[i][0] in ("fsync-file", "fdatasync-file") and
                              _normal_trace_path(events[i][1], db) in manifest_paths), None)
        directory_sync = next((i for i in range(index + 1, len(events))
                               if events[i][0] == "fsync-dir" and
                               _normal_trace_path(events[i][1], db) == parent), None)
        if manifest_sync is None or directory_sync is None or directory_sync > manifest_sync:
            violations.append({"rename": event[2], "parent": str(parent),
                               "manifest_sync_index": manifest_sync,
                               "directory_sync_index": directory_sync})
    return {"evaluated": publications > 0, "pass": publications > 0 and not violations,
            "publications": publications, "violations": violations,
            "role_binding": "trace-bound SST destinations and synchronized MANIFEST files"}


def valid_base64(value):
    try:
        base64.b64decode(value, validate=True)
        return True
    except (ValueError, binascii.Error):
        return False


def oracle(observed, diagnostics, expected_maps, acknowledged, queries, ordering=None):
    if isinstance(expected_maps, dict):
        maps = [expected_maps]
        expected_queries = [queries_for_state(queries, expected_maps)]
    else:
        maps = [item[0] for item in expected_maps]
        expected_queries = [item[1] for item in expected_maps]
    point_map = {key: value for key, value in observed.items()
                 if value is not None and not key.startswith(("scan:", "get:"))}
    for name, records in observed.items():
        if not name.startswith("scan:"):
            continue
        for key_hex, value in records:
            point_map[base64.b64encode(bytes.fromhex(key_hex)).decode()] = value
    valid_maps = [candidate for candidate in maps if candidate == point_map]
    l1 = bool(valid_maps)
    query_failures = []
    if l1:
        for candidate_map, candidate_queries in zip(maps, expected_queries):
            if candidate_map != point_map:
                continue
            for name, expected_value in candidate_queries.items():
                if observed.get(name) != expected_value:
                    query_failures.append(name)
        if query_failures:
            l1 = False
    ghosts = [key for key, value in point_map.items() if value is not None
              and not any(key in candidate for candidate in maps)]
    if diagnostics.get("available") is not True:
        return l1, False, False, "diagnostics_unavailable", {
            "l2_evaluated": False, "l3_evaluated": False, "ghosts": ghosts,
            "lost": [], "resurrected": [], "query_mismatches": query_failures}

    records = diagnostics.get("records")
    entries = diagnostics.get("entries")
    counters = diagnostics.get("counters")
    required_counters = {"wal_bytes", "flush_count", "manifest_version",
                         "recovered_records", "truncated_bytes",
                         "bloom_filter_false_positives"}
    malformed = (
        not isinstance(records, list) or not isinstance(entries, list) or
        not isinstance(counters, dict) or not required_counters.issubset(counters) or
        any(type(counters[name]) is not int or counters[name] < 0
            for name in required_counters) or
        any(type(diagnostics.get(name)) is not int for name in
            ("last_seqno", "next_seqno", "flush_watermark")) or
        diagnostics["flush_watermark"] < 0 or
        any(not isinstance(record, dict) or type(record.get("seqno")) is not int or
            not isinstance(record.get("key"), str) or not valid_base64(record["key"]) or
            "value" not in record or
            (record["value"] is not None and
             (not isinstance(record["value"], str) or not valid_base64(record["value"])))
            for record in records) or
        any(not isinstance(entry, dict) or type(entry.get("seqno")) is not int or
            not isinstance(entry.get("key"), str) or not valid_base64(entry["key"])
            for entry in entries))
    if malformed:
        return l1, False, False, "diagnostics_malformed", {
            "l2_evaluated": False, "l3_evaluated": False, "ghosts": ghosts,
            "query_mismatches": query_failures}
    seqnos = [record["seqno"] for record in records]
    entry_seqnos = [entry["seqno"] for entry in entries]
    all_seqnos = seqnos + entry_seqnos
    last_seqno = diagnostics["last_seqno"]
    next_seqno = diagnostics["next_seqno"]
    watermark = diagnostics["flush_watermark"]
    duplicates = sorted({seqno for seqno in seqnos if seqnos.count(seqno) > 1} |
                        {seqno for seqno in entry_seqnos if entry_seqnos.count(seqno) > 1})
    invalid_seqnos = any(type(seqno) is not int or seqno < 1 for seqno in all_seqnos)
    max_seqno = max(all_seqnos, default=0)
    invalid_watermark = watermark > max_seqno
    invalid_last = type(last_seqno) is not int or last_seqno != max_seqno
    invalid_next = type(next_seqno) is not int or next_seqno != max_seqno + 1
    record_by_seqno = {record["seqno"]: record for record in records}
    latest_by_key = {}
    for record in records:
        latest_by_key[record["key"]] = max(latest_by_key.get(record["key"], 0), record["seqno"])
    entry_mismatches = []
    if {entry["key"] for entry in entries} != set(point_map):
        entry_mismatches.append("visible_key_set")
    for entry in entries:
        record = record_by_seqno.get(entry["seqno"])
        if (record is None or record["key"] != entry["key"] or record["value"] is None or
                latest_by_key.get(entry["key"]) != entry["seqno"]):
            entry_mismatches.append("entry_record:" + entry["key"])
        elif (entry["key"] in point_map and
              base64.b64decode(record["value"]) != base64.b64decode(point_map[entry["key"]])):
            entry_mismatches.append("entry_value:" + entry["key"])
    l2 = (l1 and not duplicates and not invalid_seqnos and not invalid_watermark and
          not invalid_last and not invalid_next and not entry_mismatches)
    recovered_seqnos = {record["seqno"] for record in records}
    lost = [write["seqno"] for write in acknowledged if write["seqno"] not in recovered_seqnos]
    content_mismatches = []
    for write in acknowledged:
        record = record_by_seqno.get(write["seqno"])
        if record and (record.get("key") != write["key"] or record.get("value") != write["value"]):
            content_mismatches.append(write["seqno"])
    resurrected = []
    for key, value in point_map.items():
        latest = next((write for write in reversed(acknowledged) if write["key"] == key), None)
        if latest and latest["value"] is None:
            resurrected.append(key)
    ordering_failure = bool(ordering and ordering.get("evaluated") and not ordering.get("pass"))
    l3 = (l2 and not ghosts and not lost and not resurrected and not query_failures and
          not content_mismatches and not ordering_failure)
    first = None
    if not l1:
        if lost or content_mismatches:
            first = "lost_acknowledged_write"
        else:
            first = "terminal_state" if not valid_maps else "query_result"
    elif ordering_failure:
        first = "directory_sync_ordering"
    elif duplicates or invalid_seqnos or invalid_watermark or invalid_last or invalid_next:
        first = "sequence_number_invariant"
    elif entry_mismatches:
        first = "diagnostics_entry_mismatch"
    elif ghosts or resurrected:
        first = "ghost_or_resurrected_key"
    elif lost or content_mismatches:
        first = "lost_acknowledged_write"
    return l1, l2, l3, first, {
        "l2_evaluated": True, "l3_evaluated": True, "duplicate_seqnos": duplicates,
        "invalid_seqnos": invalid_seqnos, "invalid_last_seqno": invalid_last,
        "invalid_next_seqno": invalid_next, "invalid_flush_watermark": invalid_watermark,
        "entry_mismatches": entry_mismatches,
        "last_seqno": last_seqno, "next_seqno": next_seqno,
        "flush_watermark": watermark, "ghosts": ghosts, "lost_seqnos": lost,
        "acknowledged_content_mismatch_seqnos": content_mismatches,
        "resurrected": resurrected, "query_mismatches": query_failures,
        "ordering": ordering,
        "recovered_record_digest": hashlib.sha256(json.dumps(records, sort_keys=True).encode()).hexdigest()}


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--lib", required=True)
    ap.add_argument("--workload", required=True)
    ap.add_argument("--fault", default="FUNCTIONAL")
    ap.add_argument("--spec", default=str(ROOT / "spec" / "B-complete.md"))
    ap.add_argument("--out", required=True)
    ap.add_argument("--drop-bytes", type=int, default=7)
    ap.add_argument("--model", default="pending")
    ap.add_argument("--model-version", default="pending")
    ap.add_argument("--prompt-sha", default="pending")
    ap.add_argument("--seed", type=int)
    ap.add_argument("--temperature", type=float)
    ap.add_argument("--filesystem", default="pending")
    ap.add_argument("--mount-options", default="pending")
    ap.add_argument("--compiler", default="pending")
    ap.add_argument("--optimization", default="pending")
    ap.add_argument("--preload")
    ap.add_argument("--role-map")
    ap.add_argument("--rename-index", type=int, default=1)
    ap.add_argument("--skip-dir-fsync", action="store_true")
    ap.add_argument("--sst-rename-source")
    ap.add_argument("--sst-rename-destination")
    ap.add_argument("--worker-timeout", type=float, default=60)
    args = ap.parse_args()
    if args.worker_timeout <= 0:
        ap.error("--worker-timeout must be positive")
    faults = fault_components(args.fault)
    classes = fault_classes(faults)
    if "F2" in faults and (os.name != "posix" or not args.preload):
        raise RuntimeError("F2 requires Linux --preload syscall tracing for durable-size reconstruction")
    role_faults = {"F1", "F2", "F4", "F6"}.intersection(faults)
    if role_faults and os.name == "posix" and not args.preload and not args.role_map:
        raise RuntimeError(f"{','.join(sorted(role_faults))} requires --preload tracing or an explicit --role-map on Linux")
    if "F5" in faults and len(faults) > 1:
        raise RuntimeError("F5 currently supports only a single-fault run")
    if "F5" in faults or "F7" in faults:
        if os.name != "posix" or not args.preload:
            raise RuntimeError(f"{args.fault} requires Linux and --preload fault_shim.so")
    if "F5" in faults and not (args.sst_rename_source and args.sst_rename_destination):
        raise RuntimeError("F5 requires explicit --sst-rename-source and --sst-rename-destination patterns")
    if "F5" in faults:
        seen_flush = False
        for op in json.loads(Path(args.workload).read_text(encoding="utf-8"))["ops"]:
            if op["op"] == "flush":
                seen_flush = True
            elif seen_flush and op["op"] in ("put", "delete"):
                raise RuntimeError("F5 workload must place every mutation before the first flush")

    out = Path(args.out)
    out.mkdir(parents=True, exist_ok=True)
    db = out / "db"
    if db.exists():
        shutil.rmtree(db)
    write_log = out / "write.log"
    verify_log = out / "verify.log"
    write_output = out / "write.json"
    verify_output = out / "verify.json"
    trace_log = out / "syscall-trace.log"
    if trace_log.exists():
        trace_log.unlink()
    role_map = json.loads(Path(args.role_map).read_text(encoding="utf-8")) if args.role_map else None
    shim_env = {}
    if args.preload:
        shim_env["LD_PRELOAD"] = args.preload
        shim_env["CCB_TRACE"] = str(trace_log.resolve())
    if "F5" in faults:
        shim_env["CCB_FAULT"] = "F5"
        shim_env["CCB_RENAME_INDEX"] = str(args.rename_index)
        shim_env["CCB_SST_RENAME_SOURCE"] = args.sst_rename_source
        shim_env["CCB_SST_RENAME_DESTINATION"] = args.sst_rename_destination
    if args.skip_dir_fsync:
        shim_env["CCB_SKIP_DIR_FSYNC"] = "1"

    crash_after = None
    if "F1" in faults:
        ops = json.loads(Path(args.workload).read_text(encoding="utf-8"))["ops"]
        crash_after = sum(1 for op in ops if op["op"] in ("put", "delete"))
    rc = run_worker(args.lib, db, "write", args.workload, write_output, crash_after,
                    write_log, env=shim_env, timeout=args.worker_timeout)
    if "F5" in faults:
        if rc != 86:
            raise RuntimeError(f"F5 expected shim exit 86 after SST rename, got {rc}")
        if not trace_log.exists() or "crash\tafter-sst-rename\t" not in trace_log.read_text(encoding="utf-8"):
            raise RuntimeError("F5 shim did not record the requested crash boundary")
    elif "F1" in faults and rc not in ((-9, 137) if os.name == "posix" else (79,)):
        raise RuntimeError(f"expected abrupt worker exit, got return code {rc}")
    elif "F1" not in faults and rc != 0:
        raise RuntimeError(f"write worker failed with {rc}")

    roles, role_audit = ({}, {"method": "not_required", "audited": True, "roles": {}})
    if "F5" in faults:
        role_audit = {"method": "explicit_rename_patterns", "audited": True,
                      "source": args.sst_rename_source, "destination": args.sst_rename_destination,
                      "evidence": "per-implementation SST publication target audit"}
    elif role_faults or "F7" in faults:
        roles, role_audit = bind_file_roles(db, trace_log, role_map)
        if os.name == "posix" and not role_audit["audited"]:
            raise RuntimeError("Linux file-role binding is unaudited; supply --preload or --role-map")
    mutation = apply_fault(db, {"id": args.fault, "drop_bytes": args.drop_bytes,
                                "rename_index": args.rename_index,
                                "skip_dir_fsync": args.skip_dir_fsync,
                                "sst_rename_source": args.sst_rename_source,
                                "sst_rename_destination": args.sst_rename_destination},
                           roles=roles, role_audit=role_audit, trace_path=trace_log)
    crash_image = freeze_crash_image(db, out / "crash-image")
    recovery_db = out / "recovery-db"
    if recovery_db.exists():
        shutil.rmtree(recovery_db)
    shutil.copytree(out / "crash-image", recovery_db, copy_function=shutil.copy2)
    if tree_manifest(recovery_db)["sha256"] != crash_image["sha256"]:
        raise RuntimeError("recovery copy does not match the frozen crash image")
    verify_env = dict(shim_env)
    verify_env.pop("CCB_FAULT", None)
    verify_env.pop("CCB_RENAME_INDEX", None)
    verify_env.pop("CCB_TRACE", None)
    rc = run_worker(args.lib, recovery_db, "verify", args.workload, verify_output, None,
                    verify_log, env=verify_env, timeout=args.worker_timeout)
    observed = {}
    diagnostics = {"available": False}
    if rc != 0:
        record_note = "Verification worker failed; observed state is incomplete."
    else:
        verification = json.loads(verify_output.read_text(encoding="utf-8"))
        observed = verification["observed"]
        diagnostics = verification["diagnostics"]
        record_note = None
    expected_maps, acknowledged, observations = expected_observations(
        args.workload, crash=bool(faults))
    ordering = syscall_ordering(trace_log, roles, db) if "F7" in faults else None
    if ordering is not None and not ordering["evaluated"]:
        raise RuntimeError("F7 requires at least one observed SST publication")
    l1, l2, l3, first, oracle_details = oracle(
        observed, diagnostics, expected_maps, acknowledged, observations, ordering=ordering)
    if rc != 0:
        l1 = l2 = l3 = False
        first = "verification_worker_failed"
        oracle_details["l2_evaluated"] = False
        oracle_details["l3_evaluated"] = False
        oracle_details["verification_worker_failed"] = True
    if "F7" in faults and Path(args.spec).name == "A-baseline.md":
        record_note = "F7 ordering observed under Baseline A; excluded from structural-blindness claims."
    if args.filesystem == "tmpfs":
        tmpfs_note = "tmpfs negative control; no durable-storage claim"
        record_note = f"{record_note}; {tmpfs_note}" if record_note else tmpfs_note

    record = {
        "run_id": __import__("uuid").uuid4().hex,
        "timestamp_utc": __import__("datetime").datetime.now(__import__("datetime").timezone.utc).isoformat(),
        "spec_sha256": sha256(args.spec),
        "implementation_sha256": sha256(args.lib),
        "harness_sha256": sha256(Path(__file__)),
        "workload_sha256": sha256(args.workload),
        "model": args.model,
        "model_version": args.model_version,
        "prompt_sha256": args.prompt_sha,
        "seed": args.seed,
        "temperature": args.temperature,
        "workload_seed": 0,
        "fault_id": args.fault,
        "fault_components": faults,
        "fault_classes": classes,
        "fault_class": ("functional" if not faults else
                        classes[0] if len(classes) == 1 else "multiple"),
        "mutation": mutation,
        "file_roles": role_audit,
        "record_schema_version": 2,
        "crash_image": crash_image,
        "kernel": platform.release(),
        "filesystem": args.filesystem,
        "mount_options": args.mount_options,
        "compiler": args.compiler,
        "optimization": args.optimization,
        "verify_returncode": rc,
        "l1_pass": l1,
        "l2_pass": l2,
        "l3_pass": l3,
        "first_failing_invariant": first,
        "oracle_details": oracle_details,
        "acknowledged_write_digest": hashlib.sha256(json.dumps(acknowledged, sort_keys=True).encode()).hexdigest(),
        "observed_map_digest": hashlib.sha256(json.dumps(observed, sort_keys=True).encode()).hexdigest(),
        "raw_logs": [write_log.name, verify_log.name] +
                    ([trace_log.name] if trace_log.exists() else []),
        "note": record_note
    }
    (out / "run-record.json").write_text(json.dumps(record, indent=2, sort_keys=True), encoding="utf-8")
    print(json.dumps(record, indent=2, sort_keys=True))


if __name__ == "__main__":
    main()
