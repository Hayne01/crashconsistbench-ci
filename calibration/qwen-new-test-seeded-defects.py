import dataclasses
import hashlib
import importlib.util
from pathlib import Path
import sys
import unittest

sys.dont_write_bytecode = True
HERE = Path(__file__).resolve().parent
MODULE_PATH = HERE / "qwen-new-seeded-defects.py"
SPEC = importlib.util.spec_from_file_location("qwen_new_seeded_defects_test_module", MODULE_PATH)
seeded = importlib.util.module_from_spec(SPEC)
sys.modules[SPEC.name] = seeded
SPEC.loader.exec_module(seeded)


class MutationTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.source_bytes = seeded.SOURCE.read_bytes()
        cls.source = cls.source_bytes.decode("utf-8")
        cls.source_sha = hashlib.sha256(cls.source_bytes).hexdigest()

    def test_every_mutation_has_one_unique_match_per_edit(self):
        self.assertEqual([item.id for item in seeded.MUTATIONS], [f"S{i}" for i in range(1, 11)])
        for mutation in seeded.MUTATIONS:
            with self.subTest(mutation=mutation.id):
                mutated, evidence = seeded.apply_mutation(self.source, mutation)
                self.assertNotEqual(mutated, self.source)
                self.assertEqual(len(evidence), len(mutation.edits))
                self.assertTrue(all(item["match_count"] == 1 for item in evidence))

    def test_apply_mutation_does_not_modify_reference_file(self):
        before = seeded.SOURCE.read_bytes()
        for mutation in seeded.MUTATIONS:
            seeded.apply_mutation(self.source, mutation)
        after = seeded.SOURCE.read_bytes()
        self.assertEqual(before, after)
        self.assertEqual(hashlib.sha256(after).hexdigest(), self.source_sha)

    def test_missing_transformation_target_is_an_error(self):
        original = seeded.MUTATIONS[0]
        broken_edit = dataclasses.replace(original.edits[0], old="THIS TARGET DOES NOT EXIST")
        broken = dataclasses.replace(original, edits=(broken_edit,))
        with self.assertRaisesRegex(seeded.MutationError, "S1:.*exactly once"):
            seeded.apply_mutation(self.source, broken)

    def test_duplicate_transformation_target_is_an_error(self):
        original = seeded.MUTATIONS[0]
        duplicate_edit = dataclasses.replace(original.edits[0], old="std::")
        broken = dataclasses.replace(original, edits=(duplicate_edit,))
        with self.assertRaisesRegex(seeded.MutationError, "exactly once"):
            seeded.apply_mutation(self.source, broken)


class DetectionAccountingTests(unittest.TestCase):
    def record(self, status, detected=True):
        return {
            "status": status,
            "detected": detected,
            "control_passed": True,
            "mutant_failed": True,
            "first_failing_invariant": "expected",
            "expected_first_failing_invariant": "expected",
        }

    def test_not_evaluated_never_counts_as_pass(self):
        self.assertFalse(seeded.valid_detection(self.record("NOT_EVALUATED", detected=False)))
        self.assertFalse(seeded.valid_detection(self.record("NOT_EVALUATED", detected=True)))

    def test_skip_never_counts_as_pass(self):
        self.assertFalse(seeded.valid_detection(self.record("SKIP", detected=False)))

    def test_partial_unless_all_ten_are_valid_detections(self):
        records = [self.record("DETECTED") for _ in range(9)]
        records.append(self.record("NOT_EVALUATED", detected=False))
        summary = seeded.compute_summary(records)
        self.assertEqual(summary["status"], "PARTIAL")
        self.assertEqual(summary["valid_detections"], 9)

    def test_complete_requires_ten_valid_detections(self):
        records = [self.record("DETECTED") for _ in range(10)]
        self.assertEqual(seeded.compute_summary(records)["status"], "COMPLETE")

    def test_wrong_first_failure_is_not_a_detection(self):
        record = self.record("DETECTED")
        record["first_failing_invariant"] = "different"
        self.assertFalse(seeded.valid_detection(record))


if __name__ == "__main__":
    unittest.main()
