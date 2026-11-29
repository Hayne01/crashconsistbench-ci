#!/usr/bin/env python3
"""Export complete W/M/P implementation cells for mechanism statistics."""
import argparse
import collections
import hashlib
import json
from pathlib import Path, PurePosixPath

CELLS = ("000", "100", "010", "001", "110", "101", "011", "111")
SPECS = {
    "B-complete.md": "N",
    "qwen-new-spec-pseudocode.md": "P",
    "qwen-new-spec-formal.md": "F",
}


def implementation_row(implementation):
    relative = PurePosixPath(implementation["relative_path"].replace("\\", "/"))
    if len(relative.parts) < 3:
        raise ValueError(f"invalid implementation path: {relative}")
    model_configuration, spec_directory, seed_directory = relative.parts[:3]
    spec = SPECS.get(implementation["spec"])
    if spec is None:
        raise ValueError(f"unknown specification: {implementation['spec']}")
    if not seed_directory.startswith("seed-"):
        raise ValueError(f"invalid generation seed directory: {seed_directory}")
    faults = {fault.get("cell", fault["fault"]): fault for fault in implementation["faults"]}
    if set(faults) != set(CELLS):
        raise ValueError(f"{relative}: expected exactly the eight W/M/P cells")
    incomplete = {cell: faults[cell]["status"] for cell in CELLS
                  if faults[cell]["status"] != "EVALUATED"}
    if incomplete:
        return None, {"implementation_id": relative.as_posix(), "reason": "incomplete_cells",
                      "cell_status": incomplete}
    return {
        "implementation_id": relative.as_posix(),
        "family": implementation.get("family") or "unknown",
        "model": model_configuration,
        "reasoning": implementation.get("reasoning"),
        "spec": spec,
        "generation_seed": int(seed_directory.removeprefix("seed-")),
        "generation_status": implementation.get("generation_status"),
        "binary_sha256": implementation["implementation_sha256"],
        "build_pass": True,
        "cells": {
            cell: {
                "strict_pass": faults[cell]["strict_pass"],
                "any_pass": faults[cell]["any_pass"],
                "evaluation_status": "evaluated",
                "technical_repeats": faults[cell]["evaluated_n"],
            }
            for cell in CELLS
        },
    }, None


def export(evaluation):
    if evaluation.get("design") != "wmp":
        raise ValueError("mechanism export requires design=wmp")
    rows = []
    missing = []
    seen_binaries = {}
    for implementation in evaluation["implementations"]:
        relative = implementation["relative_path"]
        if implementation.get("status") == "NO_LOADABLE_LIBRARY":
            missing.append({"implementation_id": relative, "reason": "no_loadable_library",
                            "detail": implementation.get("reason")})
            continue
        if implementation.get("status") != "COMPLETE":
            missing.append({"implementation_id": relative, "reason": "implementation_incomplete",
                            "status": implementation.get("status")})
            continue
        row, problem = implementation_row(implementation)
        if problem:
            missing.append(problem)
            continue
        binary = row["binary_sha256"]
        if binary in seen_binaries:
            missing.append({"implementation_id": row["implementation_id"],
                            "reason": "duplicate_binary",
                            "first_implementation_id": seen_binaries[binary]})
            continue
        seen_binaries[binary] = row["implementation_id"]
        rows.append(row)
    rows.sort(key=lambda row: row["implementation_id"])
    summary = {
        "schema_version": "qwen-new-mechanism-export-v1",
        "evaluation_canonical_sha256": hashlib.sha256(
            json.dumps(evaluation, sort_keys=True, separators=(",", ":")).encode()).hexdigest(),
        "rule": "Complete-case eight-cell W/M/P export; duplicate binaries and non-evaluated cells are excluded, never scored as passes.",
        "nominal_implementations": len(evaluation["implementations"]),
        "exported_implementations": len(rows),
        "missing_implementations": len(missing),
        "missing_reasons": dict(collections.Counter(item["reason"] for item in missing)),
        "missing": missing,
    }
    return rows, summary


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--evaluation", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--missingness", type=Path, required=True)
    args = parser.parse_args()
    evaluation = json.loads(args.evaluation.read_text(encoding="utf-8"))
    rows, summary = export(evaluation)
    args.output.parent.mkdir(parents=True, exist_ok=True)
    args.missingness.parent.mkdir(parents=True, exist_ok=True)
    args.output.write_text("".join(json.dumps(row, sort_keys=True) + "\n" for row in rows),
                           encoding="utf-8")
    args.missingness.write_text(json.dumps(summary, indent=2, sort_keys=True) + "\n",
                                encoding="utf-8")
    print(json.dumps({key: summary[key] for key in
                      ("nominal_implementations", "exported_implementations",
                       "missing_implementations", "missing_reasons")}, indent=2))
    return 0 if rows else 2


if __name__ == "__main__":
    raise SystemExit(main())
