#!/usr/bin/env python3
import argparse
import json
from collections import defaultdict
from pathlib import Path


def pass_at_k(c, n, k):
    if k <= 0 or n <= 0 or k > n:
        return None
    if c == n:
        return 1.0
    if n - c < k:
        return 1.0
    failure_probability = 1.0
    for i in range(k):
        failure_probability *= (n - c - i) / (n - i)
    return 1.0 - failure_probability


def fault_variant(record):
    components = record.get("fault_components", fault_components_from_id(record["fault_id"]))
    if "F7" in components:
        suppressed = record["mutation"].get("details", {}).get("directory_fsync_suppressed", False)
        if not suppressed and "components" in record["mutation"].get("details", {}):
            suppressed = any(component.get("details", {}).get("directory_fsync_suppressed")
                             for component in record["mutation"]["details"]["components"]
                             if component.get("id") == "F7")
        return "barrier_suppressed" if suppressed else "barrier_present"
    return record["fault_id"]


def fault_components_from_id(fault_id):
    return [] if fault_id == "FUNCTIONAL" else fault_id.split("+")


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--runs", required=True)
    parser.add_argument("--output", required=True)
    parser.add_argument("--allow-pending", action="store_true")
    parser.add_argument("--k", type=int, default=5)
    args = parser.parse_args()
    groups = defaultdict(list)
    pending = 0
    for path in sorted(Path(args.runs).glob("**/run-record.json")):
        record = json.loads(path.read_text(encoding="utf-8"))
        if not args.allow_pending and any(record[field] in ("pending", "", None) for field in
                                          ("model", "model_version", "prompt_sha256")):
            pending += 1
            continue
        key = (record["model"], record["spec_sha256"], record["fault_id"],
               fault_variant(record))
        groups[key].append(record)
    rows = []
    for (model, spec, fault, variant), records in sorted(groups.items()):
        n = len(records)
        implementations = {record["implementation_sha256"] for record in records}
        row = {"model": model, "spec_sha256": spec, "fault_id": fault,
               "fault_variant": variant, "n_runs": n,
               "n_implementations": len(implementations)}
        for level in (1, 2, 3):
            evaluated = [record for record in records
                         if level == 1 or record["oracle_details"].get(f"l{level}_evaluated")]
            passed = sum(record[f"l{level}_pass"] for record in evaluated)
            by_implementation = defaultdict(list)
            for record in evaluated:
                by_implementation[record["implementation_sha256"]].append(record)
            single_run = [values[0] for values in by_implementation.values() if len(values) == 1]
            single_passed = sum(record[f"l{level}_pass"] for record in single_run)
            row[f"l{level}_evaluated_n"] = len(evaluated)
            row[f"l{level}_pass_n"] = passed
            row[f"l{level}_pass_rate"] = passed / len(evaluated) if evaluated else None
            row[f"l{level}_pass_at_{args.k}"] = pass_at_k(single_passed, len(single_run), args.k)
            row[f"l{level}_pass_at_{args.k}_eligible_n"] = len(single_run)
        rows.append(row)
    result = {"k": args.k, "excluded_pending_records": pending, "groups": rows,
              "note": "Descriptive run-level counts only. pass@k uses only implementations with exactly one evaluated run in a group; technical repeats are never treated as independent samples. Confidence intervals and hypothesis tests require the frozen analysis plan and adequate sample sizes."}
    Path(args.output).write_text(json.dumps(result, indent=2, sort_keys=True), encoding="utf-8")
    print(json.dumps(result, indent=2, sort_keys=True))


if __name__ == "__main__":
    main()
