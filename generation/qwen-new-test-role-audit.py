#!/usr/bin/env python3
import importlib.util
import json
from pathlib import Path
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[1]
SPEC = importlib.util.spec_from_file_location(
    "qwen_new_role_audit", ROOT / "generation" / "qwen-new-role-audit.py")
audit = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(audit)


class RoleAuditTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.root = Path(self.temporary.name)
        self.db = self.root / "db"
        self.db.mkdir()
        self.source = self.root / "qwen-new-attempt.cpp"
        self.trace = self.root / "trace.log"

    def tearDown(self):
        self.temporary.cleanup()

    def write_layout(self, source, files, trace):
        self.source.write_text(source, encoding="utf-8")
        for name in files:
            (self.db / name).write_bytes(b"x")
        self.trace.write_text(trace, encoding="utf-8")

    def test_source_and_trace_bind_roles_and_order_newest_manifest(self):
        self.write_layout(
            'open("wal.log"); open("wal.log.old"); open("MANIFEST_A"); '
            'open("MANIFEST_B"); rename("x.sst.tmp", "x.sst");',
            ["wal.log", "wal.log.old", "MANIFEST_A", "MANIFEST_B", "MANIFEST.tmp", "x.sst"],
            f"write\tbytes:1,offset:0\t{self.db / 'wal.log'}\n"
            f"write\tbytes:1,offset:0\t{self.db / 'MANIFEST_A'}\n"
            f"write\tbytes:1,offset:0\t{self.db / 'MANIFEST_B'}\n"
            f"rename\t{self.db / 'x.sst.tmp'}\t{self.db / 'x.sst'}\n")
        roles, evidence = audit.audit_roles(self.source, self.db, self.trace)
        self.assertEqual(roles["wal"], ["wal.log"])
        self.assertEqual(roles["manifest"], ["MANIFEST_B", "MANIFEST_A"])
        self.assertEqual(roles["sst"], ["x.sst"])
        self.assertTrue(evidence["audited"])
        self.assertIn("source_sha256", evidence)

    def test_numbered_wal_segments_require_observed_publication(self):
        self.write_layout(
            'fixed_name("wal-", id, ".log");',
            ["wal-1.log", "wal-2.log"],
            f"rename\t{self.db / 'wal-1.log.tmp'}\t{self.db / 'wal-1.log'}\n"
            f"fsync-file\t{self.db / 'wal-2.log'}\tsize:0\n"
            f"rename\t{self.db / 'wal-2.log.tmp'}\t{self.db / 'wal-2.log'}\n")
        roles, evidence = audit.audit_roles(self.source, self.db, self.trace)
        self.assertEqual(roles["wal"], ["wal-2.log", "wal-1.log"])
        self.assertIn("multiple WALs", evidence["rule"])

    def test_unpublished_numbered_wal_segments_fail_closed(self):
        self.write_layout('fixed_name("wal-", id, ".log");',
                          ["wal-1.log", "wal-2.log"], "")
        with self.assertRaisesRegex(ValueError, "2 WAL files"):
            audit.audit_roles(self.source, self.db, self.trace)

    def test_ambiguous_wal_layout_fails_closed(self):
        self.write_layout('open("wal.one"); open("wal.two");',
                          ["wal.one", "wal.two"], "")
        with self.assertRaisesRegex(ValueError, "2 WAL files"):
            audit.audit_roles(self.source, self.db, self.trace)

    def test_source_without_wal_literal_is_not_accepted(self):
        self.write_layout('open("opaque");', ["opaque"], "")
        with self.assertRaisesRegex(ValueError, "0 WAL files"):
            audit.audit_roles(self.source, self.db, self.trace)

    def test_dynamic_wal_name_matches_observed_file(self):
        self.write_layout('sprintf(path, "wal_%06llu.log", id);', ["wal_000001.log"], "")
        roles, _ = audit.audit_roles(self.source, self.db, self.trace)
        self.assertEqual(roles["wal"], ["wal_000001.log"])

    def test_separated_wal_prefix_and_suffix_match_observed_file(self):
        self.write_layout('fixed_name("wal-", id, ".log");', ["wal-000001.log"], "")
        roles, _ = audit.audit_roles(self.source, self.db, self.trace)
        self.assertEqual(roles["wal"], ["wal-000001.log"])


if __name__ == "__main__":
    unittest.main()
