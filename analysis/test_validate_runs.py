import contextlib
import hashlib
import io
import json
import sys
import tempfile
import unittest
from pathlib import Path

import validate_runs


def valid_record():
    return {
        "run_id": "run-1",
        "timestamp_utc": "2026-11-28T00:00:00+00:00",
        "spec_sha256": "spec",
        "implementation_sha256": "implementation",
        "harness_sha256": "harness",
        "workload_sha256": "workload",
        "model": "model",
        "model_version": "version",
        "prompt_sha256": "prompt",
        "seed": 0,
        "temperature": 0.0,
        "workload_seed": 0,
        "fault_id": "FUNCTIONAL",
        "fault_class": "functional",
        "mutation": {"id": "FUNCTIONAL", "details": {}},
        "record_schema_version": 2,
        "crash_image": {"directory": "crash-image", "manifest": "crash-image-manifest.json",
                        "sha256": "manifest-digest", "file_count": 1},
        "kernel": "kernel",
        "filesystem": "ext4",
        "mount_options": "rw,relatime",
        "compiler": "g++",
        "optimization": "O2",
        "verify_returncode": 0,
        "l1_pass": True,
        "l2_pass": True,
        "l3_pass": True,
        "first_failing_invariant": None,
        "oracle_details": {"l2_evaluated": True, "l3_evaluated": True},
        "acknowledged_write_digest": "ack",
        "observed_map_digest": "observed",
        "raw_logs": ["write.log", "verify.log"],
    }


def valid_seeded_result():
    mutations = []
    detected_ids = {"S3", "S4", "S5", "S6", "S7", "S8", "S9"}
    for index in range(1, 11):
        mutation_id = f"S{index}"
        if mutation_id in detected_ids:
            status = "DETECTED"
        elif mutation_id == "S1":
            status = "SKIP"
        else:
            status = "NOT_EVALUATED"
        detected = status == "DETECTED"
        mutations.append({
            "id": mutation_id,
            "status": status,
            "detected": detected,
            "control_passed": True,
            "mutant_failed": detected,
            "expected_first_failing_invariant": f"invariant-{mutation_id}",
            "first_failing_invariant": f"invariant-{mutation_id}" if detected else None,
            "build": {"returncode": 0},
            "observed_result": {
                "control": {"passed": True},
                "mutant": {"passed": not detected},
            },
        })
    return {
        "reference_source_unchanged": True,
        "reference_source_sha256_before": "same",
        "reference_source_sha256_after": "same",
        "status": "PARTIAL",
        "summary": {
            "total": 10,
            "valid_detections": 7,
            "detected": 7,
            "not_evaluated": 2,
            "skipped": 1,
            "errors": 0,
            "status": "PARTIAL",
        },
        "mutations": mutations,
    }


class ValidateRunsTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.run_dir = self.root / "run"
        self.run_dir.mkdir()
        for name in ("write.log", "verify.log"):
            (self.run_dir / name).write_text(
                '{"event":"worker_start"}\n{"event":"worker_exit","returncode":0}\n',
                encoding="utf-8")
        image = self.run_dir / "crash-image"
        image.mkdir()
        data = b"frozen-database"
        (image / "state.db").write_bytes(data)
        entries = [{"path": "state.db", "size": len(data),
                    "sha256": hashlib.sha256(data).hexdigest()}]
        digest = hashlib.sha256(json.dumps(entries, sort_keys=True,
                                           separators=(",", ":")).encode()).hexdigest()
        (self.run_dir / "crash-image-manifest.json").write_text(
            json.dumps({"files": entries, "sha256": digest}), encoding="utf-8")
        self.crash_digest = digest

    def tearDown(self):
        self.tmp.cleanup()

    def validate(self):
        argv = sys.argv
        sys.argv = ["validate_runs.py", "--runs", str(self.root)]
        output = io.StringIO()
        try:
            with contextlib.redirect_stdout(output):
                status = validate_runs.main()
        finally:
            sys.argv = argv
        return status, output.getvalue()

    def write_record(self, record):
        record["crash_image"]["sha256"] = self.crash_digest
        (self.run_dir / "run-record.json").write_text(json.dumps(record), encoding="utf-8")

    def test_relative_logs_resolve_beside_record(self):
        self.write_record(valid_record())
        status, output = self.validate()
        self.assertEqual(status, 0, output)

    def test_empty_run_set_is_rejected(self):
        status, output = self.validate()
        self.assertEqual(status, 1)
        self.assertIn("no run records found", output)

    def test_empty_raw_log_is_rejected(self):
        self.write_record(valid_record())
        (self.run_dir / "write.log").write_text("", encoding="utf-8")
        status, output = self.validate()
        self.assertEqual(status, 1)
        self.assertIn("empty raw log write.log", output)

    def test_failed_verification_is_rejected(self):
        record = valid_record()
        record["verify_returncode"] = 1
        self.write_record(record)
        status, output = self.validate()
        self.assertEqual(status, 1)
        self.assertIn("verification worker exited with 1", output)

    def test_tampered_crash_image_is_rejected(self):
        self.write_record(valid_record())
        (self.run_dir / "crash-image" / "state.db").write_bytes(b"frozen-databasE")
        status, output = self.validate()
        self.assertEqual(status, 1)
        self.assertIn("crash image hash mismatch: state.db", output)

    def test_missing_crash_image_is_rejected(self):
        self.write_record(valid_record())
        (self.run_dir / "crash-image" / "state.db").unlink()
        status, output = self.validate()
        self.assertEqual(status, 1)
        self.assertIn("crash image", output)

    def test_old_record_without_frozen_image_is_rejected(self):
        record = valid_record()
        record["record_schema_version"] = 1
        self.write_record(record)
        status, output = self.validate()
        self.assertEqual(status, 1)
        self.assertIn("record_schema_version 2", output)

    def test_tmpfs_requires_negative_control_label(self):
        record = valid_record()
        record["filesystem"] = "tmpfs"
        self.write_record(record)
        status, output = self.validate()
        self.assertEqual(status, 1)
        self.assertIn("tmpfs cannot support durable-storage claims", output)

    def test_labeled_tmpfs_negative_control_is_valid(self):
        record = valid_record()
        record["filesystem"] = "tmpfs"
        record["note"] = "tmpfs negative control; no durable-storage claim"
        self.write_record(record)
        status, output = self.validate()
        self.assertEqual(status, 0, output)

    def test_consistent_seeded_defect_result_is_valid(self):
        path = self.root / "seeded.json"
        path.write_text(json.dumps(valid_seeded_result()), encoding="utf-8")
        self.assertEqual(validate_runs.validate_seeded_defects(path), [])

    def test_contradictory_seeded_control_is_rejected(self):
        result = valid_seeded_result()
        result["mutations"][3]["control_passed"] = False
        path = self.root / "seeded.json"
        path.write_text(json.dumps(result), encoding="utf-8")
        errors = validate_runs.validate_seeded_defects(path)
        self.assertTrue(any("control_passed contradicts observed control" in error for error in errors))

    def test_seeded_summary_mismatch_is_rejected(self):
        result = valid_seeded_result()
        result["summary"]["valid_detections"] = 6
        path = self.root / "seeded.json"
        path.write_text(json.dumps(result), encoding="utf-8")
        errors = validate_runs.validate_seeded_defects(path)
        self.assertTrue(any("summary does not match" in error for error in errors))

    def test_stale_s4_pass_flag_is_rejected(self):
        result = valid_seeded_result()
        control = result["mutations"][3]["observed_result"]["control"]
        control["passed"] = False
        control["evidence"] = {
            "manifest_versions": [3, 4],
            "recovered_flush_watermark": 3,
            "expected_flush_watermark": 3,
            "state_oracle": {"l1_pass": True, "l2_pass": True, "l3_pass": True},
        }
        result["mutations"][3]["control_passed"] = False
        result["mutations"][3]["status"] = "NOT_EVALUATED"
        result["mutations"][3]["detected"] = False
        result["mutations"][3]["mutant_failed"] = True
        result["summary"]["valid_detections"] = 6
        result["summary"]["detected"] = 6
        result["summary"]["not_evaluated"] = 3
        path = self.root / "seeded.json"
        path.write_text(json.dumps(result), encoding="utf-8")
        errors = validate_runs.validate_seeded_defects(path)
        self.assertTrue(any("S4: control passed flag contradicts its evidence" in error for error in errors))

    def test_non_detected_seeded_record_cannot_claim_detection(self):
        result = valid_seeded_result()
        result["mutations"][0]["detected"] = True
        path = self.root / "seeded.json"
        path.write_text(json.dumps(result), encoding="utf-8")
        errors = validate_runs.validate_seeded_defects(path)
        self.assertTrue(any("non-detected status has detected=true" in error for error in errors))

    def test_s2_detection_requires_real_dirty_page_loss_evidence(self):
        result = valid_seeded_result()
        record = result["mutations"][1]
        record.update({"status": "DETECTED", "detected": True,
                       "control_passed": True, "mutant_failed": True,
                       "first_failing_invariant": "lost_acknowledged_write",
                       "expected_first_failing_invariant": "lost_acknowledged_write"})
        record["f2_dirty_page_loss"] = {"results": {
            "control": {"record": {"l3_pass": True, "mutation": {"details": {
                "model": "append_only_wal_volatile_dirty_page_loss"}}}},
            "mutant": {"record": {"l3_pass": False,
                "first_failing_invariant": "lost_acknowledged_write",
                "mutation": {"details": {"model": "append_only_wal_volatile_dirty_page_loss",
                                          "discarded_bytes": 9}}}},
        }}
        result["summary"].update({"valid_detections": 8, "detected": 8,
                                  "not_evaluated": 1, "status": "PARTIAL"})
        path = self.root / "seeded.json"
        path.write_text(json.dumps(result), encoding="utf-8")
        self.assertEqual(validate_runs.validate_seeded_defects(path), [])
        record["f2_dirty_page_loss"]["results"]["mutant"]["record"]["mutation"]["details"]["discarded_bytes"] = 0
        path.write_text(json.dumps(result), encoding="utf-8")
        errors = validate_runs.validate_seeded_defects(path)
        self.assertTrue(any("S2: F2 evidence contradicts" in error for error in errors))


if __name__ == "__main__":
    unittest.main()
