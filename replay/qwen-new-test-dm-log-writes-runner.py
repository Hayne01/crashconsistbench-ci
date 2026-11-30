#!/usr/bin/env python3
"""Tests for the frozen real block-replay differential contract."""
from __future__ import annotations

import importlib.util
import json
from pathlib import Path
import sys
import unittest

ROOT = Path(__file__).resolve().parents[1]
SPEC = importlib.util.spec_from_file_location("qwen_new_dm_runner_test", ROOT / "replay" / "qwen-new-dm-log-writes-runner.py")
RUNNER = importlib.util.module_from_spec(SPEC)
sys.modules[SPEC.name] = RUNNER
SPEC.loader.exec_module(RUNNER)


class RealCrashImageProtocolTests(unittest.TestCase):
    def setUp(self):
        self.protocol = json.loads(RUNNER.PROTOCOL.read_text(encoding="utf-8"))

    def test_protocol_is_frozen_design_without_measured_results(self):
        self.assertEqual(self.protocol["status"], "FROZEN_DESIGN_NOT_EXECUTED")
        self.assertEqual(self.protocol["provenance"], "authored_experimental_protocol_no_measured_results")
        self.assertIn("predictions_not_results", self.protocol)
        self.assertNotIn("measured", self.protocol)

    def test_protocol_preserves_parent_and_pins_real_commits(self):
        self.assertEqual(self.protocol["parent_protocol"], "protocol/qwen-new-oracle-visibility-study.json")
        self.assertEqual(self.protocol["case"]["pre_fix"], "c449da6ff9cb64d7f980e6f5deed4f6f82b70e39")
        self.assertEqual(self.protocol["case"]["fix"], "bd7107bd4bf26219ba9852aa6c4c817ccde0191c")
        self.assertEqual(RUNNER.LOG_WRITES_COMMIT, "7b70d8a6863c5de30933d42a7672d35d01d2dc6c")
        for revision in ("pre_fix", "fix"):
            archive = self.protocol["case"]["source_archives"][revision]
            self.assertTrue(archive["url"].startswith("https://codeload.github.com/etcd-io/etcd/tar.gz/"))
            self.assertEqual(len(archive["sha256"]), 64)

    def test_workload_uses_public_save_rotation_and_acknowledged_mark(self):
        workload = " ".join(self.protocol["workload"]["setup"])
        self.assertIn("4096", workload)
        self.assertIn("4000 rotation bytes", workload)
        self.assertIn("mark ready", workload)
        self.assertIn("mark acknowledged", workload)
        self.assertNotIn("package-private", workload)
        self.assertIn("Terminate without WAL Close", workload)

    def test_replay_is_prefix_only_and_preserves_common_baseline(self):
        replay = self.protocol["execution_environment"]["block_capture"]
        self.assertIn("Do not reorder", replay["replay_semantics"])
        image_protocol = self.protocol["image_protocol"]
        self.assertIn("one raw baseline", image_protocol["common_baseline"])
        self.assertIn("Never run recovery on the preserved crash image", image_protocol["recovery"])

    def test_upstream_recovery_is_not_an_independent_oracle(self):
        self.assertEqual(self.protocol["oracles"]["upstream_recovery"]["role"],
                         "system_under_test_not_independent_correctness_oracle")
        self.assertIn("deliberately a strong byte-equality baseline", self.protocol["oracles"]["G0"]["limitation"])

    def test_l4_accepts_acknowledged_prefix(self):
        recovered = {"metadata": "qwen-new-etcd-6368", "entries": RUNNER.expected_entries(3),
                     "hard_state": {"term": 1, "vote": 0, "commit": 0}}
        result = RUNNER.evaluate_l4(recovered, RUNNER.expected_entries(3))
        self.assertEqual(result["status"], "PASS")
        self.assertTrue(result["pass"])

    def test_l4_rejects_successful_recovery_that_loses_acknowledged_entry(self):
        recovered = {"metadata": "qwen-new-etcd-6368", "entries": RUNNER.expected_entries(2),
                     "hard_state": {"term": 1, "vote": 0, "commit": 0}}
        result = RUNNER.evaluate_l4(recovered, RUNNER.expected_entries(3))
        self.assertEqual(result["status"], "FAIL")
        self.assertFalse(result["checks"]["acknowledged_prefix"])

    def test_l4_does_not_require_unacknowledged_entry(self):
        recovered = {"metadata": "qwen-new-etcd-6368", "entries": RUNNER.expected_entries(2),
                     "hard_state": {"term": 1, "vote": 0, "commit": 0}}
        self.assertEqual(RUNNER.evaluate_l4(recovered, RUNNER.expected_entries(2))["status"], "PASS")

    def test_l4_rejects_ghost_entry(self):
        entries = RUNNER.expected_entries(3)
        entries.append({"index": 4, "term": 1, "data": "ghost"})
        recovered = {"metadata": "qwen-new-etcd-6368", "entries": entries,
                     "hard_state": {"term": 1, "vote": 0, "commit": 0}}
        result = RUNNER.evaluate_l4(recovered, RUNNER.expected_entries(3))
        self.assertEqual(result["status"], "FAIL")
        self.assertFalse(result["checks"]["no_ghost"])

    def test_missing_recovery_is_not_evaluated(self):
        self.assertEqual(RUNNER.evaluate_l4(None, RUNNER.expected_entries(2))["status"], "NOT_EVALUATED")

    def test_probe_has_no_private_cut_or_close_call(self):
        source = RUNNER.PROBE.read_text(encoding="utf-8")
        self.assertNotIn(".cut(", source)
        self.assertNotIn(".Close()", source.replace("parent.Close()", "").replace("dir.Close()", ""))
        self.assertIn("wal.SegmentSizeBytes = 4096", source)
        self.assertIn('mark("ready")', source)
        self.assertIn('mark("acknowledged")', source)

    def test_probe_parser_ignores_upstream_log_lines(self):
        import tempfile
        with tempfile.TemporaryDirectory() as temporary:
            path = Path(temporary) / "probe.log"
            path.write_text('2026-11-30T00:00:00Z INFO wal opened\n{"mode":"recover","entries":[]}\n', encoding="utf-8")
            self.assertEqual(RUNNER.parse_probe(path, path)["mode"], "recover")

    def test_expected_entries_are_exact(self):
        self.assertEqual(RUNNER.expected_entries(1), [{"index": 1, "term": 1, "data": "alpha"}])
        self.assertEqual(len(RUNNER.expected_entries(2)[1]["data"]), 4000)
        self.assertEqual(RUNNER.expected_entries(3)[2]["data"], "beta")


if __name__ == "__main__":
    unittest.main(verbosity=2)
