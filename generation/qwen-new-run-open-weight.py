#!/usr/bin/env python3
"""Run recorded TideKV generation against a pinned local GGUF model."""
import argparse
import datetime
import hashlib
import json
import os
from pathlib import Path
import subprocess
import sys
import time
import urllib.request

ROOT = Path(__file__).resolve().parents[1]
GENERATOR = ROOT / "generation" / "qwen-new-generate-openai.py"
MODELS = {
    "qwen2.5-coder-1.5b": {
        "repo": "Qwen/Qwen2.5-Coder-1.5B-Instruct-GGUF",
        "filename": "qwen2.5-coder-1.5b-instruct-q4_k_m.gguf",
        "family": "qwen",
        "served_name": "qwen2.5-coder-1.5b-instruct",
    },
    "deepseek-coder-1.3b": {
        "repo": "TheBloke/deepseek-coder-1.3b-instruct-GGUF",
        "filename": "deepseek-coder-1.3b-instruct.Q4_K_M.gguf",
        "family": "deepseek",
        "served_name": "deepseek-coder-1.3b-instruct",
    },
    "qwen2.5-coder-7b": {
        "repo": "Qwen/Qwen2.5-Coder-7B-Instruct-GGUF",
        "filename": "qwen2.5-coder-7b-instruct-q4_k_m.gguf",
        "family": "qwen",
        "served_name": "qwen2.5-coder-7b-instruct",
    },
    "deepseek-coder-6.7b": {
        "repo": "tensorblock/deepseek-coder-6.7b-instruct-GGUF",
        "filename": "deepseek-coder-6.7b-instruct-Q3_K_M.gguf",
        "family": "deepseek",
        "served_name": "deepseek-coder-6.7b-instruct",
    },
}
SPECS = ("B-complete.md", "qwen-new-spec-pseudocode.md", "qwen-new-spec-formal.md")
SEEDS = (11, 29, 47, 83, 131, 179, 227, 281, 337, 389)
SEEDS_PER_SHARD = 5


def generation_jobs(spec, probe, seed_shard=None):
    specs = (spec,) if spec else SPECS
    if probe:
        return ((specs[0], SEEDS[0]),)
    seeds = SEEDS
    if seed_shard is not None:
        start = seed_shard * SEEDS_PER_SHARD
        seeds = SEEDS[start:start + SEEDS_PER_SHARD]
        if not seeds:
            raise ValueError(f"empty open-weight seed shard: {seed_shard}")
    return tuple((item, seed) for item in specs for seed in seeds)


def sha256(path):
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        for chunk in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def outer_timeout_seconds(repair_rounds, generation_timeout):
    return (repair_rounds + 1) * generation_timeout + 1200


def existing_sample(output, model, spec, seed):
    sample = output / Path(spec).stem / f"seed-{seed}"
    record_path = sample / "generation-record.json"
    if not record_path.is_file():
        return None
    record = json.loads(record_path.read_text(encoding="utf-8"))
    expected = {
        "model": model["served_name"],
        "model_version": model["revision"],
        "requested_seed": seed,
        "spec_sha256": sha256(ROOT / "spec" / spec),
    }
    mismatches = [key for key, value in expected.items() if record.get(key) != value]
    if mismatches:
        raise RuntimeError(f"refusing to resume mismatched sample {record_path}: {mismatches}")
    return {"spec": spec, "seed": seed, "command": [], "returncode": None,
            "status": record["status"], "record": str(record_path), "skipped": True}


def evaluation_error_sample(output, model, spec, seed, base_url, error, timeout,
                            stdout="", stderr="", failure_stage="outer_generation_timeout"):
    sample = output / Path(spec).stem / f"seed-{seed}"
    sample.mkdir(parents=True, exist_ok=True)
    record_path = sample / "generation-record.json"
    if record_path.is_file():
        record = json.loads(record_path.read_text(encoding="utf-8"))
    else:
        record = {
            "schema_version": 1, "model": model["served_name"],
            "family": model["family"], "provider": "openai-compatible",
            "base_url": base_url, "api_key_env": "OPENAI_API_KEY",
            "model_version": model["revision"], "requested_seed": seed,
            "seed": seed, "seed_applied": True, "spec_sha256": sha256(ROOT / "spec" / spec),
            "status": "EVALUATION_ERROR", "failure_stage": failure_stage,
            "error": f"{type(error).__name__}: {error}",
            "outer_timeout_seconds": timeout,
            "timestamp_utc": datetime.datetime.now(datetime.timezone.utc).isoformat(),
        }
        record_path.write_text(json.dumps(record, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    log_path = sample / "qwen-new-generator.stdout.log"
    if isinstance(stdout, bytes):
        stdout = stdout.decode("utf-8", errors="replace")
    if isinstance(stderr, bytes):
        stderr = stderr.decode("utf-8", errors="replace")
    log_path.write_text((stdout or "") + (stderr or ""), encoding="utf-8")
    return {"spec": spec, "seed": seed, "command": [], "returncode": None,
            "status": record["status"], "record": str(record_path)}


def resolve_model(key, cache):
    from huggingface_hub import HfApi, hf_hub_download

    config = MODELS[key]
    api = HfApi()
    info = api.model_info(config["repo"], files_metadata=True)
    available = {item.rfilename: item for item in info.siblings}
    if config["filename"] not in available:
        candidates = sorted(name for name in available if name.lower().endswith(".gguf"))
        raise RuntimeError(f"missing {config['filename']} in {config['repo']}; "
                           f"available GGUF files: {candidates}")
    model_path = Path(hf_hub_download(
        repo_id=config["repo"], filename=config["filename"],
        revision=info.sha, local_dir=str(cache)))
    record = {
        "key": key, "repo": config["repo"], "filename": config["filename"],
        "revision": info.sha, "family": config["family"],
        "served_name": config["served_name"], "path": str(model_path),
        "sha256": sha256(model_path), "size_bytes": model_path.stat().st_size,
        "license": getattr(info.card_data, "license", None),
    }
    return model_path, record


def wait_until_ready(process, port, timeout=300):
    deadline = time.monotonic() + timeout
    url = f"http://127.0.0.1:{port}/health"
    while time.monotonic() < deadline:
        if process.poll() is not None:
            raise RuntimeError(f"llama-server exited with {process.returncode}")
        try:
            with urllib.request.urlopen(url, timeout=2) as response:
                if response.status == 200:
                    return
        except OSError:
            time.sleep(1)
    raise TimeoutError("llama-server did not become healthy")


def run_sample(process, args, model, spec, seed, output):
    if process.poll() is not None:
        raise RuntimeError(f"llama-server exited with {process.returncode}")
    sample = output / Path(spec).stem / f"seed-{seed}"
    sample.mkdir(parents=True, exist_ok=True)
    base_url = f"http://127.0.0.1:{args.port}/v1"
    command = [
        sys.executable, str(GENERATOR), "--model", model["served_name"],
        "--model-version", model["revision"], "--family", model["family"],
        "--spec", str(ROOT / "spec" / spec),
        "--seed", str(seed), "--repair-rounds", str(args.repair_rounds),
        "--max-tokens", str(args.max_tokens), "--out", str(sample),
        "--base-url", base_url, "--functional",
        "--timeout", str(args.generation_timeout),
    ]
    env = os.environ.copy()
    env["OPENAI_API_KEY"] = "local-open-weight-no-secret"
    timeout = outer_timeout_seconds(args.repair_rounds, args.generation_timeout)
    try:
        completed = subprocess.run(command, capture_output=True, text=True,
                                   timeout=timeout, env=env)
    except subprocess.TimeoutExpired as exc:
        return evaluation_error_sample(output, model, spec, seed, base_url, exc, timeout,
                                       exc.stdout, exc.stderr)
    (sample / "qwen-new-generator.stdout.log").write_text(
        completed.stdout + completed.stderr, encoding="utf-8")
    record_path = sample / "generation-record.json"
    if not record_path.is_file():
        error = RuntimeError(f"generator produced no record: rc={completed.returncode}")
        return evaluation_error_sample(output, model, spec, seed, base_url, error, timeout,
                                       completed.stdout, completed.stderr,
                                       failure_stage="generator_process")
    record = json.loads(record_path.read_text(encoding="utf-8"))
    return {"spec": spec, "seed": seed, "command": command,
            "returncode": completed.returncode, "status": record["status"],
            "record": str(record_path)}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--model", choices=sorted(MODELS), required=True)
    parser.add_argument("--server", type=Path, required=True)
    parser.add_argument("--out", type=Path, required=True)
    parser.add_argument("--cache", type=Path, default=ROOT / "generation" / "runs" / ".models")
    parser.add_argument("--port", type=int, default=8080)
    parser.add_argument("--probe", action="store_true")
    parser.add_argument("--resume", action="store_true",
                        help="skip samples with an existing matching generation record")
    parser.add_argument("--spec", choices=SPECS)
    parser.add_argument("--repair-rounds", type=int, default=2)
    parser.add_argument("--max-tokens", type=int, default=8192)
    parser.add_argument("--context-size", type=int, default=8192)
    parser.add_argument("--generation-timeout", type=int, default=2400)
    parser.add_argument("--seed-shard", type=int, choices=(0, 1), default=0)
    args = parser.parse_args()
    if args.generation_timeout <= 0:
        parser.error("--generation-timeout must be positive")
    if args.context_size <= 0 or args.max_tokens <= 0:
        parser.error("--context-size and --max-tokens must be positive")
    if args.probe and args.seed_shard != 0:
        parser.error("--probe requires --seed-shard 0")
    args.out = args.out.resolve()
    args.out.mkdir(parents=True, exist_ok=True)
    model_path, model = resolve_model(args.model, args.cache.resolve())
    server_log = args.out / "qwen-new-llama-server.log"
    command = [
        str(args.server.resolve()), "-m", str(model_path), "--host", "127.0.0.1",
        "--port", str(args.port), "-c", str(args.context_size),
        "-n", str(min(args.max_tokens, args.context_size)),
        "-t", "4", "--parallel", "1", "--alias", model["served_name"],
    ]
    record = {
        "schema_version": 1,
        "started_at_utc": datetime.datetime.now(datetime.timezone.utc).isoformat(),
        "status": "STARTED", "mode": "probe" if args.probe else "cohort",
        "spec": args.spec,
        "llama_cpp": {"path": str(args.server.resolve()),
                      "sha256": sha256(args.server), "pinned_tag": "b10068"},
        "model": model, "server_command": command, "samples": [],
        "context_size": args.context_size,
        "effective_max_tokens": min(args.max_tokens, args.context_size),
        "generation_timeout_seconds": args.generation_timeout,
        "outer_timeout_seconds": outer_timeout_seconds(args.repair_rounds, args.generation_timeout),
        "resume": args.resume,
        "seed_shard": args.seed_shard,
        "seeds_per_shard": SEEDS_PER_SHARD,
    }
    with server_log.open("a" if args.resume else "w", encoding="utf-8") as log:
        process = subprocess.Popen(command, stdout=log, stderr=subprocess.STDOUT)
        try:
            wait_until_ready(process, args.port)
            jobs = generation_jobs(args.spec, args.probe, args.seed_shard)
            for spec, seed in jobs:
                sample = existing_sample(args.out, model, spec, seed) if args.resume else None
                if sample is None:
                    sample = run_sample(process, args, model, spec, seed, args.out)
                record["samples"].append(sample)
                print(json.dumps(sample, sort_keys=True), flush=True)
            record["status"] = "GENERATION_RECORDED"
        except Exception as exc:
            record["status"] = "ERROR"
            record["error"] = f"{type(exc).__name__}: {exc}"
            raise
        finally:
            process.terminate()
            try:
                process.wait(timeout=30)
            except subprocess.TimeoutExpired:
                process.kill()
                process.wait(timeout=10)
            record["finished_at_utc"] = datetime.datetime.now(datetime.timezone.utc).isoformat()
            (args.out / "qwen-new-open-weight-record.json").write_text(
                json.dumps(record, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    print(json.dumps({"status": record["status"], "samples": len(record["samples"]),
                      "output": str(args.out)}, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
