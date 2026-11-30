#!/usr/bin/env python3
"""Capture and replay pinned etcd WAL crash prefixes with dm-log-writes."""
from __future__ import annotations

import argparse
import hashlib
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tarfile
import urllib.request

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "harness"))
import run as harness_run

PROTOCOL = ROOT / "protocol" / "qwen-new-real-crash-image-differential.json"
PROBE = ROOT / "replay" / "qwen-new-etcd-wal-probe.go"
LOG_WRITES_COMMIT = "7b70d8a6863c5de30933d42a7672d35d01d2dc6c"


class BlockRunError(RuntimeError):
    pass


def sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as source:
        for chunk in iter(lambda: source.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def canonical_hash(value) -> str:
    return hashlib.sha256(json.dumps(value, sort_keys=True, separators=(",", ":")).encode()).hexdigest()


def expected_entries(last: int):
    values = {1: "alpha", 2: "r" * 4000, 3: "beta"}
    return [{"index": index, "term": 1, "data": values[index]} for index in range(1, last + 1)]


def evaluate_l4(recovered: dict | None, expected: list[dict]) -> dict:
    if recovered is None:
        return {"status": "NOT_EVALUATED", "pass": None, "reason": "upstream recovery evidence unavailable"}
    checks = {}
    checks["metadata"] = recovered.get("metadata") == "qwen-new-etcd-6368"
    entries = recovered.get("entries")
    checks["entry_list"] = isinstance(entries, list)
    checks["acknowledged_prefix"] = entries == expected
    indices = [item.get("index") for item in entries] if isinstance(entries, list) else []
    checks["contiguous_prefix"] = indices == list(range(1, len(indices) + 1))
    checks["no_ghost"] = bool(indices) and max(indices) <= expected[-1]["index"]
    checks["hard_state"] = recovered.get("hard_state") == {"term": 1, "vote": 0, "commit": 0}
    return {"status": "PASS" if all(checks.values()) else "FAIL", "pass": all(checks.values()), "checks": checks}


def parse_probe(stdout_path: Path, stderr_path: Path) -> dict:
    lines = []
    for line in stdout_path.read_text(encoding="utf-8").splitlines():
        if not line.startswith("{"):
            continue
        value = json.loads(line)
        if isinstance(value, dict) and "mode" in value:
            lines.append(value)
    if len(lines) != 1:
        raise BlockRunError(f"expected one probe JSON object, got {len(lines)}")
    return lines[0]


class LinuxRunner:
    def __init__(self, output: Path):
        self.output = output
        self.commands = output / "qwen-new-commands.jsonl"
        self.loops = []
        self.mappers = []
        self.mounts = []

    def command(self, arguments: list[str], log: Path, *, check=True, env=None) -> subprocess.CompletedProcess:
        log.parent.mkdir(parents=True, exist_ok=True)
        record = {"argv": arguments, "log": str(log.relative_to(self.output)), "environment_overrides": sorted((env or {}).keys())}
        with self.commands.open("a", encoding="utf-8") as commands, log.open("wb") as stream:
            commands.write(json.dumps(record, sort_keys=True) + "\n")
            commands.flush()
            completed = subprocess.run(arguments, stdout=stream, stderr=subprocess.STDOUT, env=env)
        record["returncode"] = completed.returncode
        with self.commands.open("a", encoding="utf-8") as commands:
            commands.write(json.dumps(record, sort_keys=True) + "\n")
        if check and completed.returncode:
            raise BlockRunError(f"command failed ({completed.returncode}): {' '.join(arguments)}; see {log}")
        return completed

    def attach(self, image: Path, log: Path) -> str:
        completed = self.command(["losetup", "-f", "--show", str(image)], log)
        device = completed.stdout.decode().strip() if completed.stdout else ""
        # losetup writes the device to the same log because stdout is redirected.
        device = log.read_text(encoding="utf-8").strip().splitlines()[-1]
        if not device.startswith("/dev/loop"):
            raise BlockRunError(f"unexpected loop device: {device!r}")
        self.loops.append(device)
        return device

    def mount(self, device: str, directory: Path, log: Path) -> None:
        directory.mkdir(parents=True, exist_ok=True)
        self.command(["mount", device, str(directory)], log)
        self.mounts.append(directory)

    def cleanup(self) -> None:
        for directory in reversed(self.mounts):
            subprocess.run(["umount", str(directory)], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        for mapper in reversed(self.mappers):
            subprocess.run(["dmsetup", "remove", mapper], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        for device in reversed(self.loops):
            subprocess.run(["losetup", "-d", device], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        self.mounts.clear()
        self.mappers.clear()
        self.loops.clear()


def download(url: str, destination: Path) -> None:
    with urllib.request.urlopen(url, timeout=120) as response, destination.open("wb") as output:
        shutil.copyfileobj(response, output)


def extract_source(archive: Path, destination: Path) -> None:
    with tarfile.open(archive, "r:gz") as source:
        source.extractall(destination, filter="data")
    roots = list(destination.iterdir())
    if len(roots) != 1 or not roots[0].is_dir():
        raise BlockRunError("source archive must contain one root directory")
    root = roots[0]
    for child in list(root.iterdir()):
        child.rename(destination / child.name)
    root.rmdir()


def copy_sparse(source: Path, destination: Path) -> None:
    subprocess.run(["cp", "--sparse=always", str(source), str(destination)], check=True)


def prepare_gopath_package(package_root: Path, source: Path) -> None:
    if package_root.is_symlink():
        package_root.unlink()
    elif package_root.exists():
        shutil.rmtree(package_root)
    package_root.symlink_to(source, target_is_directory=True)


def build_probe(source: Path, binary: Path, log: Path) -> None:
    command_dir = source / "cmd" / "qwen-new-crash-probe"
    command_dir.mkdir(parents=True)
    shutil.copy2(PROBE, command_dir / "main.go")
    gopath = source.parent / "gopath"
    package_root = gopath / "src" / "github.com" / "coreos" / "etcd"
    package_root.parent.mkdir(parents=True, exist_ok=True)
    prepare_gopath_package(package_root, source)
    env = os.environ.copy()
    env.update({"GO111MODULE": "off", "GOPATH": str(gopath), "CGO_ENABLED": "0"})
    completed = subprocess.run(["go", "build", "-o", str(binary), "github.com/coreos/etcd/cmd/qwen-new-crash-probe"],
                               stdout=log.open("wb"), stderr=subprocess.STDOUT, env=env)
    if completed.returncode:
        raise BlockRunError(f"probe build failed; see {log}")


def prepare_sources(runner: LinuxRunner, protocol: dict) -> dict:
    case = protocol["case"]
    sources = runner.output / "qwen-new-sources"
    sources.mkdir()
    built = {}
    for revision in ("pre_fix", "fix"):
        archive = sources / f"qwen-new-etcd-{revision}.tar.gz"
        download(case["source_archives"][revision]["url"], archive)
        actual = sha256(archive)
        if actual != case["source_archives"][revision]["sha256"]:
            raise BlockRunError(f"source archive hash mismatch for {revision}")
        source = sources / revision
        extract_source(archive, source)
        binary = sources / f"qwen-new-etcd-{revision}-probe"
        build_probe(source, binary, sources / f"qwen-new-build-{revision}.log")
        built[revision] = {"archive_sha256": actual, "binary_sha256": sha256(binary), "binary": str(binary)}
    tool = sources / "qwen-new-log-writes"
    runner.command(["git", "clone", protocol["execution_environment"]["block_capture"]["userspace_source"], str(tool)],
                   sources / "qwen-new-log-writes-clone.log")
    runner.command(["git", "-C", str(tool), "checkout", "--detach", LOG_WRITES_COMMIT], sources / "qwen-new-log-writes-checkout.log")
    head = subprocess.check_output(["git", "-C", str(tool), "rev-parse", "HEAD"], text=True).strip()
    if head != LOG_WRITES_COMMIT:
        raise BlockRunError("log-writes checkout does not match the pinned commit")
    runner.command(["make", "-C", str(tool)], sources / "qwen-new-log-writes-build.log")
    built["log_writes"] = {"commit": head, "binary": str(tool / "replay-log"), "binary_sha256": sha256(tool / "replay-log")}
    return built


def create_baseline(runner: LinuxRunner, protocol: dict) -> Path:
    directory = runner.output / "qwen-new-block"
    directory.mkdir()
    baseline = directory / "qwen-new-baseline.img"
    with baseline.open("wb") as stream:
        stream.truncate(protocol["execution_environment"]["block_capture"]["base_image_bytes"])
    device = runner.attach(baseline, directory / "qwen-new-baseline-attach.log")
    runner.command(["mkfs.ext4", "-F", "-q", device], directory / "qwen-new-mkfs.log")
    runner.cleanup()
    return baseline


def capture(runner: LinuxRunner, revision: str, binary: Path, baseline: Path, directory: Path, block: dict) -> dict:
    label = revision.replace("_", "-")
    base = directory / f"qwen-new-{label}-base.img"
    log_image = directory / f"qwen-new-{label}-log.img"
    copy_sparse(baseline, base)
    with log_image.open("wb") as stream:
        stream.truncate(block["log_image_bytes"])
    base_device = runner.attach(base, directory / f"qwen-new-{label}-base-attach.log")
    log_device = runner.attach(log_image, directory / f"qwen-new-{label}-log-attach.log")
    mapper = f"qwennew{os.getpid()}{label.replace('-', '')}"
    table = f"0 {int(Path(base).stat().st_size // 512)} log-writes {base_device} {log_device}"
    runner.command(["dmsetup", "create", mapper, "--table", table], directory / f"qwen-new-{label}-dmsetup.log")
    runner.mappers.append(mapper)
    mountpoint = directory / f"qwen-new-{label}-mount"
    runner.mount(f"/dev/mapper/{mapper}", mountpoint, directory / f"qwen-new-{label}-mount.log")
    wal_parent = mountpoint / "qwen-new-parent"
    wal_parent.mkdir()
    env = os.environ.copy()
    env["QWEN_NEW_DM_TARGET"] = mapper
    runner.command([str(binary), "workload", str(wal_parent / "wal")], directory / f"qwen-new-{label}-workload.log", env=env)
    runner.cleanup()
    return {"base_image": str(base), "base_sha256": sha256(base), "log_image": str(log_image), "log_sha256": sha256(log_image)}


def replay(runner: LinuxRunner, capture_data: dict, mark: str, baseline: Path, destination: Path, replay_log: Path) -> Path:
    image = destination / f"qwen-new-{mark}.img"
    copy_sparse(baseline, image)
    device = runner.attach(image, destination / f"qwen-new-{mark}-attach.log")
    runner.command([str(replay_log), "--log", capture_data["log_image"], "--replay", device, "--end-mark", mark],
                   destination / f"qwen-new-{mark}-replay.log")
    runner.cleanup()
    return image


def recover_tree(runner: LinuxRunner, image: Path, binary: Path, destination: Path, label: str) -> tuple[dict, dict]:
    recovery_image = destination / f"qwen-new-{label}-recovery.img"
    copy_sparse(image, recovery_image)
    device = runner.attach(recovery_image, destination / f"qwen-new-{label}-recovery-attach.log")
    mountpoint = destination / f"qwen-new-{label}-recovery-mount"
    runner.mount(device, mountpoint, destination / f"qwen-new-{label}-recovery-mount.log")
    runner.command([str(binary), "recover", str(mountpoint / "qwen-new-parent" / "wal")],
                   destination / f"qwen-new-{label}-recover.log")
    tree = harness_run.tree_manifest(mountpoint)
    recovered = parse_probe(destination / f"qwen-new-{label}-recover.log", destination / f"qwen-new-{label}-recover.stderr.log")
    runner.cleanup()
    return recovered, tree


def make_reference(runner: LinuxRunner, binary: Path, baseline: Path, destination: Path, last: int) -> tuple[dict, dict]:
    image = destination / f"qwen-new-reference-{last}.img"
    copy_sparse(baseline, image)
    device = runner.attach(image, destination / f"qwen-new-reference-{last}-attach.log")
    mountpoint = destination / f"qwen-new-reference-{last}-mount"
    runner.mount(device, mountpoint, destination / f"qwen-new-reference-{last}-mount.log")
    wal_parent = mountpoint / "qwen-new-parent"
    wal_parent.mkdir()
    env = os.environ.copy()
    env["QWEN_NEW_REFERENCE_LAST_INDEX"] = str(last)
    runner.command([str(binary), "reference", str(wal_parent / "wal")], destination / f"qwen-new-reference-{last}-workload.log", env=env)
    runner.cleanup()
    return recover_tree(runner, image, binary, destination, f"reference-{last}")


def execute(output: Path) -> dict:
    protocol = json.loads(PROTOCOL.read_text(encoding="utf-8"))
    if os.geteuid() != 0:
        raise BlockRunError("dm-log-writes execution requires root")
    for command in ("dmsetup", "losetup", "mount", "mkfs.ext4", "go", "git", "make"):
        if shutil.which(command) is None:
            raise BlockRunError(f"required command is unavailable: {command}")
    output.mkdir(parents=True, exist_ok=False)
    runner = LinuxRunner(output)
    summary = {
        "schema_version": 1,
        "study_id": protocol["study_id"],
        "status": "NOT_EVALUATED",
        "protocol_sha256": sha256(PROTOCOL),
        "probe_sha256": sha256(PROBE),
        "scope": protocol["execution_environment"]["excluded_claims"],
        "results": [],
        "falsifiers": [],
    }
    try:
        loaded = subprocess.run(["modprobe", "dm-log-writes"], capture_output=True, text=True)
        (output / "qwen-new-modprobe.log").write_text(loaded.stdout + loaded.stderr, encoding="utf-8")
        if loaded.returncode:
            raise BlockRunError("dm-log-writes kernel module is unavailable")
        sources = prepare_sources(runner, protocol)
        summary["sources"] = sources
        baseline = create_baseline(runner, protocol)
        summary["baseline_sha256"] = sha256(baseline)
        block = output / "qwen-new-block"
        references = {}
        for revision in ("pre_fix", "fix"):
            binary = Path(sources[revision]["binary"])
            references[revision] = {mark: make_reference(runner, binary, baseline, block, mark)[1]
                                    for mark in ("ready", "acknowledged")}
            captured = capture(runner, revision, binary, baseline, block, protocol["execution_environment"]["block_capture"])
            for mark in ("ready", "acknowledged"):
                cut_dir = block / f"qwen-new-{revision.replace('_', '-')}-{mark}"
                cut_dir.mkdir()
                image = replay(runner, captured, mark, baseline, cut_dir, Path(sources["log_writes"]["binary"]))
                recovered, tree = recover_tree(runner, image, binary, cut_dir, "actual")
                expected = expected_entries(3 if mark == "acknowledged" else 2)
                reference = references[revision][mark]
                summary["results"].append({
                    "revision": revision,
                    "cut": mark,
                    "crash_image": str(image.relative_to(output)),
                    "crash_image_sha256": sha256(image),
                    "upstream_recovery": recovered,
                    "G0": {"status": "PASS" if tree == reference else "FAIL", "pass": tree == reference,
                           "actual_tree_sha256": tree["sha256"], "reference_tree_sha256": reference["sha256"],
                           "actual_files": tree["files"], "reference_files": reference["files"]},
                    "L4_etcd": evaluate_l4(recovered, expected),
                })
        summary["status"] = "EXECUTED"
        pre_ready = next(item for item in summary["results"] if item["revision"] == "pre_fix" and item["cut"] == "ready")
        fix_ready = next(item for item in summary["results"] if item["revision"] == "fix" and item["cut"] == "ready")
        if pre_ready["crash_image_sha256"] == fix_ready["crash_image_sha256"]:
            summary["falsifiers"].append("pre-fix and fixed ready images are identical")
        for item in summary["results"]:
            if item["L4_etcd"]["status"] != "PASS":
                summary["falsifiers"].append(f"acknowledged-entry contract failed: {item['revision']}/{item['cut']}")
        if pre_ready["G0"]["status"] != "FAIL":
            summary["falsifiers"].append("G0 did not reject the predicted legal pre-fix ready namespace")
        if fix_ready["G0"]["status"] != "PASS":
            summary["falsifiers"].append("G0 did not accept the fixed ready reference namespace")
        summary["claim_gate"] = "PASS_LEGAL_STATE_VISIBILITY_ONLY" if not summary["falsifiers"] else "FAIL"
    except Exception as error:
        summary["error"] = f"{type(error).__name__}: {error}"
    finally:
        runner.cleanup()
        summary["command_log_sha256"] = sha256(runner.commands) if runner.commands.exists() else None
        summary["result_sha256"] = canonical_hash(summary)
        result_path = output / "qwen-new-result.json"
        result_path.write_text(json.dumps(summary, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    return summary


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--output", type=Path, required=True)
    arguments = parser.parse_args()
    summary = execute(arguments.output.resolve())
    print(json.dumps({"status": summary["status"], "result": str(arguments.output / "qwen-new-result.json"),
                      "claim_gate": summary.get("claim_gate"), "error": summary.get("error")}, sort_keys=True))
    return 0 if summary["status"] == "EXECUTED" else 2


if __name__ == "__main__":
    raise SystemExit(main())
