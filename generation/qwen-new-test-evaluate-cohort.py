#!/usr/bin/env python3
import importlib.util
import json
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
SPEC = importlib.util.spec_from_file_location(
    "qwen_new_evaluate_cohort", ROOT / "generation" / "qwen-new-evaluate-cohort.py")
evaluation = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(evaluation)


class WorkloadTests(unittest.TestCase):
    def test_general_workload_places_all_mutations_before_flush(self):
        with tempfile.TemporaryDirectory() as temporary:
            paths = evaluation.write_workloads(Path(temporary))
            ops = json.loads(paths["general"].read_text(encoding="utf-8"))["ops"]
            flush_index = next(index for index, op in enumerate(ops) if op["op"] == "flush")
            self.assertFalse(any(op["op"] in ("put", "delete") for op in ops[flush_index + 1:]))
            mutations = [op for op in ops if op["op"] in ("put", "delete")]
            self.assertEqual(mutations[-1]["sync"], 0)

    def test_factorial_workload_has_two_flushes_and_unacknowledged_tail(self):
        with tempfile.TemporaryDirectory() as temporary:
            paths = evaluation.write_workloads(Path(temporary))
            ops = json.loads(paths["factorial"].read_text(encoding="utf-8"))["ops"]
            self.assertEqual(sum(op["op"] == "flush" for op in ops), 2)
            mutations = [op for op in ops if op["op"] in ("put", "delete")]
            self.assertEqual([op["sync"] for op in mutations], [1, 1, 0])

    def test_wmp_design_has_all_eight_cells(self):
        self.assertEqual(tuple(evaluation.WMP_CELLS),
                         ("000", "100", "010", "001", "110", "101", "011", "111"))
        self.assertEqual(evaluation.WMP_CELLS["111"], "F1+F6+F7")

    def test_manifest_workload_has_two_nonempty_flushes(self):
        with tempfile.TemporaryDirectory() as temporary:
            paths = evaluation.write_workloads(Path(temporary))
            ops = json.loads(paths["two-flushes"].read_text(encoding="utf-8"))["ops"]
            self.assertEqual(sum(op["op"] == "flush" for op in ops), 2)
            self.assertEqual(sum(op["op"] == "put" for op in ops), 2)


class SpecShardTests(unittest.TestCase):
    def test_filter_keeps_only_the_requested_spec_directory(self):
        records = [
            ROOT / "model" / directory / "seed-11" / "generation-record.json"
            for directory in ("B-complete", "qwen-new-spec-pseudocode", "qwen-new-spec-formal")
        ]
        self.assertEqual(evaluation.filter_records_by_spec(records, None), records)
        self.assertEqual(
            evaluation.filter_records_by_spec(records, "qwen-new-spec-formal.md"),
            [records[2]])
        self.assertEqual(evaluation.filter_records_by_spec(records, "B-complete.md"),
                         [records[0]])


class AuditTests(unittest.TestCase):
    def test_f5_patterns_require_synced_source_and_existing_destination(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            source = root / "db" / "flush.sst.tmp"
            destination = root / "db" / "flush.sst"
            source.parent.mkdir()
            destination.write_bytes(b"sst")
            trace = root / "trace.log"
            trace.write_text(
                f"write\tbytes:10,offset:0\t{source}\n"
                f"fsync-file\t{source}\tsize:10\n"
                f"rename\t{source}\t{destination}\n", encoding="utf-8")
            self.assertEqual(evaluation.synced_rename_patterns(trace, root / "db"),
                             [(str(source), str(destination))])

    def test_f5_pattern_audit_substitutes_output_directory(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            audit = root / "qwen-new-f5-patterns.json"
            audit.write_text(json.dumps({
                "source": "{out}/db/flush.sst.tmp",
                "destination": "{out}/db/flush.sst",
            }), encoding="utf-8")
            out = root / "F5-run"
            self.assertEqual(evaluation.load_f5_patterns(audit, out),
                             (str(out / "db" / "flush.sst.tmp"),
                              str(out / "db" / "flush.sst")))

    def test_role_and_manifest_injection_failures_are_inapplicable(self):
        self.assertEqual(evaluation.error_status("F6 requires two audited MANIFEST roles"),
                         "INAPPLICABLE")
        self.assertEqual(evaluation.error_status("syscall trace does not identify one WAL file"),
                         "INAPPLICABLE")
        self.assertEqual(evaluation.error_status("worker exited with 1"), "EVALUATION_ERROR")


class RoleDiscoveryTests(unittest.TestCase):
    def test_failed_functional_discovery_still_audits_observed_layout(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            sample = root / "model" / "B-complete" / "seed-11"
            sample.mkdir(parents=True)
            source = sample / "qwen-new-attempt.cpp"
            source.write_text('open("wal.log"); open("MANIFEST_A");', encoding="utf-8")
            record_path = sample / "generation-record.json"
            record = {"attempts": [{"returncode": 0, "source": source.name}]}
            record_path.write_text(json.dumps(record), encoding="utf-8")
            impl_out = root / "out"

            def failed_discovery(command, log_path, timeout=240):
                db = log_path.parent / "db"
                db.mkdir()
                (db / "wal.log").write_bytes(b"wal")
                (db / "MANIFEST_A").write_bytes(b"manifest")
                (log_path.parent / "syscall-trace.log").write_text(
                    f"write\tbytes:3,offset:0\t{db / 'wal.log'}\n", encoding="utf-8")
                log_path.write_text("RuntimeError: write worker failed with 1\n",
                                    encoding="utf-8")
                return subprocess.CompletedProcess(command, 1)

            with mock.patch.object(evaluation, "run_command", side_effect=failed_discovery):
                role_map, issue = evaluation.discover_role_map(
                    record_path, record, root / "libtidekv.so", root / "workload.json",
                    impl_out, root / "fault_shim.so", "B-complete.md", "ext4", "rw")
            self.assertIsNotNone(role_map, issue)
            self.assertEqual(issue["returncode"], 1)
            self.assertEqual(issue["role_audit"], "succeeded")
            roles = json.loads(role_map.read_text(encoding="utf-8"))
            self.assertEqual(roles["wal"], ["wal.log"])
            self.assertEqual(roles["manifest"], ["MANIFEST_A"])
            self.assertEqual(roles["audit"]["method"], "source_validated_syscall_layout")


class HarnessCommandTests(unittest.TestCase):
    def test_command_records_bounded_worker_timeout(self):
        command = evaluation.harness_command(
            Path("libtidekv.so"), Path("workload.json"), "F1", Path("out"),
            Path("fault_shim.so"), {}, "B-complete.md", "ext4", "rw")
        index = command.index("--worker-timeout")
        self.assertEqual(command[index + 1], str(evaluation.WORKER_TIMEOUT_SECONDS))


class TimeoutClassificationTests(unittest.TestCase):
    def evaluate_timeout(self, run_command, repeats=5):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            with mock.patch.object(evaluation, "run_command", side_effect=run_command):
                result = evaluation.evaluate_fault(
                    "F1", root / "libtidekv.so", root / "workload.json", root / "out",
                    root / "fault_shim.so", {}, "B-complete.md", "ext4", "rw",
                    None, None, repeats)
            return root, result

    def test_worker_timeout_is_an_evaluated_failure_with_evidence(self):
        def timeout_run(command, log_path, timeout=240):
            log_path.parent.mkdir(parents=True, exist_ok=True)
            log_path.write_text(
                "Traceback (most recent call last):\nsubprocess.TimeoutExpired\n",
                encoding="utf-8")
            (log_path.parent / "write.log").write_text(
                "[]\n" + json.dumps({
                    "event": "worker_timeout",
                    "timeout_seconds": evaluation.WORKER_TIMEOUT_SECONDS,
                }) + "\n", encoding="utf-8")
            (log_path.parent / "db").mkdir()
            (log_path.parent / "db" / "partial.wal").write_bytes(b"partial")
            return subprocess.CompletedProcess(command, 1)

        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            with mock.patch.object(evaluation, "run_command", side_effect=timeout_run):
                result = evaluation.evaluate_fault(
                    "F1", root / "libtidekv.so", root / "workload.json", root / "out",
                    root / "fault_shim.so", {}, "B-complete.md", "ext4", "rw",
                    None, None, 5)
            self.assertEqual(result["status"], "EVALUATED")
            self.assertEqual(result["evaluated_n"], 5)
            self.assertEqual(result["pass_n"], 0)
            self.assertIs(result["any_pass"], False)
            self.assertIs(result["strict_pass"], False)
            for run in result["runs"]:
                self.assertEqual(run["status"], "EVALUATED")
                self.assertEqual(run["first_failing_invariant"], "worker_timeout")
                self.assertFalse(run["l1_pass"])
                self.assertFalse(run["l2_pass"])
                self.assertFalse(run["l3_pass"])
                evidence = Path(run["evidence_directory"])
                self.assertTrue((evidence / "write.log").is_file())
                self.assertEqual((evidence / "db" / "partial.wal").read_bytes(), b"partial")
            self.assertFalse((root / "out" / "evidence" / "F1" / "repeat-05").exists())

    def test_worker_exit_is_an_evaluated_implementation_failure(self):
        for returncode, stage in ((-6, "worker_signal"), (1, "functional_worker")):
            with self.subTest(returncode=returncode):
                def failed_run(command, log_path, timeout=240):
                    log_path.parent.mkdir(parents=True, exist_ok=True)
                    log_path.write_text(
                        f"RuntimeError: write worker failed with {returncode}\n",
                        encoding="utf-8")
                    (log_path.parent / "write.log").write_text(json.dumps({
                        "event": "worker_exit", "returncode": returncode,
                    }) + "\n", encoding="utf-8")
                    return subprocess.CompletedProcess(command, 1)

                _, result = self.evaluate_timeout(failed_run)
                self.assertEqual(result["status"], "EVALUATED")
                self.assertEqual(result["evaluated_n"], 5)
                self.assertEqual(result["pass_n"], 0)
                self.assertIs(result["strict_pass"], False)
                for run in result["runs"]:
                    self.assertEqual(run["first_failing_invariant"], stage)
                    self.assertEqual(run["worker_returncode"], returncode)

    def test_outer_harness_timeout_remains_an_evaluation_error(self):
        def harness_timeout(command, log_path, timeout=240):
            raise subprocess.TimeoutExpired(command, timeout)

        _, result = self.evaluate_timeout(harness_timeout)
        self.assertEqual(result["status"], "EVALUATION_ERROR")
        self.assertEqual(result["evaluated_n"], 0)
        self.assertIs(result["strict_pass"], False)
        self.assertTrue(all(run["status"] == "EVALUATION_ERROR" for run in result["runs"]))

    def test_repeat_does_not_reuse_stale_records_or_timeout_logs(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            run_dir = root / "out" / "F1-run"
            run_dir.mkdir(parents=True)
            (run_dir / "run-record.json").write_text("{}", encoding="utf-8")
            (run_dir / "write.log").write_text(json.dumps({
                "event": "worker_timeout",
                "timeout_seconds": evaluation.WORKER_TIMEOUT_SECONDS,
            }) + "\n", encoding="utf-8")

            def failed_run(command, log_path, timeout=240):
                self.assertFalse((log_path.parent / "run-record.json").exists())
                self.assertFalse((log_path.parent / "write.log").exists())
                log_path.write_text("worker exited with 1\n", encoding="utf-8")
                return subprocess.CompletedProcess(command, 1)

            with mock.patch.object(evaluation, "run_command", side_effect=failed_run):
                result = evaluation.evaluate_fault(
                    "F1", root / "libtidekv.so", root / "workload.json", root / "out",
                    root / "fault_shim.so", {}, "B-complete.md", "ext4", "rw",
                    None, None, 5)
        self.assertEqual(result["status"], "EVALUATION_ERROR")
        self.assertEqual(result["evaluated_n"], 0)


class AggregateTests(unittest.TestCase):
    def test_aggregate_uses_evaluated_implementations_as_denominator(self):
        implementations = [{
            "model": "m", "spec": "B-complete.md",
            "faults": [
                {"fault": "F1", "status": "EVALUATED", "strict_pass": True, "any_pass": True},
                {"fault": "F1", "status": "EVALUATED", "strict_pass": False, "any_pass": True},
                {"fault": "F1", "status": "INAPPLICABLE", "strict_pass": False, "any_pass": False},
                {"fault": "F1", "status": "EVALUATION_ERROR", "strict_pass": False, "any_pass": False},
            ],
        }]
        rows = evaluation.aggregate(implementations)
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["spec"], "B-complete.md")
        self.assertEqual(rows[0]["nominal_implementations"], 4)
        self.assertEqual(rows[0]["evaluated_implementations"], 2)
        self.assertEqual(rows[0]["strict_pass_rate"], 0.5)
        self.assertEqual(rows[0]["any_pass_n"], 2)

    def test_aggregate_keeps_specifications_separate(self):
        implementations = [
            {"model": "m", "spec": spec,
             "faults": [{"fault": "F1", "status": "EVALUATED",
                         "strict_pass": True, "any_pass": True}]}
            for spec in ("B-complete.md", "qwen-new-spec-formal.md")
        ]
        rows = evaluation.aggregate(implementations)
        self.assertEqual(len(rows), 2)
        self.assertEqual({row["spec"] for row in rows},
                         {"B-complete.md", "qwen-new-spec-formal.md"})

    def test_no_loadable_units_remain_in_generated_denominator(self):
        implementations = [{
            "model": "m", "spec": "B-complete.md", "status": "NO_LOADABLE_LIBRARY",
            "implementation_sha256": "empty-shell", "faults": [],
        }, {
            "model": "m", "spec": "B-complete.md", "status": "COMPLETE",
            "implementation_sha256": "real-library",
            "faults": [{"fault": "F1", "status": "EVALUATED",
                        "strict_pass": True, "any_pass": True}],
        }]
        row = evaluation.aggregate(implementations)[0]
        self.assertEqual(row["generated_implementations"], 2)
        self.assertEqual(row["no_loadable_implementations"], 1)
        self.assertEqual(row["nominal_implementations"], 1)
        self.assertEqual(evaluation.effective_implementation_counts(implementations),
                         {"m|reasoning=None|spec=B-complete.md": 1})


class LibraryTests(unittest.TestCase):
    def test_library_selection_ignores_failed_builds(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            failed = root / "failed.so"
            passed = root / "passed.so"
            failed.write_bytes(b"failed")
            passed.write_bytes(b"passed")
            record = {"attempts": [
                {"returncode": 0, "library": passed.name},
                {"returncode": 1, "library": failed.name},
            ]}
            record_path = root / "generation-record.json"
            self.assertEqual(evaluation.library_for_record(record_path, record), passed)

    def test_missing_library_is_not_loadable(self):
        with tempfile.TemporaryDirectory() as temporary:
            missing = Path(temporary) / "missing.so"
            self.assertIn("library load failed", evaluation.loadability_error(missing))


if __name__ == "__main__":
    unittest.main()
