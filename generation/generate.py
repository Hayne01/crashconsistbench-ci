#!/usr/bin/env python3
import argparse
import datetime
import hashlib
import json
import subprocess
import urllib.request
from pathlib import Path


def post(path, payload, timeout):
    request = urllib.request.Request("http://127.0.0.1:11434" + path,
                                     data=json.dumps(payload).encode(),
                                     headers={"Content-Type": "application/json"})
    with urllib.request.urlopen(request, timeout=timeout) as response:
        return json.load(response)


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--model", required=True)
    parser.add_argument("--spec", required=True)
    parser.add_argument("--header", required=True)
    parser.add_argument("--prefix", required=True)
    parser.add_argument("--out", required=True)
    parser.add_argument("--seed", type=int, default=0)
    parser.add_argument("--num-predict", type=int, default=8192)
    args = parser.parse_args()
    out = Path(args.out)
    out.mkdir(parents=True, exist_ok=True)
    prefix = Path(args.prefix).read_text(encoding="utf-8")
    prompt = (prefix + Path(args.spec).read_text(encoding="utf-8") +
              "\n----- PUBLIC HEADER -----\n" + Path(args.header).read_text(encoding="utf-8"))
    (out / "prompt.txt").write_text(prompt, encoding="utf-8")
    metadata = {
        "model": args.model,
        "model_version": args.model,
        "seed": args.seed,
        "temperature": 0.0,
        "num_predict": args.num_predict,
        "prompt_sha256": hashlib.sha256(prompt.encode()).hexdigest(),
        "spec_sha256": hashlib.sha256(Path(args.spec).read_bytes()).hexdigest(),
        "header_sha256": hashlib.sha256(Path(args.header).read_bytes()).hexdigest(),
        "timestamp_utc": datetime.datetime.now(datetime.timezone.utc).isoformat(),
        "repair_rounds": 0,
    }
    try:
        metadata["parameter_size"] = post("/api/show", {"model": args.model}, 30).get("details", {}).get("parameter_size")
    except Exception as exc:
        metadata["model_metadata_error"] = str(exc)
    result = post("/api/generate", {
        "model": args.model, "prompt": prompt, "stream": False,
        "options": {"temperature": 0.0, "seed": args.seed, "num_predict": args.num_predict},
    }, 1800)
    (out / "response.json").write_text(json.dumps(result, indent=2), encoding="utf-8")
    source = result.get("response", "")
    (out / "generated.cpp").write_text(source, encoding="utf-8")
    metadata["response_sha256"] = hashlib.sha256(source.encode()).hexdigest()
    metadata["done_reason"] = result.get("done_reason")
    metadata["eval_count"] = result.get("eval_count")
    metadata["total_duration_ns"] = result.get("total_duration")
    build_command = ["g++", "-std=c++17", "-shared", "-fPIC", "-O2",
                     "-I", str(Path(args.header).resolve().parent), "-o",
                     str((out / "libtidekv.so").resolve()), str((out / "generated.cpp").resolve())]
    with (out / "build.log").open("wb") as log:
        build = subprocess.run(build_command, stdout=log, stderr=subprocess.STDOUT, timeout=120)
    metadata["build_command"] = build_command
    metadata["build_returncode"] = build.returncode
    metadata["implementation_sha256"] = (hashlib.sha256((out / "libtidekv.so").read_bytes()).hexdigest()
                                         if build.returncode == 0 else None)
    (out / "generation-record.json").write_text(json.dumps(metadata, indent=2, sort_keys=True), encoding="utf-8")
    print(json.dumps(metadata, indent=2, sort_keys=True))
    return 0 if build.returncode == 0 else build.returncode


if __name__ == "__main__":
    raise SystemExit(main())
