import base64
import ctypes
import json
import os
import struct
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import run
import smoke_reference
import worker


class FakeLibrary:
    def __init__(self):
        self.flushes = 0

    def tidekv_flush(self, db):
        self.flushes += 1
        return 0

    def tidekv_strerror(self, status):
        return str(status)

    def tidekv_scan(self, db, lower, lower_len, upper, upper_len, iter_out):
        iter_out._obj.value = 1
        return 0

    def tidekv_iter_next(self, iter_handle, key_out, key_len_out, value_out, value_len_out):
        return 2

    def tidekv_iter_destroy(self, iter_handle):
        pass


class InconsistentGetLibrary(FakeLibrary):
    def __init__(self):
        super().__init__()
        self.calls = 0
        self.buffer = None

    def tidekv_get(self, db, key, key_len, value_out, value_len_out):
        self.calls += 1
        value = b"1" if self.calls == 1 else b"2"
        self.buffer = ctypes.create_string_buffer(value)
        value_out._obj.value = ctypes.addressof(self.buffer)
        value_len_out._obj.value = len(value)
        return 0

    def tidekv_free(self, ptr):
        pass


def b64(value):
    return base64.b64encode(value).decode()


def manifest_bytes(version):
    name = b"flush-1.sst"
    payload = struct.pack("<I", len(name)) + name
    header = b"TIDEMF1\0" + struct.pack("<QQQII", version, 1, 1, 1, len(payload))
    header += struct.pack("<II", smoke_reference.crc32c(header), 0)
    trailer = b"TIDEMFE1"
    trailer += struct.pack("<I", smoke_reference.crc32c(header[:44] + payload + b"\0" * 4))
    trailer += b"\0" * 4
    return header + payload + trailer


class ManifestSelectionTests(unittest.TestCase):
    def test_newest_valid_manifest_uses_encoded_version(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "MANIFEST.A").write_bytes(manifest_bytes(2))
            (root / "MANIFEST.B").write_bytes(manifest_bytes(1))
            invalid = bytearray(manifest_bytes(3))
            invalid[-1] ^= 0xFF
            (root / "MANIFEST.C").write_bytes(invalid)
            for path in root.iterdir():
                os.utime(path, ns=(1_700_000_000_000_000_000,) * 2)
            versions = smoke_reference.valid_manifest_versions(root)
            self.assertEqual(sorted(version for version, _ in versions), [1, 2])
            self.assertEqual(max(versions)[1].name, "MANIFEST.A")


class CombinationFaultTests(unittest.TestCase):
    def test_file_faults_can_be_composed(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "wal.log").write_bytes(b"0123456789")
            (root / "MANIFEST.A").write_bytes(b"slot-a")
            (root / "MANIFEST.B").write_bytes(b"slot-b")
            originals = {"MANIFEST.A": b"slot-a", "MANIFEST.B": b"slot-b"}
            mutation = run.apply_fault(root, {"id": "F1+F6", "drop_bytes": 3})
            self.assertEqual(mutation["id"], "F1+F6")
            self.assertEqual([item["id"] for item in mutation["details"]["components"]], ["F1", "F6"])
            self.assertEqual((root / "wal.log").stat().st_size, 7)
            manifest_mutation = mutation["details"]["components"][1]
            target = Path(manifest_mutation["details"]["file"])
            expected_manifest = bytearray(originals[target.name])
            self.assertEqual(manifest_mutation["details"]["old_byte"], expected_manifest[-1])
            expected_manifest[-1] ^= 0xFF
            self.assertEqual(manifest_mutation["details"]["new_byte"], expected_manifest[-1])
            self.assertEqual(target.read_bytes(), bytes(expected_manifest))
            self.assertEqual(run.fault_classes(run.fault_components("F1+F6+F7")),
                             ["data", "metadata", "ordering"])

    def test_f5_cannot_be_silently_composed(self):
        self.assertEqual(run.fault_components("FUNCTIONAL"), [])
        self.assertEqual(run.fault_components("F1+F7"), ["F1", "F7"])

    def test_syscall_trace_binds_roles_without_filenames(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            db = root / "db"
            db.mkdir()
            for name, data in (("data.bin", b"wal"), ("meta-0", b"m0"),
                               ("meta-1", b"m1"), ("table-1", b"sst")):
                (db / name).write_bytes(data)
            trace = root / "trace.log"
            trace.write_text(
                f"open\t{db / 'data.bin'}\tflags:0x2\n"
                f"write\tbytes:3,offset:0\t{db / 'data.bin'}\n"
                f"write\tbytes:3,offset:3\t{db / 'data.bin'}\n"
                f"fsync-file\t{db / 'data.bin'}\tsize:6\n"
                f"open\t{db / 'meta-0'}\tflags:0x2\n"
                f"write\tbytes:2,offset:0\t{db / 'meta-0'}\n"
                f"fsync-file\t{db / 'meta-0'}\tsize:2\n"
                f"open\t{db / 'meta-1'}\tflags:0x2\n"
                f"write\tbytes:2,offset:0\t{db / 'meta-1'}\n"
                f"fsync-file\t{db / 'meta-1'}\tsize:2\n"
                f"open\t{db / 'table-1.tmp'}\tflags:0x2\n"
                f"write\tbytes:3,offset:0\t{db / 'table-1.tmp'}\n"
                f"fsync-file\t{db / 'table-1.tmp'}\tsize:3\n"
                f"rename\t{db / 'table-1.tmp'}\t{db / 'table-1'}\n",
                encoding="utf-8")
            roles, audit = run.bind_file_roles(db, trace)
            self.assertTrue(audit["audited"])
            self.assertEqual(roles["wal"], ["data.bin"])
            self.assertEqual(set(roles["manifest"]), {"meta-0", "meta-1"})
            self.assertEqual(roles["sst"], ["table-1"])

    def test_ambiguous_syscall_roles_require_explicit_map(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            db = root / "db"
            db.mkdir()
            trace = root / "trace.log"
            lines = []
            for name in ("one", "two"):
                (db / name).write_bytes(b"x")
                lines.extend([f"write\tbytes:1,offset:0\t{db / name}",
                              f"fsync-file\t{db / name}\tsize:1"])
            trace.write_text("\n".join(lines) + "\n", encoding="utf-8")
            with self.assertRaisesRegex(RuntimeError, "does not identify one WAL"):
                run.bind_file_roles(db, trace)

    def test_explicit_segmented_wal_map_targets_newest_segment(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "wal-1.log").write_bytes(b"old-synced")
            (root / "wal-2.log").write_bytes(b"active-tail")
            role_map = {
                "wal": ["wal-2.log", "wal-1.log"], "manifest": [], "sst": [],
                "audit": {"method": "source_validated_syscall_layout"},
            }
            roles, audit = run.bind_file_roles(root, role_map=role_map)
            self.assertEqual(roles["wal"], ["wal-2.log", "wal-1.log"])
            self.assertEqual(audit["method"], "source_validated_syscall_layout")
            run.apply_fault(root, {"id": "F1", "drop_bytes": 3},
                            roles=roles, role_audit=audit)
            self.assertEqual((root / "wal-1.log").read_bytes(), b"old-synced")
            self.assertEqual((root / "wal-2.log").read_bytes(), b"active-t")

    def test_f2_discards_only_unsynced_append_tail(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            wal = root / "opaque-wal"
            wal.write_bytes(b"0123456789")
            trace = root / "trace.log"
            trace.write_text(
                f"write\tbytes:4,offset:0\t{wal}\n"
                f"fsync-file\t{wal}\tsize:4\n"
                f"write\tbytes:6,offset:4\t{wal}\n", encoding="utf-8")
            roles = {"wal": ["opaque-wal"], "manifest": [], "sst": []}
            audit = {"method": "explicit_role_map", "audited": True, "roles": roles}
            mutation = run.apply_fault(root, {"id": "F2"}, roles=roles,
                                       role_audit=audit, trace_path=trace)
            self.assertEqual(wal.read_bytes(), b"0123")
            self.assertEqual(mutation["details"]["discarded_bytes"], 6)
            self.assertEqual(mutation["details"]["model"], "append_only_wal_volatile_dirty_page_loss")

    def test_f2_without_file_sync_discards_all_volatile_bytes(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            wal = root / "opaque-wal"
            wal.write_bytes(b"volatile")
            trace = root / "trace.log"
            trace.write_text(f"write\tbytes:8,offset:0\t{wal}\n", encoding="utf-8")
            roles = {"wal": ["opaque-wal"], "manifest": [], "sst": []}
            run.apply_fault(root, {"id": "F2"}, roles=roles,
                            role_audit={"audited": True}, trace_path=trace)
            self.assertEqual(wal.read_bytes(), b"")


class OracleTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.workload = Path(self.tmp.name) / "workload.json"
        self.ops = [
            {"op": "put", "key": b64(b"a"), "value": b64(b"1")},
            {"op": "get", "key": b64(b"a")},
            {"op": "put", "key": b64(b"b"), "value": b64(b"2")},
            {"op": "delete", "key": b64(b"a")},
            {"op": "scan", "lower": "", "upper": ""},
        ]
        self.workload.write_text(json.dumps({"ops": self.ops}), encoding="utf-8")
        self.diag = {
            "available": True, "last_seqno": 3, "next_seqno": 4, "flush_watermark": 0,
            "entries": [{"key": b64(b"b"), "seqno": 2}],
            "records": [
                {"seqno": 1, "key": b64(b"a"), "value": b64(b"1")},
                {"seqno": 2, "key": b64(b"b"), "value": b64(b"2")},
                {"seqno": 3, "key": b64(b"a"), "value": None},
            ],
            "counters": {"wal_bytes": 0, "flush_count": 0, "manifest_version": 1,
                         "recovered_records": 3, "truncated_bytes": 0,
                         "bloom_filter_false_positives": 0},
        }
        self.observed = {
            b64(b"b"): b64(b"2"), "get:" + b64(b"a"): None,
            "scan::": [["62", b64(b"2")]],
        }

    def tearDown(self):
        self.tmp.cleanup()

    def evaluate(self, observed=None, diag=None, crash=False):
        maps, acknowledged, queries = run.expected_observations(self.workload, crash=crash)
        return run.oracle(observed or self.observed, diag or self.diag,
                          maps, acknowledged, queries)

    def test_flush_does_not_require_key(self):
        lib = FakeLibrary()
        worker.apply_ops(lib, object(), [{"op": "flush"}])
        self.assertEqual(lib.flushes, 1)

    def test_scan_does_not_require_key(self):
        observed = worker.verify(FakeLibrary(), object(), [{"op": "scan", "lower": "", "upper": ""}])
        self.assertEqual(observed["scan::"], [])

    def test_scan_expectation_decodes_base64_values(self):
        op = {"op": "scan", "lower": b64(b"a"), "upper": b64(b"z")}
        state = {b64(b"b"): b64(b"2"), b64(b"a"): b64(b"1")}
        self.assertEqual(worker.query_expectation(op, state),
                         [["61", b64(b"1")], ["62", b64(b"2")]])

    def test_repeated_get_disagreement_is_rejected(self):
        ops = [{"op": "get", "key": b64(b"a")}, {"op": "get", "key": b64(b"a")}]
        with self.assertRaisesRegex(RuntimeError, "inconsistent repeated observation"):
            worker.verify(InconsistentGetLibrary(), object(), ops)

    def test_missing_required_counters_are_malformed(self):
        diag = json.loads(json.dumps(self.diag))
        del diag["counters"]["wal_bytes"]
        result = self.evaluate(diag=diag)
        self.assertFalse(result[1])
        self.assertEqual(result[3], "diagnostics_malformed")

    def test_entries_must_match_visible_state(self):
        diag = json.loads(json.dumps(self.diag))
        diag["entries"] = []
        result = self.evaluate(diag=diag)
        self.assertTrue(result[0])
        self.assertFalse(result[1])
        self.assertEqual(result[3], "diagnostics_entry_mismatch")

    def test_watermark_cannot_exceed_recovered_records(self):
        diag = json.loads(json.dumps(self.diag))
        diag["flush_watermark"] = 99
        diag["last_seqno"] = 99
        diag["next_seqno"] = 100
        result = self.evaluate(diag=diag)
        self.assertFalse(result[1])
        self.assertEqual(result[3], "sequence_number_invariant")

    def test_unacknowledged_suffix_requires_successive_prefixes(self):
        ops = [
            {"op": "put", "key": b64(b"base"), "value": b64(b"0"), "sync": 1},
            {"op": "put", "key": b64(b"a"), "value": b64(b"1"), "sync": 0},
            {"op": "put", "key": b64(b"b"), "value": b64(b"2"), "sync": 0},
        ]
        self.workload.write_text(json.dumps({"ops": ops}), encoding="utf-8")
        maps, acknowledged, queries = run.expected_observations(self.workload, crash=True)
        only_b = {b64(b"b"): b64(b"2"), "scan::": [["62", b64(b"2")]]}
        only_a = {b64(b"base"): b64(b"0"), b64(b"a"): b64(b"1"),
                  "scan::": [["62617365", b64(b"0")], ["61", b64(b"1")]]}
        self.assertFalse(run.oracle(only_b, {"available": False}, maps,
                                    acknowledged, queries)[0])
        self.assertTrue(run.oracle(only_a, {"available": False}, maps,
                                   acknowledged, queries)[0])

    def test_complete_functional_pass(self):
        self.assertEqual(self.evaluate()[:3], (True, True, True))

    def test_query_mismatch_fails_l1(self):
        observed = dict(self.observed)
        observed["scan::"] = []
        result = self.evaluate(observed=observed)
        self.assertFalse(result[0])
        self.assertEqual(result[3], "query_result")

    def test_missing_diagnostics_are_not_a_pass(self):
        result = self.evaluate(diag={"available": False})
        self.assertTrue(result[0])
        self.assertFalse(result[1])
        self.assertFalse(result[2])
        self.assertFalse(result[4]["l2_evaluated"])

    def test_malformed_diagnostics_are_not_a_pass(self):
        result = self.evaluate(diag={"available": True, "records": "invalid"})
        self.assertTrue(result[0])
        self.assertFalse(result[1])
        self.assertEqual(result[3], "diagnostics_malformed")

    def test_acknowledged_record_content_mismatch_fails_l3(self):
        diag = json.loads(json.dumps(self.diag))
        diag["records"][0]["value"] = b64(b"wrong")
        result = self.evaluate(diag=diag)
        self.assertTrue(result[1])
        self.assertFalse(result[2])
        self.assertIn(1, result[4]["acknowledged_content_mismatch_seqnos"])

    def test_duplicate_sequence_number_fails_l2(self):
        diag = json.loads(json.dumps(self.diag))
        diag["records"][1]["seqno"] = 1
        result = self.evaluate(diag=diag)
        self.assertTrue(result[0])
        self.assertFalse(result[1])
        self.assertEqual(result[3], "sequence_number_invariant")

    def test_lost_acknowledged_record_fails_l3(self):
        diag = json.loads(json.dumps(self.diag))
        diag["records"] = diag["records"][1:]
        result = self.evaluate(diag=diag)
        self.assertTrue(result[1])
        self.assertFalse(result[2])
        self.assertEqual(result[3], "lost_acknowledged_write")

    def test_directory_sync_ordering_violation_fails_l3(self):
        ordering = {"evaluated": True, "pass": False, "publications": 1,
                    "violations": [{"rename": "x.sst"}]}
        maps, acknowledged, queries = run.expected_observations(self.workload)
        result = run.oracle(self.observed, self.diag, maps, acknowledged, queries, ordering)
        self.assertTrue(result[1])
        self.assertFalse(result[2])
        self.assertEqual(result[3], "directory_sync_ordering")

    def ordering(self, content):
        trace = Path(self.tmp.name) / "trace.log"
        trace.write_text(content, encoding="utf-8")
        roles = {"sst": ["table-0"], "manifest": ["meta-a", "meta-b"]}
        return run.syscall_ordering(trace, roles, Path(self.tmp.name))

    def test_syscall_trace_accepts_barrier_between_rename_and_manifest(self):
        result = self.ordering("rename\ttable-0.tmp\ttable-0\n"
                               "fsync-dir\t.\t\n"
                               "fsync-file\tmeta-a\tsize:10\n")
        self.assertTrue(result["evaluated"])
        self.assertTrue(result["pass"])

    def test_syscall_trace_rejects_missing_directory_barrier(self):
        result = self.ordering("rename\ttable-0.tmp\ttable-0\n"
                               "fsync-file\tmeta-a\tsize:10\n")
        self.assertFalse(result["pass"])
        self.assertEqual(len(result["violations"]), 1)

    def test_fdatasync_directory_is_not_a_directory_fsync(self):
        result = self.ordering("rename\ttable-0.tmp\ttable-0\n"
                               "fdatasync-dir\t.\t\n"
                               "fsync-file\tmeta-a\tsize:10\n")
        self.assertTrue(result["evaluated"])
        self.assertFalse(result["pass"])

    def test_skipped_directory_sync_is_not_a_barrier(self):
        result = self.ordering("rename\ttable-0.tmp\ttable-0\n"
                               "skip-dir-fsync\tfsync\t.\n"
                               "fsync-file\tmeta-a\tsize:10\n")
        self.assertTrue(result["evaluated"])
        self.assertFalse(result["pass"])

    def test_ordering_ignores_filename_decoys(self):
        result = self.ordering("rename\tmanifest.sst.tmp\tmanifest.sst\n"
                               "fsync-file\tMANIFEST\tsize:10\n"
                               "rename\ttable-0.tmp\ttable-0\n"
                               "fsync-dir\t.\t\n"
                               "fsync-file\tmeta-b\tsize:10\n")
        self.assertTrue(result["pass"])
        self.assertEqual(result["publications"], 1)

    def test_unacknowledged_tail_may_disappear(self):
        self.ops.append({"op": "put", "key": b64(b"c"), "value": b64(b"3"), "sync": 0})
        self.workload.write_text(json.dumps({"ops": self.ops}), encoding="utf-8")
        diag = json.loads(json.dumps(self.diag))
        self.assertTrue(self.evaluate(crash=True, diag=diag)[0])
        observed = dict(self.observed)
        observed[b64(b"c")] = b64(b"3")
        observed["scan::"].append(["63", b64(b"3")])
        diag["records"].append({"seqno": 4, "key": b64(b"c"), "value": b64(b"3")})
        diag["entries"].append({"key": b64(b"c"), "seqno": 4})
        diag["last_seqno"] = 4
        diag["next_seqno"] = 5
        self.assertTrue(self.evaluate(observed=observed, diag=diag, crash=True)[0])


class WorkerTimeoutTests(unittest.TestCase):
    def test_configured_timeout_is_used_and_recorded(self):
        with tempfile.TemporaryDirectory() as temporary:
            log = Path(temporary) / "worker.log"
            with mock.patch.object(run.subprocess, "run", side_effect=run.subprocess.TimeoutExpired(
                    ["worker"], 15)) as child:
                with self.assertRaises(run.subprocess.TimeoutExpired):
                    run.run_worker("library", "db", "write", "workload", "output",
                                   log=log, timeout=15)
            self.assertEqual(child.call_args.kwargs["timeout"], 15)
            event = json.loads(log.read_text(encoding="utf-8").splitlines()[-1])
            self.assertEqual(event, {"event": "worker_timeout", "timeout_seconds": 15})


if __name__ == "__main__":
    unittest.main()
