import contextlib
import io
import json
import sys
import tempfile
import unittest
from pathlib import Path

import summarize
from summarize import fault_variant, pass_at_k


class PassAtKTests(unittest.TestCase):
    def test_all_fail(self):
        self.assertEqual(pass_at_k(0, 10, 1), 0.0)

    def test_all_pass(self):
        self.assertEqual(pass_at_k(10, 10, 1), 1.0)
        self.assertEqual(pass_at_k(10, 10, 10), 1.0)

    def test_combinatorial_value(self):
        self.assertAlmostEqual(pass_at_k(5, 10, 5), 251 / 252)

    def test_single_success_guarantees_large_k(self):
        self.assertEqual(pass_at_k(1, 10, 10), 1.0)

    def test_f7_treatments_are_separate(self):
        base = {"fault_id": "F7", "mutation": {"details": {}}}
        suppressed = {"fault_id": "F7", "mutation": {
            "details": {"directory_fsync_suppressed": True}}}
        self.assertEqual(fault_variant(base), "barrier_present")
        self.assertEqual(fault_variant(suppressed), "barrier_suppressed")

    def test_combined_f7_variant_is_separate(self):
        record = {"fault_id": "F1+F6+F7", "fault_components": ["F1", "F6", "F7"],
                  "mutation": {"details": {"components": [
                      {"id": "F1", "details": {}},
                      {"id": "F6", "details": {}},
                      {"id": "F7", "details": {"directory_fsync_suppressed": True}},
                  ]}}}
        self.assertEqual(fault_variant(record), "barrier_suppressed")

    def test_technical_repeats_are_not_pass_at_k_samples(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            record = {
                "model": "model", "model_version": "v1", "prompt_sha256": "p",
                "spec_sha256": "s", "implementation_sha256": "same-implementation",
                "fault_id": "FUNCTIONAL", "mutation": {"details": {}},
                "l1_pass": True, "l2_pass": True, "l3_pass": True,
                "oracle_details": {"l2_evaluated": True, "l3_evaluated": True},
            }
            for index in range(2):
                run_dir = root / str(index)
                run_dir.mkdir()
                (run_dir / "run-record.json").write_text(json.dumps(record), encoding="utf-8")
            argv = sys.argv
            sys.argv = ["summarize.py", "--runs", str(root), "--output", str(root / "summary.json"),
                        "--k", "1"]
            try:
                with contextlib.redirect_stdout(io.StringIO()):
                    summarize.main()
            finally:
                sys.argv = argv
            row = json.loads((root / "summary.json").read_text(encoding="utf-8"))["groups"][0]
            self.assertEqual(row["n_runs"], 2)
            self.assertEqual(row["n_implementations"], 1)
            self.assertEqual(row["l1_pass_rate"], 1.0)
            self.assertIsNone(row["l1_pass_at_1"])
            self.assertEqual(row["l1_pass_at_1_eligible_n"], 0)

    def test_invalid_k(self):
        self.assertIsNone(pass_at_k(1, 10, 11))
        self.assertIsNone(pass_at_k(1, 0, 1))


if __name__ == "__main__":
    unittest.main()
