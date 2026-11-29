#!/usr/bin/env python3
import importlib.util
from pathlib import Path
import unittest

ROOT = Path(__file__).resolve().parents[1]
SPEC = importlib.util.spec_from_file_location(
    "qwen_new_export_mechanism", ROOT / "generation" / "qwen-new-export-mechanism.py")
exporter = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(exporter)


def implementation(binary, status="EVALUATED"):
    faults = [{"cell": cell, "fault": "FUNCTIONAL" if cell == "000" else cell,
               "status": status, "strict_pass": True, "any_pass": True,
               "evaluated_n": 5 if status == "EVALUATED" else 0}
              for cell in exporter.CELLS]
    return {"relative_path": "model-nonthinking/qwen-new-spec-formal/seed-11",
            "family": "family", "spec": "qwen-new-spec-formal.md", "reasoning": False,
            "generation_status": "FUNCTIONAL_PASS", "implementation_sha256": binary,
            "status": "COMPLETE", "faults": faults}


class ExportTests(unittest.TestCase):
    def test_complete_cells_are_exported_with_protocol_names(self):
        evaluation = {"design": "wmp", "implementations": [implementation("a" * 64)]}
        rows, summary = exporter.export(evaluation)
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["model"], "model-nonthinking")
        self.assertEqual(rows[0]["spec"], "F")
        self.assertEqual(rows[0]["generation_seed"], 11)
        self.assertEqual(set(rows[0]["cells"]), set(exporter.CELLS))
        self.assertEqual(summary["exported_implementations"], 1)

    def test_non_evaluated_cell_excludes_whole_implementation(self):
        sample = implementation("a" * 64)
        sample["faults"][0]["status"] = "INAPPLICABLE"
        rows, summary = exporter.export({"design": "wmp", "implementations": [sample]})
        self.assertEqual(rows, [])
        self.assertEqual(summary["missing_reasons"], {"incomplete_cells": 1})

    def test_duplicate_binary_is_not_an_independent_implementation(self):
        evaluation = {"design": "wmp", "implementations": [
            implementation("a" * 64), implementation("a" * 64)]}
        rows, summary = exporter.export(evaluation)
        self.assertEqual(len(rows), 1)
        self.assertEqual(summary["missing_reasons"], {"duplicate_binary": 1})

    def test_no_loadable_library_is_missing_not_failure_or_pass(self):
        sample = {"relative_path": "model/qwen-new-spec-formal/seed-11/a",
                  "status": "NO_LOADABLE_LIBRARY", "reason": "missing ABI symbols"}
        rows, summary = exporter.export({"design": "wmp", "implementations": [sample]})
        self.assertEqual(rows, [])
        self.assertEqual(summary["missing_reasons"], {"no_loadable_library": 1})

    def test_diagnostic_design_cannot_be_exported_as_factorial(self):
        with self.assertRaises(ValueError):
            exporter.export({"design": "faults", "implementations": []})


if __name__ == "__main__":
    unittest.main()
