#!/usr/bin/env python3
import importlib.util
import json
from pathlib import Path
import subprocess
import tempfile
from types import SimpleNamespace
import unittest
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
SPEC = importlib.util.spec_from_file_location(
    "qwen_new_run_open_weight", ROOT / "generation" / "qwen-new-run-open-weight.py")
runner = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(runner)


class OpenWeightShardTests(unittest.TestCase):
    def test_full_cohort_has_thirty_independent_units(self):
        jobs = runner.generation_jobs(None, False)
        self.assertEqual(len(jobs), 30)
        self.assertEqual(len({seed for _, seed in jobs}), 10)

    def test_specification_shard_has_ten_units(self):
        jobs = runner.generation_jobs("qwen-new-spec-formal.md", False)
        self.assertEqual(len(jobs), 10)
        self.assertEqual({spec for spec, _ in jobs}, {"qwen-new-spec-formal.md"})

    def test_seed_shards_partition_the_cohort(self):
        first = runner.generation_jobs(None, False, 0)
        second = runner.generation_jobs(None, False, 1)
        self.assertEqual(len(first), 15)
        self.assertEqual(len(second), 15)
        self.assertEqual({seed for _, seed in first + second}, set(runner.SEEDS))
        self.assertFalse({seed for _, seed in first} & {seed for _, seed in second})

    def test_empty_seed_shard_is_rejected(self):
        with self.assertRaises(ValueError):
            runner.generation_jobs(None, False, 2)

    def test_probe_uses_the_requested_specification(self):
        self.assertEqual(runner.generation_jobs("qwen-new-spec-pseudocode.md", True),
                         (("qwen-new-spec-pseudocode.md", 11),))


class OpenWeightResumeTests(unittest.TestCase):
    def setUp(self):
        self.model = {"served_name": "test-model", "revision": "test-revision",
                      "family": "test"}
        self.spec = "B-complete.md"
        self.seed = 11

    def write_record(self, output, **overrides):
        sample = output / Path(self.spec).stem / f"seed-{self.seed}"
        sample.mkdir(parents=True)
        record = {"model": self.model["served_name"],
                  "model_version": self.model["revision"],
                  "requested_seed": self.seed,
                  "spec_sha256": runner.sha256(runner.ROOT / "spec" / self.spec),
                  "status": "BUILD_FAIL"}
        record.update(overrides)
        path = sample / "generation-record.json"
        path.write_text(json.dumps(record), encoding="utf-8")
        return path

    def test_outer_timeout_covers_generation_and_all_repair_rounds(self):
        self.assertEqual(runner.outer_timeout_seconds(2, 2400), 8400)

    def test_resume_skips_matching_record_without_rewriting_it(self):
        with tempfile.TemporaryDirectory() as tmp:
            output = Path(tmp)
            path = self.write_record(output)
            before = path.read_bytes()
            result = runner.existing_sample(output, self.model, self.spec, self.seed)
            self.assertTrue(result["skipped"])
            self.assertEqual(result["status"], "BUILD_FAIL")
            self.assertEqual(path.read_bytes(), before)

    def test_resume_rejects_mismatched_model_revision(self):
        with tempfile.TemporaryDirectory() as tmp:
            self.write_record(Path(tmp), model_version="other-revision")
            with self.assertRaisesRegex(RuntimeError, "model_version"):
                runner.existing_sample(Path(tmp), self.model, self.spec, self.seed)

    def test_outer_timeout_is_recorded_as_evaluation_error(self):
        with tempfile.TemporaryDirectory() as tmp:
            output = Path(tmp)
            args = SimpleNamespace(port=8080, repair_rounds=2, max_tokens=8192,
                                   generation_timeout=2400)
            error = subprocess.TimeoutExpired("generator", 8400, output=b"partial",
                                              stderr=b"diagnostic")
            with mock.patch.object(runner.subprocess, "run", side_effect=error):
                result = runner.run_sample(mock.Mock(poll=mock.Mock(return_value=None)),
                                           args, self.model, self.spec, self.seed, output)
            record = json.loads(Path(result["record"]).read_text(encoding="utf-8"))
            self.assertEqual(result["status"], "EVALUATION_ERROR")
            self.assertEqual(record["failure_stage"], "outer_generation_timeout")
            self.assertEqual(record["base_url"], "http://127.0.0.1:8080/v1")
            self.assertEqual(record["outer_timeout_seconds"], 8400)
            self.assertEqual((output / "B-complete" / "seed-11" /
                              "qwen-new-generator.stdout.log").read_text(encoding="utf-8"),
                             "partialdiagnostic")

    def test_generator_without_record_is_not_counted_as_missing(self):
        with tempfile.TemporaryDirectory() as tmp:
            output = Path(tmp)
            args = SimpleNamespace(port=8080, repair_rounds=0, max_tokens=8192,
                                   generation_timeout=10)
            completed = SimpleNamespace(returncode=9, stdout="out", stderr="err")
            with mock.patch.object(runner.subprocess, "run", return_value=completed):
                result = runner.run_sample(mock.Mock(poll=mock.Mock(return_value=None)),
                                           args, self.model, self.spec, self.seed, output)
            record = json.loads(Path(result["record"]).read_text(encoding="utf-8"))
            self.assertEqual(result["status"], "EVALUATION_ERROR")
            self.assertEqual(record["failure_stage"], "generator_process")
            self.assertIn("rc=9", record["error"])


if __name__ == "__main__":
    unittest.main()
