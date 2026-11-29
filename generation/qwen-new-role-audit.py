#!/usr/bin/env python3
"""Bind TideKV file roles using source literals and syscall observations."""
import hashlib
import json
from pathlib import Path
import re


def sha256(path):
    digest = hashlib.sha256()
    with Path(path).open("rb") as stream:
        for chunk in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def source_literals(source_path):
    source = Path(source_path).read_text(encoding="utf-8", errors="replace")
    values = []
    for match in re.finditer(r'"([^"\n]+)"', source):
        value = match.group(1).strip()
        if not value or len(value) > 200 or any(character.isspace() for character in value):
            continue
        values.append(value.removeprefix("./").strip("/"))
    return sorted(set(values))


def trace_last_events(trace_path, db):
    db = Path(db).resolve()
    events = {}
    for index, line in enumerate(Path(trace_path).read_text(
            encoding="utf-8", errors="replace").splitlines()):
        fields = line.split("\t")
        if not fields:
            continue
        paths = []
        if fields[0] in ("write", "rename") and len(fields) >= 3:
            paths.append(fields[2])
        elif fields[0] in ("open", "fsync-file", "fdatasync-file") and len(fields) >= 2:
            paths.append(fields[1])
        for value in paths:
            path = Path(value)
            if not path.is_absolute():
                path = db / path
            try:
                relative = path.resolve().relative_to(db).as_posix()
            except ValueError:
                continue
            events[relative] = index
    return events


def literal_matches(literal, relative):
    name = Path(relative).name.lower()
    path = relative.lower()
    value = literal.lower()
    if "%" in value:
        pieces = re.split(r'%[-+0 #]*\d*(?:\.\d+)?(?:hh|h|ll|l|j|z|t|L)?[diuoxXfFeEgGcs]',
                          value)
        prefix, suffix = pieces[0], pieces[-1]
        return (not prefix or name.startswith(prefix) or path.startswith(prefix)) and (
            not suffix or name.endswith(suffix))
    if value.startswith("."):
        return name.endswith(value)
    if value.endswith(("-", "_")):
        return name.startswith(value) or path.startswith(value)
    return (name == value or path == value or path.startswith(value + "/") or
            name.startswith(value + ".") or name.startswith(value + "_") or
            name.startswith(value + "-") or name.endswith("." + value))


def trace_rename_destinations(trace_path, db):
    db = Path(db).resolve()
    destinations = set()
    for line in Path(trace_path).read_text(encoding="utf-8", errors="replace").splitlines():
        fields = line.split("\t")
        if len(fields) < 3 or fields[0] != "rename":
            continue
        path = Path(fields[2])
        if not path.is_absolute():
            path = db / path
        try:
            destinations.add(path.resolve().relative_to(db).as_posix())
        except ValueError:
            continue
    return destinations


def numbered_segment_layout(paths):
    names = [Path(path).name for path in paths]
    if not all(re.search(r"\d", name) for name in names):
        return False
    skeletons = {re.sub(r"\d+", "#", name) for name in names}
    return len(skeletons) == 1


def audit_roles(source_path, db, trace_path):
    source_path, db, trace_path = Path(source_path), Path(db), Path(trace_path)
    if not source_path.is_file() or not db.is_dir() or not trace_path.is_file():
        raise ValueError("role audit requires source, database directory, and syscall trace")
    literals = source_literals(source_path)
    wal_literals = [value for value in literals if "wal" in value.lower() and
                    not value.lower().endswith((".old", ".new", ".tmp"))]
    manifest_literals = [value for value in literals if "manifest" in value.lower() and
                         not value.lower().endswith(".tmp")]
    sst_literals = [value for value in literals if ".sst" in value.lower()]
    files = sorted(path.relative_to(db).as_posix() for path in db.rglob("*") if path.is_file())
    last_events = trace_last_events(trace_path, db)

    def matching(role_literals, excluded_suffixes=()):
        matched = [relative for relative in files if any(
            literal_matches(value, relative) for value in role_literals)]
        matched = [relative for relative in matched if not relative.lower().endswith(
            excluded_suffixes)]
        return sorted(set(matched), key=lambda relative: (-last_events.get(relative, -1), relative))

    wal = matching(wal_literals, (".old", ".new", ".tmp"))
    manifest = matching(manifest_literals, (".tmp",))
    sst = matching(sst_literals)
    published = trace_rename_destinations(trace_path, db)
    if not wal or (len(wal) > 1 and not (
            numbered_segment_layout(wal) and set(wal).issubset(published))):
        raise ValueError(f"source-validated role audit found {len(wal)} WAL files; "
                         f"candidates={wal}")
    if len(manifest) > 2:
        raise ValueError(f"source-validated role audit found {len(manifest)} MANIFEST files; "
                         f"candidates={manifest}")
    roles = {"wal": wal, "manifest": manifest, "sst": sst}
    audit = {
        "method": "source_validated_syscall_layout",
        "audited": True,
        "roles": roles,
        "source_sha256": sha256(source_path),
        "trace_sha256": sha256(trace_path),
        "source_literals": {"wal": wal_literals, "manifest": manifest_literals, "sst": sst_literals},
        "observed_files": files,
        "last_event_index": last_events,
        "rule": "Source literals must identify each observed role; backup and temporary files are excluded; multiple WALs require numbered names published by rename; roles are ordered newest first by trace event.",
    }
    return roles, audit
