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
ANALYZER_SPEC = importlib.util.spec_from_file_location("qwen_new_real_crash_analyzer_test", ROOT / "analysis" / "qwen-new-analyze-real-crash-image.py")
ANALYZER = importlib.util.module_from_spec(ANALYZER_SPEC)
sys.modules[ANALYZER_SPEC.name] = ANALYZER
ANALYZER_SPEC.loader.exec_module(ANALYZER)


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

    def test_shared_gopath_link_is_replaced_without_deleting_source(self):
        from unittest import mock
        package_root = mock.Mock()
        package_root.is_symlink.return_value = True
        package_root.exists.return_value = True
        source = mock.Mock()
        with mock.patch.object(RUNNER.shutil, "rmtree") as rmtree:
            RUNNER.prepare_gopath_package(package_root, source)
        package_root.unlink.assert_called_once_with()
        package_root.symlink_to.assert_called_once_with(source, target_is_directory=True)
        rmtree.assert_not_called()

    def test_capture_separates_output_directory_from_block_config(self):
        import tempfile
        from unittest import mock
        with tempfile.TemporaryDirectory() as temporary:
            directory = Path(temporary)
            baseline = directory / "baseline.img"
            baseline.write_bytes(b"baseline")
            runner = mock.Mock()
            runner.attach.side_effect = ["/dev/loop1", "/dev/loop2"]
            runner.mount.side_effect = lambda device, mountpoint, log: mountpoint.mkdir()
            copy = mock.Mock(side_effect=lambda source, destination: destination.write_bytes(source.read_bytes()))
            with mock.patch.object(RUNNER, "copy_sparse", copy), mock.patch.object(RUNNER, "sha256", return_value="a" * 64):
                captured = RUNNER.capture(runner, "pre_fix", directory / "probe", baseline,
                                          directory, {"log_image_bytes": 0})
            self.assertEqual(captured["base_sha256"], "a" * 64)
            runner.mount.assert_called_once()
            runner.cleanup.assert_called_once_with()
            self.assertEqual(runner.command.call_count, 2)


class RealCrashImageAnalysisTests(unittest.TestCase):
    def document(self, directory: Path) -> Path:
        cells = []
        for revision in ("pre_fix", "fix"):
            for cut in ("ready", "acknowledged"):
                last = 2 if cut == "ready" else 3
                cells.append({
                    "revision": revision, "cut": cut,
                    "crash_image_sha256": ("a" if revision == "pre_fix" else "b") * 32 + ("1" if cut == "ready" else "2") * 32,
                    "upstream_recovery": {"entries": RUNNER.expected_entries(last)},
                    "G0": {"status": "FAIL" if revision == "pre_fix" and cut == "ready" else "PASS"},
                    "L4_etcd": {"status": "PASS"},
                })
        path = directory / "result.json"
        path.write_text(json.dumps({"status": "EXECUTED", "protocol_sha256": RUNNER.sha256(RUNNER.PROTOCOL),
                                    "results": cells}), encoding="utf-8")
        return path

    def test_analyzer_accepts_only_legal_state_visibility_claim(self):
        import tempfile
        with tempfile.TemporaryDirectory() as temporary:
            summary = ANALYZER.analyze(self.document(Path(temporary)))
        self.assertEqual(summary["status"], "PASS_LEGAL_STATE_VISIBILITY_ONLY")
        self.assertEqual(len(summary["cells"]), 4)
        self.assertIn("does not establish real-defect detection", summary["claim_boundary"])

    def test_analyzer_does_not_promote_blocked_execution(self):
        import tempfile
        with tempfile.TemporaryDirectory() as temporary:
            path = Path(temporary) / "result.json"
            path.write_text(json.dumps({"status": "NOT_EVALUATED", "error": "module unavailable"}), encoding="utf-8")
            summary = ANALYZER.analyze(path)
        self.assertEqual(summary["status"], "NOT_EVALUATED")
        self.assertEqual(summary["reason"], "module unavailable")

    def test_analyzer_rejects_identical_ready_images(self):
        import tempfile
        with tempfile.TemporaryDirectory() as temporary:
            path = self.document(Path(temporary))
            result = json.loads(path.read_text(encoding="utf-8"))
            result["results"][2]["crash_image_sha256"] = result["results"][0]["crash_image_sha256"]
            path.write_text(json.dumps(result), encoding="utf-8")
            summary = ANALYZER.analyze(path)
        self.assertEqual(summary["status"], "FAIL")
        self.assertIn("ready crash images are identical", summary["falsifiers"])

    def test_analyzer_rejects_acknowledged_entry_loss(self):
        import tempfile
        with tempfile.TemporaryDirectory() as temporary:
            path = self.document(Path(temporary))
            result = json.loads(path.read_text(encoding="utf-8"))
            result["results"][3]["L4_etcd"]["status"] = "FAIL"
            path.write_text(json.dumps(result), encoding="utf-8")
            summary = ANALYZER.analyze(path)
        self.assertEqual(summary["status"], "FAIL")
        self.assertTrue(any("contract failed" in item for item in summary["falsifiers"]))


if __name__ == "__main__":
    unittest.main(verbosity=2)
