#!/usr/bin/env python3
import importlib.util
from pathlib import Path
import unittest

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


if __name__ == "__main__":
    unittest.main()
