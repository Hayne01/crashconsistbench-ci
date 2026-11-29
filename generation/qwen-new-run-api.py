#!/usr/bin/env python3
"""Run recorded TideKV generation against an OpenAI-compatible API provider."""
import argparse
import collections
import datetime
import json
import os
from pathlib import Path
import subprocess
import sys

ROOT = Path(__file__).resolve().parents[1]
GENERATOR = ROOT / "generation" / "qwen-new-generate-openai.py"
SPECS = ("B-complete.md", "qwen-new-spec-pseudocode.md", "qwen-new-spec-formal.md")
SEEDS = (11, 29, 47, 83, 131, 179, 227, 281, 337, 389)


def run_sample(args, spec, seed):
    sample = args.out / Path(spec).stem / f"seed-{seed}"
    command = [
        sys.executable, str(GENERATOR), "--model", args.model,
        "--model-version", args.model_version, "--family", args.family,
        "--provider", args.provider, "--base-url", args.base_url,
        "--api-key-env", args.api_key_env, "--spec", str(ROOT / "spec" / spec),
        "--seed", str(seed), "--temperature", str(args.temperature),
        "--repair-rounds", str(args.repair_rounds), "--max-tokens", str(args.max_tokens),
        "--token-field", args.token_field, "--timeout", str(args.timeout),
        "--compiler", args.compiler, "--out", str(sample), "--functional",
    ]
    if args.reasoning:
        command.append("--reasoning")
        if args.reasoning_effort:
            command += ["--reasoning-effort", args.reasoning_effort]
    if args.thinking:
        command += ["--thinking", args.thinking, "--thinking-style", args.thinking_style]
    if args.omit_seed:
        command.append("--omit-seed")
    env = os.environ.copy()
    if not env.get(args.api_key_env):
        raise RuntimeError(f"{args.api_key_env} is required; it is read only from the environment")
    completed = subprocess.run(command, capture_output=True, text=True,
                               timeout=args.timeout * (args.repair_rounds + 1) + 300,
                               env=env)
    (sample / "qwen-new-generator.stdout.log").write_text(
        completed.stdout + completed.stderr, encoding="utf-8")
    record_path = sample / "generation-record.json"
    if not record_path.is_file():
        raise RuntimeError(f"generator produced no record: rc={completed.returncode}")
    record = json.loads(record_path.read_text(encoding="utf-8"))
    return {"spec": spec, "seed": seed, "command": command,
            "returncode": completed.returncode, "status": record["status"],
            "record": str(record_path)}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--provider", required=True)
    parser.add_argument("--model", required=True)
    parser.add_argument("--model-version", required=True)
    parser.add_argument("--family", required=True)
    parser.add_argument("--base-url", required=True)
    parser.add_argument("--api-key-env", required=True)
    parser.add_argument("--out", type=Path, required=True)
    parser.add_argument("--probe", action="store_true")
    parser.add_argument("--reasoning", action="store_true")
    parser.add_argument("--reasoning-effort", choices=("low", "high", "max"))
    parser.add_argument("--thinking", choices=("enabled", "disabled"))
    parser.add_argument("--thinking-style", choices=("deepseek", "qwen"), default="deepseek")
    parser.add_argument("--omit-seed", action="store_true")
    parser.add_argument("--token-field", choices=("max_tokens", "max_completion_tokens"),
                        default="max_tokens")
    parser.add_argument("--temperature", type=float, default=0.2)
    parser.add_argument("--repair-rounds", type=int, default=2)
    parser.add_argument("--max-tokens", type=int, default=8192)
    parser.add_argument("--timeout", type=int, default=600)
    parser.add_argument("--compiler", default="g++")
    args = parser.parse_args()
    if not os.environ.get(args.api_key_env):
        raise RuntimeError(f"{args.api_key_env} is required; it is read only from the environment")
    args.out = args.out.resolve()
    args.out.mkdir(parents=True, exist_ok=True)
    jobs = ((SPECS[0], SEEDS[0]),) if args.probe else tuple(
        (spec, seed) for spec in SPECS for seed in SEEDS)
    record = {
        "schema_version": 1,
        "started_at_utc": datetime.datetime.now(datetime.timezone.utc).isoformat(),
        "status": "STARTED",
        "mode": "probe" if args.probe else "cohort",
        "provider": args.provider,
        "model": args.model,
        "model_version": args.model_version,
        "family": args.family,
        "base_url": args.base_url,
        "api_key_env": args.api_key_env,
        "reasoning": args.reasoning,
        "reasoning_effort": args.reasoning_effort,
        "thinking": args.thinking,
        "thinking_style": args.thinking_style,
        "omit_seed": args.omit_seed,
        "token_field": args.token_field,
        "temperature": None if args.reasoning else args.temperature,
        "seeds": [seed for _, seed in jobs],
        "specs": [spec for spec, _ in jobs],
        "samples": [],
    }
    record_path = args.out / "qwen-new-api-record.json"
    try:
        for spec, seed in jobs:
            sample = run_sample(args, spec, seed)
            record["samples"].append(sample)
            print(json.dumps(sample, sort_keys=True), flush=True)
        record["status"] = "GENERATION_RECORDED"
        record["sample_status_counts"] = dict(collections.Counter(
            sample["status"] for sample in record["samples"]))
    except Exception as exc:
        record["status"] = "ERROR"
        record["error"] = f"{type(exc).__name__}: {exc}"
        raise
    finally:
        record["finished_at_utc"] = datetime.datetime.now(datetime.timezone.utc).isoformat()
        record_path.write_text(json.dumps(record, indent=2, sort_keys=True) + "\n",
                               encoding="utf-8")
    print(json.dumps({"status": record["status"], "samples": len(record["samples"]),
                      "output": str(args.out)}, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
