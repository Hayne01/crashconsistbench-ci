#!/usr/bin/env python3
"""Validate and summarize the real etcd block-prefix differential evidence."""
from __future__ import annotations

import argparse
import hashlib
import json
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
PROTOCOL = ROOT / "protocol" / "qwen-new-real-crash-image-differential.json"
EXPECTED_CELLS = {(revision, cut) for revision in ("pre_fix", "fix") for cut in ("ready", "acknowledged")}


def sha256(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def analyze(result_path: Path) -> dict:
    result = json.loads(result_path.read_text(encoding="utf-8"))
    summary = {
        "schema_version": 1,
        "status": "NOT_EVALUATED",
        "result_sha256": sha256(result_path),
        "protocol_sha256": sha256(PROTOCOL),
        "scope": "single_etcd_case_ext4_block_log_prefix_not_physical_power_loss",
        "executed_cells": 0,
        "l4_passed_cells": 0,
        "ready_recovery_trees_equal": None,
        "cells": [],
        "falsifiers": [],
    }
    if result.get("status") != "EXECUTED":
        summary["reason"] = result.get("error", "block replay was not executed")
        return summary
    if result.get("protocol_sha256") != summary["protocol_sha256"]:
        summary["falsifiers"].append("protocol hash mismatch")
    cells = result.get("results", [])
    keys = [(item.get("revision"), item.get("cut")) for item in cells]
    if len(keys) != 4 or set(keys) != EXPECTED_CELLS:
        summary["falsifiers"].append("result does not contain exactly four unique cells")
        summary["status"] = "FAIL"
        return summary
    indexed = {(item["revision"], item["cut"]): item for item in cells}
    summary["executed_cells"] = len(cells)
    summary["l4_passed_cells"] = sum(item["L4_etcd"]["status"] == "PASS" for item in cells)
    ready_trees = [
        indexed[("pre_fix", "ready")]["G0"].get("actual_tree_sha256"),
        indexed[("fix", "ready")]["G0"].get("actual_tree_sha256"),
    ]
    summary["ready_recovery_trees_equal"] = (
        ready_trees[0] == ready_trees[1]
        if all(isinstance(value, str) and value for value in ready_trees) else None
    )
    for key in sorted(EXPECTED_CELLS):
        item = indexed[key]
        summary["cells"].append({
            "revision": key[0], "cut": key[1],
            "crash_image_sha256": item["crash_image_sha256"],
            "recovered_indices": [entry["index"] for entry in item["upstream_recovery"]["entries"]],
            "G0": item["G0"]["status"], "L4_etcd": item["L4_etcd"]["status"],
        })
        if item["L4_etcd"]["status"] != "PASS":
            summary["falsifiers"].append(f"acknowledged-entry contract failed: {key[0]}/{key[1]}")
    pre_ready = indexed[("pre_fix", "ready")]
    fix_ready = indexed[("fix", "ready")]
    if pre_ready["crash_image_sha256"] == fix_ready["crash_image_sha256"]:
        summary["falsifiers"].append("ready crash images are identical")
    if pre_ready["G0"]["status"] != "FAIL":
        summary["falsifiers"].append("G0 did not reject the legal pre-fix ready namespace")
    if fix_ready["G0"]["status"] != "PASS":
        summary["falsifiers"].append("G0 did not accept the fixed ready reference namespace")
    summary["status"] = "PASS_LEGAL_STATE_VISIBILITY_ONLY" if not summary["falsifiers"] else "FAIL"
    summary["claim_boundary"] = (
        "The frozen gate passed only for a legal-state visibility difference for etcd #6368 on ext4 under "
        "dm-log-writes. It does not establish real-defect detection, cross-filesystem rates, H1-H3, or physical power loss."
        if summary["status"] == "PASS_LEGAL_STATE_VISIBILITY_ONLY"
        else "The frozen legal-state visibility gate failed; no positive visibility claim is supported. "
        "This remains a single-case ext4 dm-log-writes prefix replay, not real-defect detection, H1-H3, or physical power loss."
    )
    return summary


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--result", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True)
    arguments = parser.parse_args()
    summary = analyze(arguments.result.resolve())
    arguments.output.parent.mkdir(parents=True, exist_ok=True)
    arguments.output.write_text(json.dumps(summary, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    print(json.dumps({"status": summary["status"], "output": str(arguments.output)}, sort_keys=True))
    return 0 if summary["status"] == "PASS_LEGAL_STATE_VISIBILITY_ONLY" else 2


if __name__ == "__main__":
    raise SystemExit(main())
