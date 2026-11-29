#!/usr/bin/env python3
import importlib.util
import unittest
from pathlib import Path

MODEL_PATH = Path(__file__).with_name("qwen-new-persistence-model.py")
SPEC = importlib.util.spec_from_file_location("qwen_new_persistence_model", MODEL_PATH)
MODEL = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(MODEL)


class PersistenceModelTests(unittest.TestCase):
    def test_correct_transition_has_no_counterexample(self):
        rows = [row for row in MODEL.evaluate() if row["scenario"] == "correct"]
        self.assertGreater(len(rows), 5)
        self.assertTrue(all(not row["violations"] for row in rows), rows)

    def test_each_fault_is_detected(self):
        rows = [row for row in MODEL.evaluate() if row["scenario"] != "correct"]
        self.assertEqual({row["scenario"] for row in rows if row["violations"]},
                         {"missing_wal_sync", "missing_dir_sync", "watermark_crosses_hole"})

    def test_missing_wal_sync_loses_acknowledged_record(self):
        row = next(row for row in MODEL.evaluate() if row["scenario"] == "missing_wal_sync")
        self.assertEqual(row["violations"]["S1_acknowledged_preservation"], [1])

    def test_missing_dir_sync_violates_publication_order(self):
        row = next(row for row in MODEL.evaluate() if row["scenario"] == "missing_dir_sync")
        self.assertIn("S6_publication_ordering", row["violations"])


if __name__ == "__main__":
    unittest.main()
