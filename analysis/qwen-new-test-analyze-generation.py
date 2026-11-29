#!/usr/bin/env python3
import hashlib
import importlib.util
import json
from pathlib import Path
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[1]
SPEC = importlib.util.spec_from_file_location(
    "qwen_new_analyze_generation", ROOT / "analysis" / "qwen-new-analyze-generation.py")
analysis = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(analysis)


class GenerationInventoryTests(unittest.TestCase):
    def write_unit(self, model, spec, seed, status, library=None):
        sample = model / spec / f"seed-{seed}"
        sample.mkdir(parents=True)
        attempts = []
        binary_hash = None
        if library is not None:
            (sample / "libtidekv.so").write_bytes(library)
            (sample / "qwen-new-attempt-00.cpp").write_bytes(b"source")
            binary_hash = hashlib.sha256(library).hexdigest()
            attempts = [{"returncode": 0, "library": "libtidekv.so",
                         "source": "qwen-new-attempt-00.cpp"}]
        record = {
            "model": "model", "model_version": "v1", "family": "family",
            "provider": "provider", "reasoning": False, "status": status,
            "seed": None, "requested_seed": seed, "seed_applied": False,
            "attempts": attempts, "repair_rounds": 0,
            "implementation_sha256": binary_hash,
            "api_calls": [{"prompt_tokens": 10, "completion_tokens": 20,
                           "reasoning_tokens": None, "total_tokens": 30,
                           "completion_truncated": False}],
            "total_tokens": 30,
            "functional": {"returncode": 0 if status == "FUNCTIONAL_PASS" else 1},
        }
        (sample / "generation-record.json").write_text(json.dumps(record), encoding="utf-8")
        return sample / "generation-record.json"

    def test_path_seed_and_unique_binary_counts_are_preserved(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            model = root / "model-config"
            model.mkdir()
            (model / "qwen-new-api-record.json").write_text("{}", encoding="utf-8")
            self.write_unit(model, "B-complete", 11, "FUNCTIONAL_PASS", b"same")
            self.write_unit(model, "B-complete", 29, "FUNCTIONAL_FAIL", b"same")
            self.write_unit(model, "qwen-new-spec-pseudocode", 11, "API_ERROR")
            result = analysis.inventory([root])
            self.assertEqual(result["nominal_implementations"], 3)
            self.assertEqual(result["buildable_implementations"], 2)
            rows = {row["spec"]: row for row in result["model_spec_summary"]}
            self.assertEqual(rows["N"]["unique_binary_implementations"], 1)
            self.assertEqual(rows["P"]["nominal_implementations"], 1)
            self.assertEqual(rows["P"]["buildable_implementations"], 0)
            self.assertEqual([unit["generation_seed"] for unit in result["units"]
                              if unit["spec"] == "N"], [11, 29])
            self.assertTrue(all(unit["record_seed"] is None for unit in result["units"]))
            self.assertEqual(result["units"][0]["total_tokens"], 30)

    def test_historical_harness_error_is_reclassified_from_worker_log(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            model = root / "model-config"
            model.mkdir()
            (model / "qwen-new-api-record.json").write_text("{}", encoding="utf-8")
            path = self.write_unit(model, "B-complete", 11, "HARNESS_ERROR", b"library")
            (path.parent / "qwen-new-functional.log").write_text(
                "RuntimeError: write worker failed with -6\n", encoding="utf-8")
            unit = analysis.inventory([root])["units"][0]
            self.assertEqual(unit["generation_status"], "HARNESS_ERROR")
            self.assertEqual(unit["failure_class"], "FUNCTIONAL_FAIL/worker_signal")
            self.assertEqual(unit["worker_failure_stage"], "worker_signal")

    def test_requested_seed_mismatch_is_rejected(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            model = root / "model-config"
            model.mkdir()
            (model / "qwen-new-api-record.json").write_text("{}", encoding="utf-8")
            path = self.write_unit(model, "B-complete", 11, "API_ERROR")
            record = json.loads(path.read_text(encoding="utf-8"))
            record["requested_seed"] = 29
            path.write_text(json.dumps(record), encoding="utf-8")
            with self.assertRaisesRegex(ValueError, "seed mismatch"):
                analysis.inventory([root])

    def test_duplicate_unit_across_roots_is_rejected(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            model = root / "model-config"
            model.mkdir()
            (model / "qwen-new-api-record.json").write_text("{}", encoding="utf-8")
            self.write_unit(model, "B-complete", 11, "API_ERROR")
            with self.assertRaisesRegex(ValueError, "duplicate generation unit"):
                analysis.inventory([root, root])


if __name__ == "__main__":
    unittest.main()
