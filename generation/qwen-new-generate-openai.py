#!/usr/bin/env python3
import argparse
import datetime
import hashlib
import json
import os
import re
import subprocess
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
REPAIR_LOG_CHARS = 8000


def repair_log_excerpt(text, limit=REPAIR_LOG_CHARS):
    if len(text) <= limit:
        return text, False
    marker = "\n... [compiler output truncated; full log retained] ...\n"
    available = limit - len(marker)
    head = (available + 1) // 2
    tail = available // 2
    return text[:head] + marker + text[-tail:], True


def sha256(path):
    return hashlib.sha256(Path(path).read_bytes()).hexdigest()


def extract_source(text):
    fenced = re.findall(r"```(?:cpp|c\+\+|cxx)?\s*\n(.*?)```", text, re.DOTALL | re.IGNORECASE)
    return fenced[-1].strip() + "\n" if fenced else text.strip() + "\n"


def request_json(url, payload, api_key, timeout):
    request = urllib.request.Request(
        url, data=json.dumps(payload).encode(),
        headers={"Authorization": "Bearer " + api_key, "Content-Type": "application/json",
                 "User-Agent": "qwen-new-crashconsistbench/1"})
    for attempt in range(5):
        try:
            with urllib.request.urlopen(request, timeout=timeout) as response:
                return json.load(response)
        except urllib.error.HTTPError as error:
            body = error.read().decode("utf-8", errors="replace")
            error.provider_body = body
            error.retry_after = error.headers.get("Retry-After")
            if error.code == 429 and "insufficient_quota" in body:
                raise
            if error.code not in (429, 500, 502, 503, 504) or attempt == 4:
                raise
            retry_after = error.headers.get("Retry-After", "")
            delay = min(float(retry_after), 60) if retry_after.isdigit() else 2 ** attempt
            time.sleep(delay)
    raise RuntimeError("unreachable retry state")


def complete(args, messages, round_index):
    payload = {"model": args.model, "messages": messages}
    token_field = getattr(args, "token_field", None)
    if token_field not in ("max_tokens", "max_completion_tokens"):
        token_field = "max_completion_tokens" if args.reasoning else "max_tokens"
    payload[token_field] = args.max_tokens
    if not args.reasoning:
        payload["temperature"] = args.temperature
        if getattr(args, "omit_seed", False) is not True:
            payload["seed"] = args.seed
    elif getattr(args, "reasoning_effort", None) in ("low", "high", "max"):
        payload["reasoning_effort"] = args.reasoning_effort
    thinking = getattr(args, "thinking", None)
    if thinking in ("enabled", "disabled"):
        if getattr(args, "thinking_style", None) == "qwen":
            payload["enable_thinking"] = thinking == "enabled"
        else:
            payload["thinking"] = {"type": thinking}
    endpoint = args.base_url.rstrip("/") + "/chat/completions"
    return request_json(endpoint, payload, args.api_key, args.timeout)


def functional_failure_stage(log_text, worker_text=""):
    combined = log_text + "\n" + worker_text
    if "undefined symbol: tidekv_" in combined:
        return "library_load"
    if "worker_timeout" in combined or "TimeoutExpired" in combined:
        return "worker_timeout"
    failed = re.search(r"(?:write|verify) worker failed with (-?\d+)", combined)
    if failed:
        return "worker_signal" if int(failed.group(1)) < 0 else "functional_worker"
    if "write worker failed with" in combined or "verify worker failed with" in combined:
        return "functional_worker"
    return None


def build_failure_class(log_text):
    lowered = log_text.lower()
    if any(token in lowered for token in ("<|im_end|>", "<|endoftext|>", "<|eot_id|>")):
        return "special_token_in_source"
    if "undefined reference" in lowered:
        return "link_error"
    if "error:" in lowered:
        return "compiler_error"
    return "compiler_failure"


def build(source, output, header, round_index, compiler):
    suffix = ".dll" if os.name == "nt" else ".so"
    source_path = output / f"qwen-new-attempt-{round_index:02d}.cpp"
    library = output / ("libtidekv" + suffix)
    source_path.write_bytes(source.encode("utf-8"))
    log_path = output / f"qwen-new-build-{round_index:02d}.log"
    if not source.strip():
        log_path.write_text("empty model content; compiler not invoked\n", encoding="utf-8")
        return {"round": round_index, "source": source_path.name, "command": [],
                "returncode": 1, "source_sha256": hashlib.sha256(source.encode()).hexdigest(),
                "library": None, "library_sha256": None, "build_log": log_path.name,
                "failure_class": "empty_content"}
    command = [compiler, "-std=c++17", "-shared", "-fPIC", "-O2", "-I",
               str(header.resolve().parent), "-o", str(library.resolve()),
               str(source_path.resolve())]
    if os.name == "nt":
        command.remove("-fPIC")
    with log_path.open("wb") as log:
        result = subprocess.run(command, stdout=log, stderr=subprocess.STDOUT, timeout=180)
    record = {"round": round_index, "source": source_path.name, "command": command,
              "returncode": result.returncode,
              "source_sha256": hashlib.sha256(source.encode()).hexdigest(),
              "library": library.name if result.returncode == 0 else None,
              "library_sha256": sha256(library) if result.returncode == 0 else None,
              "build_log": log_path.name}
    if result.returncode != 0:
        record["failure_class"] = build_failure_class(log_path.read_text(encoding="utf-8", errors="replace"))
    return record


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--model", required=True)
    parser.add_argument("--model-version")
    parser.add_argument("--family", required=True)
    parser.add_argument("--spec", default=str(ROOT / "spec" / "B-complete.md"))
    parser.add_argument("--header", default=str(ROOT / "harness" / "tidekv.h"))
    parser.add_argument("--prefix", default=str(ROOT / "generation" / "prompt-prefix.txt"))
    parser.add_argument("--out", required=True)
    parser.add_argument("--seed", type=int, default=0)
    parser.add_argument("--temperature", type=float, default=0.2)
    parser.add_argument("--max-tokens", type=int, default=8192)
    parser.add_argument("--repair-rounds", type=int, default=2)
    parser.add_argument("--reasoning", action="store_true")
    parser.add_argument("--token-field", choices=("max_tokens", "max_completion_tokens"))
    parser.add_argument("--reasoning-effort", choices=("low", "high", "max"))
    parser.add_argument("--thinking", choices=("enabled", "disabled"))
    parser.add_argument("--thinking-style", choices=("deepseek", "qwen"), default="deepseek")
    parser.add_argument("--omit-seed", action="store_true")
    parser.add_argument("--compiler", default="g++")
    parser.add_argument("--timeout", type=int, default=600)
    parser.add_argument("--base-url", default="https://api.openai.com/v1")
    parser.add_argument("--api-key-env", default="OPENAI_API_KEY")
    parser.add_argument("--provider", default="openai-compatible")
    parser.add_argument("--functional", action="store_true")
    args = parser.parse_args()
    api_key = os.environ.get(args.api_key_env)
    if not api_key:
        raise RuntimeError(f"{args.api_key_env} is required; it is read only from the environment")
    args.api_key = api_key
    out = Path(args.out)
    out.mkdir(parents=True, exist_ok=True)
    prompt = (Path(args.prefix).read_text(encoding="utf-8") +
              Path(args.spec).read_text(encoding="utf-8") +
              "\n----- PUBLIC HEADER -----\n" + Path(args.header).read_text(encoding="utf-8"))
    messages = [{"role": "user", "content": prompt}]
    record = {
        "schema_version": 1, "model": args.model, "family": args.family,
        "provider": args.provider, "base_url": args.base_url,
        "api_key_env": args.api_key_env,
        "model_version": args.model_version or args.model,
        "requested_seed": args.seed,
        "seed": None if args.reasoning or args.omit_seed else args.seed,
        "seed_applied": not args.reasoning and not args.omit_seed,
        "temperature": None if args.reasoning else args.temperature,
        "temperature_applied": not args.reasoning,
        "max_tokens": args.max_tokens, "token_field": args.token_field or (
            "max_completion_tokens" if args.reasoning else "max_tokens"),
        "reasoning": args.reasoning,
        "reasoning_effort": args.reasoning_effort,
        "thinking": args.thinking,
        "thinking_style": args.thinking_style,
        "prompt_sha256": hashlib.sha256(prompt.encode()).hexdigest(),
        "spec_sha256": sha256(args.spec), "header_sha256": sha256(args.header),
        "prefix_sha256": sha256(args.prefix), "timestamp_utc":
        datetime.datetime.now(datetime.timezone.utc).isoformat(),
        "status": "NOT_EVALUATED", "configured_repair_rounds": args.repair_rounds,
        "repair_rounds": 0, "attempts": [], "api_calls": [],
    }
    (out / "prompt.txt").write_bytes(prompt.encode("utf-8"))
    repair_log_evidence = None
    for round_index in range(args.repair_rounds + 1):
        try:
            response = complete(args, messages, round_index)
        except urllib.error.HTTPError as exc:
            record["status"] = "REPAIR_API_ERROR" if record["attempts"] else "API_ERROR"
            record["failure_stage"] = "repair_api" if record["attempts"] else "generation_api"
            record["error"] = f"{type(exc).__name__}: {exc}"
            record["http_status"] = exc.code
            record["provider_error"] = getattr(exc, "provider_body", "")
            record["retry_after"] = getattr(exc, "retry_after", None)
            break
        except (urllib.error.URLError, TimeoutError) as exc:
            record["status"] = "REPAIR_API_ERROR" if record["attempts"] else "API_ERROR"
            record["failure_stage"] = "repair_api" if record["attempts"] else "generation_api"
            record["error"] = f"{type(exc).__name__}: {exc}"
            break
        response_path = out / f"qwen-new-response-{round_index:02d}.json"
        response_path.write_text(json.dumps(response, indent=2), encoding="utf-8")
        choice = response["choices"][0]
        raw = choice["message"].get("content") or ""
        usage = response.get("usage") or {}
        reasoning_content = choice["message"].get("reasoning_content") or ""
        token_details = usage.get("completion_tokens_details") or {}
        record["api_calls"].append({
            "round": round_index, "response": response_path.name,
            "response_sha256": hashlib.sha256(json.dumps(response, sort_keys=True).encode()).hexdigest(),
            "finish_reason": choice.get("finish_reason"),
            "prompt_tokens": usage.get("prompt_tokens"),
            "completion_tokens": usage.get("completion_tokens"),
            "total_tokens": usage.get("total_tokens"),
            "content_bytes": len(raw.encode("utf-8")),
            "reasoning_content_bytes": len(reasoning_content.encode("utf-8")),
            "reasoning_tokens": token_details.get("reasoning_tokens"),
            "completion_truncated": choice.get("finish_reason") == "length",
            **({"repair_log": repair_log_evidence} if repair_log_evidence else {}),
        })
        source = extract_source(raw)
        attempt = build(source, out, Path(args.header), round_index, args.compiler)
        record["attempts"].append(attempt)
        if attempt["returncode"] == 0:
            record["status"] = "BUILD_PASS"
            record["implementation_sha256"] = attempt["library_sha256"]
            break
        if not raw.strip():
            record["status"] = ("REPAIR_TOKEN_LIMIT_NO_SOURCE" if round_index else
                                "TOKEN_LIMIT_NO_SOURCE") if choice.get("finish_reason") == "length" else (
                                "REPAIR_EMPTY_CONTENT" if round_index else "EMPTY_CONTENT")
            record["failure_stage"] = "repair_api" if round_index else "generation_api"
            break
        if round_index == args.repair_rounds:
            record["status"] = "BUILD_FAIL"
            break
        log = (out / attempt["build_log"]).read_text(encoding="utf-8", errors="replace")
        excerpt, truncated = repair_log_excerpt(log)
        repair_log_evidence = {
            "full_log": attempt["build_log"],
            "original_chars": len(log),
            "included_chars": len(excerpt),
            "truncated": truncated,
        }
        record["repair_log_evidence"] = repair_log_evidence
        messages = [
            {"role": "user", "content": prompt},
            {"role": "assistant", "content": raw},
            {"role": "user", "content": "The compiler rejected this attempt. Repair the C++17 implementation. "
             "Return the complete source only. Compiler output:\n" + excerpt},
        ]
    record["repair_rounds"] = max(0, len(record["attempts"]) - 1)
    record["total_tokens"] = sum(call["total_tokens"] or 0 for call in record["api_calls"])
    if record["status"] == "BUILD_PASS" and args.functional:
        suffix = ".dll" if os.name == "nt" else ".so"
        command = [sys.executable, str(ROOT / "harness" / "run.py"),
                   "--lib", str((out / ("libtidekv" + suffix)).resolve()),
                   "--workload", str(ROOT / "harness" / "workload.smoke.json"),
                   "--fault", "FUNCTIONAL", "--model", args.model,
                   "--model-version", record["model_version"], "--prompt-sha", record["prompt_sha256"],
                   "--compiler", args.compiler, "--optimization", "O2",
                   "--out", str((out / "functional").resolve())]
        if record["seed"] is not None:
            command += ["--seed", str(record["seed"])]
        if record["temperature"] is not None:
            command += ["--temperature", str(record["temperature"])]
        result = subprocess.run(command, capture_output=True, text=True, timeout=180)
        log_text = result.stdout + result.stderr
        (out / "qwen-new-functional.log").write_text(log_text, encoding="utf-8")
        record["functional"] = {"command": command, "returncode": result.returncode}
        record_path = out / "functional" / "run-record.json"
        if record_path.is_file():
            functional = json.loads(record_path.read_text(encoding="utf-8"))
            record["functional"].update({key: functional[key] for key in
                                         ("l1_pass", "l2_pass", "l3_pass", "first_failing_invariant")})
            record["status"] = "FUNCTIONAL_PASS" if functional["l1_pass"] and functional["l2_pass"] and functional["l3_pass"] else "FUNCTIONAL_FAIL"
        else:
            worker_log = out / "functional" / "write.log"
            worker_text = (worker_log.read_text(encoding="utf-8", errors="replace")
                           if worker_log.is_file() else "")
            failure_stage = functional_failure_stage(log_text, worker_text)
            record["status"] = "FUNCTIONAL_FAIL" if failure_stage else "HARNESS_ERROR"
            if failure_stage:
                record["functional"]["failure_stage"] = failure_stage
    (out / "generation-record.json").write_text(json.dumps(record, indent=2, sort_keys=True), encoding="utf-8")
    print(json.dumps(record, indent=2, sort_keys=True))
    return 0 if record["status"] in ("BUILD_PASS", "FUNCTIONAL_PASS") else 1


if __name__ == "__main__":
    raise SystemExit(main())
