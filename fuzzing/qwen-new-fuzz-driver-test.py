#!/usr/bin/env python3
"""Unit and real-reference integration tests for qwen-new-coverage-fuzzer.py."""
from __future__ import annotations

import argparse
import importlib.util
import json
import os
from pathlib import Path
import random
import subprocess
import sys
import tempfile
import time
import unittest

HERE = Path(__file__).resolve().parent
ROOT = HERE.parent
FUZZER_PATH = HERE / "qwen-new-coverage-fuzzer.py"
SCHEMA_PATH = HERE / "qwen-new-fuzz-report.schema.json"
DEFAULT_DRIVER = HERE / "qwen-new-build" / ("qwen-new-fuzz-driver.exe" if os.name == "nt" else "qwen-new-fuzz-driver")
DEFAULT_LIB = ROOT / "harness" / ("libtidekv.dll" if os.name == "nt" else "libtidekv.so")
DEFAULT_BUILD = HERE / "qwen-new-build" / "qwen-new-build.json"


def load_fuzzer():
    spec = importlib.util.spec_from_file_location("qwen_new_coverage_fuzzer", FUZZER_PATH)
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


F = load_fuzzer()


class UnitTests(unittest.TestCase):
    def test_boundary_seeds_cover_required_cases(self):
        seeds = dict(F.boundary_seeds())
        self.assertIn("empty-key-value", seeds)
        self.assertIn("nul-binary-bounds", seeds)
        self.assertGreaterEqual(sum(op["op"] == "flush" for op in seeds["multiple-flush-reopen"]["ops"]), 3)
        mutations = {item["path"] + ":" + item["action"]
                     for workload in seeds.values() for item in workload.get("file_ops", [])}
        self.assertIn("@WAL:append", mutations)
        self.assertIn("@WAL:bitflip", mutations)
        self.assertIn("@WAL:truncate", mutations)
        self.assertIn("@MANIFEST_A:bitflip", mutations)
        self.assertIn("@MANIFEST_B:bitflip", mutations)
        self.assertIn("@NEWEST_SST:bitflip", mutations)

    def test_mutation_is_deterministic_and_valid(self):
        parent = F.boundary_seeds()[1][1]
        first, first_kind = F.mutate_workload(parent, random.Random(12345))
        second, second_kind = F.mutate_workload(parent, random.Random(12345))
        self.assertEqual(first, second)
        self.assertEqual(first_kind, second_kind)
        F.validate_workload(first, 1024 * 1024)

    def test_crash_point_uses_synced_prefix(self):
        workload = {"ops": [F.mutation("put", b"a", b"1", 1),
                            F.mutation("put", b"b", b"2", 0),
                            F.mutation("put", b"c", b"3", 1)]}
        self.assertEqual(F.crash_point(workload), 1)
        self.assertIsNone(F.crash_point({"ops": [F.mutation("put", b"a", b"1", 0)]}))

    def test_gcov_edge_parser_uses_real_counts(self):
        document = {"files": [{"file": str(ROOT / "harness" / "reference_tidekv.cpp"),
                               "functions": [{"name": "f", "start_line": 1, "execution_count": 2}],
                               "lines": [{"line_number": 10, "count": 3,
                                          "branches": [{"count": 0, "fallthrough": True, "throw": False},
                                                       {"count": 1, "fallthrough": False, "throw": False}]}]},
                              {"file": "unrelated.cpp", "lines": [{"line_number": 1, "count": 99}]}]}
        edges, counts = F.gcov_edges(document, ROOT / "harness" / "reference_tidekv.cpp")
        self.assertEqual(len(edges), 3)
        self.assertTrue(any(edge.startswith("branch:") for edge in edges))
        self.assertTrue(any(edge.startswith("block:") for edge in edges))
        self.assertNotIn("unrelated.cpp", " ".join(edges))
        self.assertEqual(sum(counts.values()), 6)

    def test_supervisor_classification(self):
        supervisor = F.Supervisor.__new__(F.Supervisor)
        cases = [
            (F.ProcessResult(1, 0.1), {}, "nonzero_exit"),
            (F.ProcessResult(71, 0.1), {"status": "oracle_mismatch"}, "oracle_mismatch"),
            (F.ProcessResult(-11, 0.1), {}, "crash"),
            (F.ProcessResult(None, 0.1, True), {}, "timeout"),
            (F.ProcessResult(0, 0.1), {"status": "ok"}, None),
        ]
        for process, driver_result, expected in cases:
            with self.subTest(expected=expected):
                self.assertEqual(supervisor.process_failure(process, driver_result), expected)

    def test_schema_is_valid_json(self):
        schema = json.loads(SCHEMA_PATH.read_text(encoding="utf-8"))
        self.assertEqual(schema["properties"]["scope"]["properties"]["persistence_proof"]["const"], False)


class IntegrationTests(unittest.TestCase):
    driver = DEFAULT_DRIVER
    library = DEFAULT_LIB
    baseline_iterations = 24
    coverage_iterations = 3
    coverage_build = DEFAULT_BUILD if DEFAULT_BUILD.is_file() else None

    def run_fuzzer(self, directory: Path, name: str, library: Path, build: Path | None,
                   iterations: int) -> tuple[subprocess.CompletedProcess[str], dict]:
        output = directory / f"{name}-result.json"
        run_dir = directory / f"{name}-run"
        command = [sys.executable, str(FUZZER_PATH), "--driver", str(self.driver), "--lib", str(library),
                   "--output", str(output), "--run-dir", str(run_dir), "--iterations", str(iterations),
                   "--timeout", "5", "--seed", "20261128", "--crash-every", "3"]
        if build:
            command += ["--build-json", str(build)]
        completed = subprocess.run(command, capture_output=True, text=True, timeout=600)
        self.assertTrue(output.is_file(), completed.stdout + completed.stderr)
        report = json.loads(output.read_text(encoding="utf-8"))
        self.validate_report(report, output)
        return completed, report

    def validate_report(self, report: dict, output: Path) -> None:
        self.assertEqual(report["summary"]["total"], len(report["runs"]))
        self.assertFalse(report["scope"]["persistence_proof"])
        self.assertFalse(report["scope"]["in_process_iteration_is_crash_test"])
        for record in report["runs"]:
            self.assertEqual(len(record["input_sha256"]), 64)
            self.assertTrue(Path(record["input"]).is_file())
            self.assertGreaterEqual(len(Path(record["writer_log"]).read_text(encoding="utf-8")), 100)
            self.assertGreaterEqual(record["writer_elapsed_seconds"], 0)
        try:
            import jsonschema
        except ImportError:
            self.assertIn("limitations", report)
        else:
            jsonschema.validate(report, json.loads(SCHEMA_PATH.read_text(encoding="utf-8")))

    def test_real_reference_dozens_and_abrupt_reopen(self):
        self.assertTrue(self.driver.is_file(), f"build driver first: {self.driver}")
        self.assertTrue(self.library.is_file(), f"reference library missing: {self.library}")
        with tempfile.TemporaryDirectory(prefix="qwen-new-fuzz-test-", dir=HERE) as temporary:
            completed, report = self.run_fuzzer(Path(temporary), "qwen-new-baseline", self.library,
                                                None, self.baseline_iterations)
            self.assertEqual(completed.returncode, 0, completed.stdout + completed.stderr)
            self.assertEqual(report["summary"]["classifications"], {"pass": self.baseline_iterations})
            self.assertEqual(report["summary"]["out_of_process_recoveries"], self.baseline_iterations)
            self.assertGreaterEqual(report["summary"]["controlled_abrupt_exit_recoveries"], 1)
            self.assertEqual(report["summary"]["crashing_inputs"], 0)
            self.assertEqual(report["coverage"]["status"], "disabled")
            self.assertGreaterEqual(report["coverage"]["unique_edges"], 0)
            for record in report["runs"]:
                if record["controlled_abrupt_exit"]:
                    self.assertEqual(record["writer_returncode"], 86)
                    self.assertTrue(record["out_of_process_recovery"])

    @unittest.skipIf(not DEFAULT_BUILD.is_file(), "instrumented build metadata not present")
    def test_real_gcov_feedback_on_chinese_path(self):
        build = json.loads(DEFAULT_BUILD.read_text(encoding="utf-8"))
        library = Path(build["library"])
        with tempfile.TemporaryDirectory(prefix="qwen-new-fuzz-cov-test-", dir=HERE) as temporary:
            completed, report = self.run_fuzzer(Path(temporary), "qwen-new-coverage", library,
                                                DEFAULT_BUILD, self.coverage_iterations)
            self.assertEqual(completed.returncode, 0, completed.stdout + completed.stderr)
            self.assertEqual(report["coverage"]["status"], "available")
            self.assertGreater(report["coverage"]["unique_edges"], 100)
            self.assertGreater(report["coverage"]["edge_kinds"]["block"], 0)
            self.assertTrue(any(record["coverage"]["new_edge_count"] > 0 for record in report["runs"]))


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--driver", type=Path, default=DEFAULT_DRIVER)
    parser.add_argument("--lib", type=Path, default=DEFAULT_LIB)
    parser.add_argument("--coverage-build", type=Path, default=DEFAULT_BUILD)
    parser.add_argument("--skip-coverage", action="store_true")
    parser.add_argument("--output", type=Path, default=HERE / "qwen-new-fuzz-driver-test-result.json")
    args = parser.parse_args()
    IntegrationTests.driver = args.driver.resolve()
    IntegrationTests.library = args.lib.resolve()
    IntegrationTests.coverage_build = None if args.skip_coverage or not args.coverage_build.is_file() else args.coverage_build.resolve()
    if IntegrationTests.coverage_build is None:
        IntegrationTests.test_real_gcov_feedback_on_chinese_path = unittest.skip("coverage disabled")(IntegrationTests.test_real_gcov_feedback_on_chinese_path)
    started = time.perf_counter()
    suite = unittest.defaultTestLoader.loadTestsFromModule(sys.modules[__name__])
    result = unittest.TextTestRunner(verbosity=2).run(suite)
    evidence = {
        "schema": "qwen-new-fuzz-driver-test-result/v1",
        "status": "pass" if result.wasSuccessful() else "fail",
        "tests_run": result.testsRun,
        "failures": [{"test": str(test), "traceback": trace} for test, trace in result.failures],
        "errors": [{"test": str(test), "traceback": trace} for test, trace in result.errors],
        "skipped": [{"test": str(test), "reason": reason} for test, reason in result.skipped],
        "driver": str(IntegrationTests.driver),
        "reference_library": str(IntegrationTests.library),
        "baseline_iterations": IntegrationTests.baseline_iterations,
        "coverage_iterations": IntegrationTests.coverage_iterations if IntegrationTests.coverage_build else 0,
        "coverage_build": str(IntegrationTests.coverage_build) if IntegrationTests.coverage_build else None,
        "elapsed_seconds": round(time.perf_counter() - started, 9),
        "persistence_proof": False,
    }
    args.output.write_text(json.dumps(evidence, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    print(json.dumps(evidence, indent=2))
    return 0 if result.wasSuccessful() else 1


if __name__ == "__main__":
    raise SystemExit(main())
