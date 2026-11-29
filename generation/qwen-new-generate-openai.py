#!/usr/bin/env python3
import argparse
import datetime
import email.utils
import hashlib
import json
import math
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
MAX_PROVIDER_INT_DIGITS = 1000


def unique_provider_object(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError(f"duplicate provider response key: {key}")
        result[key] = value
    return result


def bounded_provider_int(text):
    if len(text.lstrip("-")) > MAX_PROVIDER_INT_DIGITS:
        raise ValueError("provider response integer exceeds safety limit")
    return int(text)


def finite_provider_float(text):
    value = float(text)
    if not math.isfinite(value):
        raise ValueError("provider response number is not finite")
    return value


def reject_provider_constant(text):
    raise ValueError(f"provider response constant is not valid JSON: {text}")


def token_total(calls):
    values = [call.get("total_tokens") for call in calls]
    if not values or not all(valid_token_number(value) for value in values):
        return None
    total = sum(values)
    return total if valid_token_number(total) else None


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


def normalized_provider_error(body):
    try:
        parsed = json.loads(body)
    except json.JSONDecodeError:
        return body.lower()
    return json.dumps(parsed, ensure_ascii=False, sort_keys=True).lower()


def valid_token_number(value):
    if type(value) not in (int, float) or value < 0:
        return False
    try:
        return math.isfinite(value)
    except OverflowError:
        return False


def response_details(response):
    if not isinstance(response, dict) or not isinstance(response.get("choices"), list) or not response["choices"]:
        raise ValueError("provider response has no choices")
    choice = response["choices"][0]
    if not isinstance(choice, dict) or not isinstance(choice.get("message"), dict):
        raise ValueError("provider response has no message")
    message = choice["message"]
    for field in ("content", "reasoning_content"):
        if message.get(field) is not None and not isinstance(message[field], str):
            raise ValueError(f"provider response {field} is not text")
    usage = response.get("usage")
    if usage is None:
        usage = {}
    if not isinstance(usage, dict):
        raise ValueError("provider response usage is malformed")
    details = usage.get("completion_tokens_details")
    if details is None:
        details = {}
    if not isinstance(details, dict):
        raise ValueError("provider response usage is malformed")
    for source, fields in ((usage, ("prompt_tokens", "completion_tokens", "total_tokens")),
                           (details, ("reasoning_tokens",))):
        for field in fields:
            value = source.get(field)
            if value is not None and not valid_token_number(value):
                raise ValueError(f"provider response {field} is invalid")
    return message.get("content") or "", message.get("reasoning_content") or "", usage, details, choice


def request_json(url, payload, api_key, timeout):
    request = urllib.request.Request(
        url, data=json.dumps(payload).encode(),
        headers={"Authorization": "Bearer " + api_key, "Content-Type": "application/json",
                 "User-Agent": "qwen-new-crashconsistbench/1"})
    for attempt in range(5):
        try:
            with urllib.request.urlopen(request, timeout=timeout) as response:
                data = response.read()
                try:
                    return json.loads(data, parse_int=bounded_provider_int,
                                      parse_float=finite_provider_float,
                                      parse_constant=reject_provider_constant,
                                      object_pairs_hook=unique_provider_object)
                except ValueError as exc:
                    exc.provider_body = data.decode("utf-8", errors="replace")
                    raise
        except urllib.error.HTTPError as error:
            body = error.read().decode("utf-8", errors="replace")
            error.provider_body = body
            error.retry_after = error.headers.get("Retry-After")
            normalized_error = normalized_provider_error(body)
            if error.code == 429 and any(marker in normalized_error for marker in (
                    "insufficient_quota", "余额不足", "无可用资源包")):
                raise
            if error.code not in (429, 500, 502, 503, 504) or attempt == 4:
                raise
            retry_after = error.headers.get("Retry-After", "")
            if retry_after.isdigit():
                delay = min(float(retry_after), 60)
            else:
                try:
                    retry_at = email.utils.parsedate_to_datetime(retry_after)
                    if retry_at.tzinfo is None:
                        retry_at = retry_at.replace(tzinfo=datetime.timezone.utc)
                    delay = min(max(0.0, (retry_at - datetime.datetime.now(datetime.timezone.utc)).total_seconds()), 60)
                except (TypeError, ValueError, OverflowError):
                    delay = 2 ** attempt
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
    for line in combined.splitlines():
        try:
            event = json.loads(line, object_pairs_hook=unique_provider_object)
        except json.JSONDecodeError:
            continue
        except ValueError as exc:
            if "duplicate provider response key" in str(exc):
                return "functional_worker"
            continue
        if (isinstance(event, dict) and event.get("event") == "worker_exit"
                and type(event.get("returncode")) is int and event["returncode"] != 0):
            return "worker_signal" if event["returncode"] < 0 else "functional_worker"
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
        except (urllib.error.URLError, TimeoutError, ValueError) as exc:
            record["status"] = "REPAIR_API_ERROR" if record["attempts"] else "API_ERROR"
            record["failure_stage"] = "repair_api" if record["attempts"] else "generation_api"
            record["error"] = f"{type(exc).__name__}: {exc}"
            record["provider_error"] = getattr(exc, "provider_body", "")
            break
        response_path = out / f"qwen-new-response-{round_index:02d}.json"
        response_path.write_text(json.dumps(response, indent=2, allow_nan=False), encoding="utf-8")
        try:
            raw, reasoning_content, usage, token_details, choice = response_details(response)
        except ValueError as exc:
            record["status"] = "REPAIR_API_ERROR" if record["attempts"] else "API_ERROR"
            record["failure_stage"] = "provider_response"
            record["error"] = f"InvalidProviderResponse: {exc}"
            record["provider_error"] = response_path.read_text(encoding="utf-8")
            break
        record["api_calls"].append({
            "round": round_index, "response": response_path.name,
            "response_sha256": hashlib.sha256(json.dumps(response, sort_keys=True,
                                                         allow_nan=False).encode()).hexdigest(),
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
        try:
            attempt = build(source, out, Path(args.header), round_index, args.compiler)
        except subprocess.TimeoutExpired as exc:
            record["status"] = "HARNESS_ERROR"
            record["failure_stage"] = "build_harness"
            record["error"] = f"BuildTimeoutError: {exc}"
            break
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
    record["total_tokens"] = token_total(record["api_calls"])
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
        try:
            result = subprocess.run(command, capture_output=True, text=True, timeout=180)
            log_text = result.stdout + result.stderr
        except subprocess.TimeoutExpired as exc:
            log_text = "functional evaluator timeout\n" + "\n".join(
                (value.decode("utf-8", errors="replace") if isinstance(value, bytes) else value or "")
                for value in (exc.stdout, exc.stderr))
            (out / "qwen-new-functional.log").write_text(log_text, encoding="utf-8")
            record["status"] = "HARNESS_ERROR"
            record["functional"] = {"command": command, "returncode": None,
                                    "failure_stage": "evaluator_timeout", "error": f"TimeoutError: {exc}"}
            (out / "generation-record.json").write_text(json.dumps(record, indent=2, sort_keys=True, allow_nan=False), encoding="utf-8")
            print(json.dumps(record, indent=2, sort_keys=True, allow_nan=False))
            return 1
        (out / "qwen-new-functional.log").write_text(log_text, encoding="utf-8")
        record["functional"] = {"command": command, "returncode": result.returncode}
        record_path = out / "functional" / "run-record.json"
        worker_text = ""
        for worker_name in ("write.log", "verify.log"):
            worker_log = out / "functional" / worker_name
            if worker_log.is_file():
                worker_text += worker_log.read_text(encoding="utf-8", errors="replace") + "\n"
        if record_path.is_file():
            try:
                functional = json.loads(record_path.read_text(encoding="utf-8"))
                if not isinstance(functional, dict):
                    raise ValueError("functional record is not an object")
                record["functional"].update({key: functional[key] for key in
                                             ("l1_pass", "l2_pass", "l3_pass", "first_failing_invariant")})
                if any(type(functional[key]) is not bool for key in ("l1_pass", "l2_pass", "l3_pass")):
                    raise ValueError("functional oracle outcomes are not booleans")
                failure_stage = functional_failure_stage(log_text, worker_text)
                if result.returncode == 0 and not failure_stage:
                    record["status"] = "FUNCTIONAL_PASS" if functional["l1_pass"] and functional["l2_pass"] and functional["l3_pass"] else "FUNCTIONAL_FAIL"
                else:
                    record["status"] = "FUNCTIONAL_FAIL" if failure_stage else "HARNESS_ERROR"
                    if failure_stage or result.returncode != 0:
                        record["functional"]["failure_stage"] = failure_stage or "evaluator_nonzero"
            except (OSError, ValueError, KeyError) as exc:
                record["status"] = "HARNESS_ERROR"
                record["functional"]["failure_stage"] = "functional_record"
                record["functional"]["error"] = f"InvalidFunctionalRecord: {exc}"
        else:
            failure_stage = functional_failure_stage(log_text, worker_text)
            record["status"] = "FUNCTIONAL_FAIL" if failure_stage else "HARNESS_ERROR"
            if failure_stage:
                record["functional"]["failure_stage"] = failure_stage
            elif result.returncode != 0:
                record["functional"]["failure_stage"] = "evaluator_nonzero"
    (out / "generation-record.json").write_text(json.dumps(record, indent=2, sort_keys=True, allow_nan=False), encoding="utf-8")
    print(json.dumps(record, indent=2, sort_keys=True, allow_nan=False))
    return 0 if record["status"] in ("BUILD_PASS", "FUNCTIONAL_PASS") else 1


if __name__ == "__main__":
    raise SystemExit(main())
