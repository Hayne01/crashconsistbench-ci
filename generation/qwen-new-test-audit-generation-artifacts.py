import hashlib
import importlib.util
import json
from pathlib import Path
import tempfile
import unittest
from unittest import mock
import zipfile


MODULE_PATH = Path(__file__).with_name("qwen-new-audit-generation-artifacts.py")
SPEC = importlib.util.spec_from_file_location("qwen_new_artifact_audit", MODULE_PATH)
AUDIT = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(AUDIT)
GENERATOR = Path(__file__).with_name("qwen-new-generate-openai.py")


class ArtifactAuditTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.root = Path(self.temporary.name)
        self.runs = self.root / "runs"
        self.spec_root = self.root / "spec"
        self.spec_root.mkdir()
        (self.spec_root / "B-complete.md").write_text("specification\n", encoding="utf-8")
        self.spec_sha = hashlib.sha256((self.spec_root / "B-complete.md").read_bytes()).hexdigest()

    def record(self, reasoning=False, status="API_ERROR"):
        return {
            "model": "test-model", "family": "test", "provider": "test",
            "reasoning": reasoning, "requested_seed": 11, "spec_sha256": self.spec_sha,
            "status": status, "attempts": [], "api_calls": [],
        }

    def write_archive(self, run_id, entries, artifact_id=None, filename=None,
                      complete_functional_passes=True):
        directory = self.runs if filename else self.runs / f"qwen-new-run-{run_id}"
        directory.mkdir(parents=True, exist_ok=True)
        suffix = f"-{artifact_id}" if artifact_id is not None else ""
        path = directory / (filename or f"qwen-new-artifact-{run_id}{suffix}.zip")
        entries = dict(entries)
        if complete_functional_passes:
            for member, content in list(entries.items()):
                if not member.endswith("generation-record.json"):
                    continue
                record = json.loads(content)
                if record.get("status") != "FUNCTIONAL_PASS":
                    continue
                prefix = member.rsplit("/", 1)[0] + "/" if "/" in member else ""
                for mode in ("write", "verify"):
                    entries.setdefault(prefix + f"functional/{mode}.log",
                                       json.dumps({"event": "worker_exit", "returncode": 0}) + "\n")
        with zipfile.ZipFile(path, "w") as zf:
            for name, content in entries.items():
                zf.writestr(name, content)
        return path

    def test_reasoning_modes_are_independent_and_empty_controls_are_excluded(self):
        entries = {}
        for mode, directory in ((False, "nonreasoning"), (True, "reasoning")):
            member = f"test-model/{directory}/B-complete/seed-11/generation-record.json"
            entries[member] = json.dumps(self.record(mode))
        self.write_archive(10, entries)
        self.write_archive(11, {"qwen-new-control.log": "no generation records\n"})
        self.write_archive(12, {}, artifact_id=99)
        outputs = AUDIT.audit(self.runs, self.spec_root, GENERATOR)
        artifact = outputs["qwen-new-generation-artifact-audit.json"]
        self.assertEqual(artifact["api"]["artifacts"], 1)
        self.assertEqual(artifact["api"]["raw_records"], 2)
        self.assertEqual(artifact["api"]["unique_completed_records"], 2)
        self.assertEqual(artifact["open_weight"]["artifacts"], 1)
        self.assertEqual(artifact["open_weight"]["raw_records"], 0)
        self.assertEqual(artifact["combined_archived"]["unique_completed_records"], 2)

    def test_original_artifact_name_and_root_record_use_metadata_run_id(self):
        archive = self.write_archive(0, {"generation-record.json": json.dumps(self.record())},
                                     filename="qwen-new-api-test-model.zip")
        metadata = {"generation_run_id": 55, "sha256": hashlib.sha256(archive.read_bytes()).hexdigest(),
                    "size_in_bytes": archive.stat().st_size}
        archive.with_name(archive.stem + "-metadata.json").write_text(json.dumps(metadata), encoding="utf-8")
        outputs = AUDIT.audit(self.runs, self.spec_root, GENERATOR)
        artifact = outputs["qwen-new-generation-artifact-audit.json"]
        self.assertEqual(artifact["api"]["unique_completed_records"], 1)
        self.assertEqual(artifact["api"]["artifact_digests"][0]["run_id"], 55)
        self.assertTrue(artifact["api"]["artifact_digests"][0]["metadata_digest_checked"])

    def test_root_download_copy_inherits_run_id_and_is_not_an_independent_sample(self):
        entries = {"generation-record.json": json.dumps(self.record())}
        known = self.write_archive(56, entries)
        self.write_archive(0, entries, filename="qwen-new-artifact-999.zip")
        artifact = AUDIT.audit(self.runs, self.spec_root, GENERATOR)[
            "qwen-new-generation-artifact-audit.json"]["api"]
        self.assertEqual(artifact["artifacts"], 2)
        self.assertEqual(artifact["unique_artifact_sha256_count"], 1)
        self.assertEqual(artifact["duplicate_artifact_copies"], 1)
        self.assertEqual(artifact["raw_records"], 2)
        self.assertEqual(artifact["unique_completed_records"], 1)
        downloaded = next(item for item in artifact["artifact_digests"]
                          if item["archive"] == "qwen-new-artifact-999.zip")
        self.assertEqual(downloaded["run_id"], 56)
        self.assertEqual(downloaded["run_id_source"], "archive_digest_match")
        self.assertEqual(downloaded["duplicate_of"], str(known.relative_to(self.runs)))

    def test_root_archive_without_generation_records_is_reported_separately(self):
        self.write_archive(57, {"generation-record.json": json.dumps(self.record())})
        self.write_archive(0, {"runs/qwen-new-ci/environment.json": "{}\n"},
                           filename="qwen-new-artifact-998.zip")
        output = AUDIT.audit(self.runs, self.spec_root, GENERATOR)[
            "qwen-new-generation-artifact-audit.json"]
        self.assertEqual(output["api"]["artifacts"], 1)
        self.assertEqual(output["scanned_artifact_archives"], 2)
        self.assertEqual(output["excluded_non_generation_artifacts"], 1)
        self.assertEqual(output["excluded_artifact_details"][0]["archive"],
                         "qwen-new-artifact-998.zip")

    def test_root_generation_archive_without_known_run_remains_unknown(self):
        self.write_archive(0, {"generation-record.json": json.dumps(self.record())},
                           filename="qwen-new-artifact-997.zip")
        artifact = AUDIT.audit(self.runs, self.spec_root, GENERATOR)[
            "qwen-new-generation-artifact-audit.json"]["api"]
        self.assertEqual(artifact["unique_completed_records"], 1)
        self.assertEqual(artifact["artifact_digests"][0]["run_id"], 0)
        self.assertFalse(artifact["artifact_digests"][0]["run_id_known"])

    def test_duplicate_identity_without_known_run_id_fails_closed(self):
        entries = {"generation-record.json": json.dumps(self.record())}
        self.write_archive(0, entries, filename="qwen-new-api-first.zip")
        self.write_archive(0, entries, filename="qwen-new-api-second.zip")
        with self.assertRaisesRegex(ValueError, "without known run ID"):
            AUDIT.audit(self.runs, self.spec_root, GENERATOR)

    def test_latest_known_run_wins(self):
        member = "test-model/nonreasoning/B-complete/seed-11/generation-record.json"
        self.write_archive(70, {member: json.dumps(self.record(status="API_ERROR"))})
        latest = self.record(status="BUILD_FAIL")
        source = b"source\n"
        latest["attempts"] = [{"round": 0, "returncode": 1, "source": "source.cpp",
                               "source_sha256": hashlib.sha256(source).hexdigest(),
                               "build_log": "build.log"}]
        self.write_archive(71, {member: json.dumps(latest),
                                member.rsplit("/", 1)[0] + "/source.cpp": source,
                                member.rsplit("/", 1)[0] + "/build.log": "source.cpp:1: error: invalid\n"})
        outputs = AUDIT.audit(self.runs, self.spec_root, GENERATOR)
        artifact = outputs["qwen-new-generation-artifact-audit.json"]["api"]
        self.assertEqual(artifact["unique_completed_records"], 1)
        self.assertEqual(artifact["unique_status_counts"], {"BUILD_FAIL": 1})
        self.assertEqual(artifact["accounting"]["terminal_model_outcome_records"], 1)

    def test_build_fail_requires_failed_attempts_and_build_logs(self):
        cases = ("attemptless", "missing_log", "successful_attempt", "verified_failure")
        source = b"source\n"
        library = b"library\n"
        for index, case in enumerate(cases):
            seed = 120 + index
            directory = f"test-model/nonreasoning/B-complete/seed-{seed}/"
            record = self.record(status="BUILD_FAIL")
            record["requested_seed"] = seed
            entries = {directory + "generation-record.json": json.dumps(record)}
            if case != "attemptless":
                record["attempts"] = [{"round": 0, "returncode": 1, "source": "source.cpp",
                                       "source_sha256": hashlib.sha256(source).hexdigest()}]
                entries[directory + "source.cpp"] = source
                if case != "missing_log":
                    record["attempts"][0]["build_log"] = "build.log"
                    entries[directory + "build.log"] = "source.cpp:1: error: invalid source\n"
            if case == "successful_attempt":
                record["attempts"].append({"round": 1, "returncode": 0, "source": "source.cpp",
                                           "source_sha256": hashlib.sha256(source).hexdigest(),
                                           "library": "libtidekv.so",
                                           "library_sha256": hashlib.sha256(library).hexdigest()})
                entries[directory + "libtidekv.so"] = library
            entries[directory + "generation-record.json"] = json.dumps(record)
            self.write_archive(120 + index, entries)
        outputs = AUDIT.audit(self.runs, self.spec_root, GENERATOR)
        artifact = outputs["qwen-new-generation-artifact-audit.json"]["api"]
        self.assertEqual(artifact["accounting"]["integrity_failure_records"], 3)
        self.assertEqual(artifact["accounting"]["terminal_model_outcome_records"], 1)
        failure = outputs["qwen-new-generation-failure-audit.json"]["api"]
        self.assertEqual(failure["audited_status_counts"],
                         {"BUILD_FAIL": 1, "EVALUATION_ERROR": 3})
        self.assertEqual(failure["terminal_build_failure_counts"], {"compiler_error": 1})
        self.assertEqual(len(failure["build_failures"]), 1)
        self.assertEqual(failure["hash_checks"]["missing_references"], {"build_log": 1})

    def test_known_run_id_wins_over_unknown_archive(self):
        unknown = {"identity": ("test", False, "B-complete.md", 11),
                   "run_id": 0, "member": "a/generation-record.json", "model": "test",
                   "reasoning": False, "spec": "B-complete.md", "seed": 11}
        known = {**unknown, "run_id": 71, "member": "b/generation-record.json"}
        for records in ([unknown, known], [known, unknown]):
            with self.subTest(order=[record["run_id"] for record in records]):
                self.assertEqual(AUDIT.latest_unique(records), [known])

    def test_hash_mismatch_and_missing_reference_are_not_effective_implementations(self):
        directory = "test-model/nonreasoning/B-complete/seed-11/"
        record = self.record(status="BUILD_PASS")
        record["attempts"] = [{"round": 0, "returncode": 0, "source": "source.cpp",
                               "source_sha256": "0" * 64, "library": "libtidekv.so",
                               "library_sha256": "1" * 64}]
        record["api_calls"] = [{"round": 0, "response": "missing-response.json"}]
        self.write_archive(60, {directory + "generation-record.json": json.dumps(record),
                                directory + "source.cpp": "source\n",
                                directory + "libtidekv.so": "library\n"})
        outputs = AUDIT.audit(self.runs, self.spec_root, GENERATOR)
        failure = outputs["qwen-new-generation-failure-audit.json"]["api"]
        self.assertEqual(failure["hash_checks"]["source_mismatches"], 1)
        self.assertEqual(failure["hash_checks"]["library_mismatches"], 1)
        self.assertEqual(failure["hash_checks"]["missing_references"], {"response": 1})
        accounting = outputs["qwen-new-generation-artifact-audit.json"]["api"]["accounting"]
        self.assertEqual(accounting["verified_build_success_records"], 0)
        self.assertEqual(accounting["unverified_build_attempt_records"], 1)
        self.assertEqual(accounting["distinct_built_library_count"], 0)

    def test_integrity_failure_excludes_build_and_binary_aggregates(self):
        directory = "test-model/nonreasoning/B-complete/seed-11/"
        record = self.record(status="BUILD_PASS")
        record["functional"] = []
        record["attempts"] = [{"round": 0, "returncode": 0, "source": "source.cpp",
                               "source_sha256": hashlib.sha256(b"source\n").hexdigest(),
                               "library": "libtidekv.so",
                               "library_sha256": hashlib.sha256(b"library\n").hexdigest()}]
        self.write_archive(60, {directory + "generation-record.json": json.dumps(record),
                                directory + "source.cpp": "source\n",
                                directory + "libtidekv.so": "library\n"}, artifact_id=101)
        outputs = AUDIT.audit(self.runs, self.spec_root, GENERATOR)
        artifact = outputs["qwen-new-generation-artifact-audit.json"]
        accounting = artifact["open_weight"]["accounting"]
        self.assertEqual(accounting["integrity_failure_records"], 1)
        self.assertEqual(accounting["verified_build_success_records"], 0)
        self.assertEqual(accounting["distinct_built_library_count"], 0)
        self.assertEqual(accounting["abi_loadable_records"], 0)
        self.assertEqual(artifact["open_weight"]["unique_implementation_sha256"], 0)
        self.assertEqual(artifact["combined_archived"]["unique_implementation_sha256"], 0)
        binary = outputs["qwen-new-open-weight-binary-audit.json"]
        self.assertEqual(binary["nominal_load_attempts"], 0)
        self.assertEqual(binary["effective_implementation_count"], 0)
        self.assertEqual(binary["abi_loadable_implementation_count"], 0)
        self.assertEqual(binary["records"], [])

    def test_duplicate_generation_record_keys_are_rejected(self):
        payload = json.dumps(self.record())[:-1] + ',"status":"BUILD_PASS"}'
        self.write_archive(77, {"generation-record.json": payload})
        with self.assertRaisesRegex(ValueError, "duplicate JSON key"):
            AUDIT.audit(self.runs, self.spec_root, GENERATOR)

    def test_unsafe_zip_path_is_rejected(self):
        self.write_archive(61, {"../generation-record.json": json.dumps(self.record())})
        with self.assertRaisesRegex(ValueError, "unsafe archive path"):
            AUDIT.audit(self.runs, self.spec_root, GENERATOR)

    def test_harness_error_without_worker_evidence_is_infrastructure_missing(self):
        member = "test-model/nonreasoning/B-complete/seed-11/generation-record.json"
        self.write_archive(62, {member: json.dumps(self.record(status="HARNESS_ERROR"))})
        outputs = AUDIT.audit(self.runs, self.spec_root, GENERATOR)
        accounting = outputs["qwen-new-generation-artifact-audit.json"]["api"]["accounting"]
        self.assertEqual(accounting["infrastructure_or_missing_records"], 1)
        self.assertEqual(accounting["terminal_model_outcome_records"], 0)

    def test_missing_identity_fields_fail_closed(self):
        for field, value in (("model", None), ("reasoning", "false"), ("requested_seed", None)):
            record = self.record()
            record[field] = value
            with self.subTest(field=field), self.assertRaisesRegex(ValueError, "missing or invalid"):
                self.write_archive(63 + len(field), {"generation-record.json": json.dumps(record)})
                AUDIT.audit(self.runs, self.spec_root, GENERATOR)

    def test_unknown_status_is_not_a_terminal_model_outcome(self):
        member = "test-model/nonreasoning/B-complete/seed-11/generation-record.json"
        self.write_archive(64, {member: json.dumps(self.record(status="FUTURE_FAILURE"))})
        outputs = AUDIT.audit(self.runs, self.spec_root, GENERATOR)
        accounting = outputs["qwen-new-generation-artifact-audit.json"]["api"]["accounting"]
        self.assertEqual(accounting["terminal_model_outcome_records"], 0)
        self.assertEqual(accounting["infrastructure_or_missing_records"], 1)
        self.assertEqual(accounting["unknown_or_unsupported_status_records"], 1)

    def test_known_run_metadata_id_is_always_validated(self):
        archive = self.write_archive(75, {"generation-record.json": json.dumps(self.record())})
        metadata_path = archive.with_name(archive.stem + "-metadata.json")
        for metadata_run_id in (None, False, 0, -1, 76):
            with self.subTest(metadata_run_id=metadata_run_id):
                metadata_path.write_text(json.dumps({"generation_run_id": metadata_run_id}),
                                         encoding="utf-8")
                with self.assertRaisesRegex(ValueError, "metadata.*run ID"):
                    AUDIT.audit(self.runs, self.spec_root, GENERATOR)

    def test_metadata_duplicate_keys_are_rejected(self):
        archive = self.write_archive(76, {"generation-record.json": json.dumps(self.record())})
        archive.with_name(archive.stem + "-metadata.json").write_text(
            '{"generation_run_id":null,"generation_run_id":76}', encoding="utf-8")
        with self.assertRaisesRegex(ValueError, "duplicate JSON key"):
            AUDIT.audit(self.runs, self.spec_root, GENERATOR)

    def test_sidecar_digest_mismatch_is_rejected(self):
        archive = self.write_archive(65, {}, filename="qwen-new-api-empty.zip")
        archive.with_name(archive.stem + "-metadata.json").write_text(json.dumps({
            "generation_run_id": 65, "record_count": 0, "sha256": "0" * 64,
        }), encoding="utf-8")
        with self.assertRaisesRegex(ValueError, "SHA-256 mismatch"):
            AUDIT.audit(self.runs, self.spec_root, GENERATOR)

    def test_zip_crc_failure_is_rejected(self):
        archive = self.write_archive(66, {"qwen-new-data.bin": b"abcdef"},
                                     filename="qwen-new-api-empty.zip")
        payload = bytearray(archive.read_bytes())
        local = payload.index(b"PK\x03\x04")
        name_length = int.from_bytes(payload[local + 26:local + 28], "little")
        extra_length = int.from_bytes(payload[local + 28:local + 30], "little")
        payload[local + 30 + name_length + extra_length] ^= 1
        archive.write_bytes(payload)
        with self.assertRaisesRegex(ValueError, "CRC failure"):
            AUDIT.audit(self.runs, self.spec_root, GENERATOR)

    def test_zip_aggregate_expansion_limit_is_rejected(self):
        self.write_archive(66, {"a.bin": b"123", "b.bin": b"456"},
                           filename="qwen-new-api-empty.zip")
        with mock.patch.object(AUDIT, "MAX_ARCHIVE_EXPANDED_BYTES", 5):
            with self.assertRaisesRegex(ValueError, "expanded size exceeds safety limit"):
                AUDIT.audit(self.runs, self.spec_root, GENERATOR)

    def test_zip_member_count_limit_is_rejected(self):
        self.write_archive(66, {"a.bin": b"1", "b.bin": b"2"},
                           filename="qwen-new-api-empty.zip")
        with mock.patch.object(AUDIT, "MAX_ARCHIVE_MEMBERS", 1):
            with self.assertRaisesRegex(ValueError, "member count exceeds safety limit"):
                AUDIT.audit(self.runs, self.spec_root, GENERATOR)

    def test_unverified_functional_pass_is_an_evaluation_error(self):
        directory = "test-model/nonreasoning/B-complete/seed-11/"
        record = self.record(status="FUNCTIONAL_PASS")
        record["functional"] = {"l1_pass": True, "l2_pass": True, "l3_pass": True}
        record["attempts"] = [{"round": 0, "returncode": 0, "source": "source.cpp",
                               "source_sha256": hashlib.sha256(b"source\n").hexdigest(),
                               "library": "missing.so", "library_sha256": "1" * 64}]
        self.write_archive(67, {directory + "generation-record.json": json.dumps(record),
                                directory + "source.cpp": "source\n"})
        outputs = AUDIT.audit(self.runs, self.spec_root, GENERATOR)
        artifact = outputs["qwen-new-generation-artifact-audit.json"]["api"]
        self.assertEqual(outputs["qwen-new-generation-failure-audit.json"]["api"]["audited_status_counts"],
                         {"EVALUATION_ERROR": 1})
        self.assertEqual(artifact["accounting"]["terminal_model_outcome_records"], 0)
        self.assertEqual(artifact["accounting"]["integrity_failure_records"], 1)

    def test_boolean_build_returncode_is_not_a_verified_success(self):
        directory = "test-model/nonreasoning/B-complete/seed-11/"
        record = self.record(status="BUILD_PASS")
        record["attempts"] = [{"round": 0, "returncode": False, "source": "source.cpp",
                               "source_sha256": hashlib.sha256(b"source\n").hexdigest(),
                               "library": "libtidekv.so",
                               "library_sha256": hashlib.sha256(b"library\n").hexdigest()}]
        self.write_archive(68, {directory + "generation-record.json": json.dumps(record),
                                directory + "source.cpp": "source\n",
                                directory + "libtidekv.so": "library\n"})
        output = AUDIT.audit(self.runs, self.spec_root, GENERATOR)
        artifact = output["qwen-new-generation-artifact-audit.json"]["api"]
        self.assertEqual(artifact["accounting"]["verified_build_success_records"], 0)
        self.assertEqual(artifact["accounting"]["integrity_failure_records"], 1)
        self.assertEqual(output["qwen-new-generation-failure-audit.json"]["api"]["audited_status_counts"],
                         {"EVALUATION_ERROR": 1})

    def test_empty_api_response_reference_is_an_integrity_failure(self):
        record = self.record(status="API_ERROR")
        record["api_calls"] = [{"round": 0, "response": "", "response_sha256": "0" * 64}]
        self.write_archive(69, {"generation-record.json": json.dumps(record)})
        output = AUDIT.audit(self.runs, self.spec_root, GENERATOR)
        failure = output["qwen-new-generation-failure-audit.json"]["api"]
        self.assertEqual(failure["hash_checks"]["missing_references"], {"response": 1})
        self.assertEqual(failure["audited_status_counts"], {"EVALUATION_ERROR": 1})

    def test_harness_worker_evidence_requires_verified_library(self):
        record = self.record(status="HARNESS_ERROR")
        self.write_archive(72, {"generation-record.json": json.dumps(record),
                                "qwen-new-functional.log": "write worker failed with 1\n"})
        output = AUDIT.audit(self.runs, self.spec_root, GENERATOR)
        self.assertEqual(output["qwen-new-generation-failure-audit.json"]["api"]["audited_status_counts"],
                         {"EVALUATION_ERROR": 1})

    def test_functional_pass_requires_zero_evaluator_returncode(self):
        directory = "test-model/nonreasoning/B-complete/seed-11/"
        record = self.record(status="FUNCTIONAL_PASS")
        record["functional"] = {"returncode": 7, "l1_pass": True, "l2_pass": True, "l3_pass": True}
        record["attempts"] = [{"round": 0, "returncode": 0, "source": "source.cpp",
                               "source_sha256": hashlib.sha256(b"source\n").hexdigest(),
                               "library": "libtidekv.so",
                               "library_sha256": hashlib.sha256(b"library\n").hexdigest()}]
        self.write_archive(73, {directory + "generation-record.json": json.dumps(record),
                                directory + "source.cpp": "source\n",
                                directory + "libtidekv.so": "library\n"})
        output = AUDIT.audit(self.runs, self.spec_root, GENERATOR)
        self.assertEqual(output["qwen-new-generation-failure-audit.json"]["api"]["audited_status_counts"],
                         {"EVALUATION_ERROR": 1})

    def test_functional_failure_requires_oracle_or_worker_evidence(self):
        directory = "test-model/nonreasoning/B-complete/seed-11/"
        record = self.record(status="FUNCTIONAL_FAIL")
        record["attempts"] = [{"round": 0, "returncode": 0, "source": "source.cpp",
                               "source_sha256": hashlib.sha256(b"source\n").hexdigest(),
                               "library": "libtidekv.so",
                               "library_sha256": hashlib.sha256(b"library\n").hexdigest()}]
        self.write_archive(74, {directory + "generation-record.json": json.dumps(record),
                                directory + "source.cpp": "source\n",
                                directory + "libtidekv.so": "library\n"})
        output = AUDIT.audit(self.runs, self.spec_root, GENERATOR)
        self.assertEqual(output["qwen-new-generation-failure-audit.json"]["api"]["audited_status_counts"],
                         {"EVALUATION_ERROR": 1})

    def test_main_functional_log_supplies_worker_returncode(self):
        directory = "test-model/nonreasoning/B-complete/seed-11/"
        record = self.record(status="HARNESS_ERROR")
        record["functional"] = {"returncode": 1}
        record["attempts"] = [{"round": 0, "returncode": 0, "source": "source.cpp",
                               "source_sha256": hashlib.sha256(b"source\n").hexdigest(),
                               "library": "libtidekv.so",
                               "library_sha256": hashlib.sha256(b"library\n").hexdigest()}]
        self.write_archive(75, {directory + "generation-record.json": json.dumps(record),
                                directory + "source.cpp": "source\n",
                                directory + "libtidekv.so": "library\n",
                                directory + "qwen-new-functional.log": "write worker failed with 1\n"})
        output = AUDIT.audit(self.runs, self.spec_root, GENERATOR)
        functional = output["qwen-new-api-functional-failure-audit.json"]
        self.assertEqual(functional["worker_returncode_counts"], {"1": 1})
        self.assertEqual(functional["records"][0]["worker"], "write")

    def test_sidecar_record_count_must_match_archive(self):
        archive = self.write_archive(76, {"generation-record.json": json.dumps(self.record())})
        archive.with_name(archive.stem + "-metadata.json").write_text(json.dumps({
            "generation_run_id": 76, "record_count": 2,
            "sha256": hashlib.sha256(archive.read_bytes()).hexdigest(),
            "size_in_bytes": archive.stat().st_size,
        }), encoding="utf-8")
        with self.assertRaisesRegex(ValueError, "record count mismatch"):
            AUDIT.audit(self.runs, self.spec_root, GENERATOR)

    def test_response_hash_uses_canonical_json(self):
        directory = "test-model/nonreasoning/B-complete/seed-11/"
        response = {"choices": [{"message": {"content": "source"}}], "usage": {"total_tokens": 12}}
        record = self.record()
        record["api_calls"] = [{
            "round": 0, "response": "qwen-new-response-00.json", "total_tokens": 12,
            "response_sha256": hashlib.sha256(json.dumps(response, sort_keys=True).encode()).hexdigest(),
        }]
        self.write_archive(20, {
            directory + "generation-record.json": json.dumps(record),
            directory + "qwen-new-response-00.json": json.dumps(response, indent=4),
        })
        outputs = AUDIT.audit(self.runs, self.spec_root, GENERATOR)
        failure = outputs["qwen-new-generation-failure-audit.json"]["api"]
        self.assertEqual(failure["hash_checks"]["response_checked"], 1)
        self.assertEqual(failure["hash_checks"]["response_mismatches"], 0)
        tokens = outputs["qwen-new-generation-repair-token-audit.json"]["api"]
        self.assertEqual(tokens["known_total_tokens_sum"], 12)
        self.assertEqual(tokens["known_total_tokens_records"], 1)

    def test_missing_abi_symbol_is_an_implementation_failure(self):
        directory = "test-model/nonreasoning/B-complete/seed-11/"
        source = b"int value;\n"
        library = b"not-an-elf-but-hashed-as-build-output\n"
        record = self.record(status="HARNESS_ERROR")
        record["attempts"] = [{
            "round": 0, "returncode": 0, "source": "qwen-new-attempt-00.cpp",
            "source_sha256": hashlib.sha256(source).hexdigest(), "library": "libtidekv.so",
            "library_sha256": hashlib.sha256(library).hexdigest(),
        }]
        self.write_archive(30, {
            directory + "generation-record.json": json.dumps(record),
            directory + "qwen-new-attempt-00.cpp": source,
            directory + "libtidekv.so": library,
            directory + "qwen-new-functional.log": "undefined symbol: tidekv_abi_version\n",
        }, artifact_id=100)
        outputs = AUDIT.audit(self.runs, self.spec_root, GENERATOR)
        failure = outputs["qwen-new-generation-failure-audit.json"]["open_weight"]
        self.assertEqual(failure["audited_status_counts"], {"FUNCTIONAL_FAIL": 1})
        binary = outputs["qwen-new-open-weight-binary-audit.json"]
        self.assertEqual(binary["missing_symbol_counts"], {"tidekv_abi_version": 1})
        self.assertEqual(binary["effective_implementation_count"], 1)
        self.assertEqual(binary["abi_loadable_implementation_count"], 0)

    def test_functional_pass_rejects_contradictory_worker_log(self):
        directory = "test-model/nonreasoning/B-complete/seed-11/"
        record = self.record(status="FUNCTIONAL_PASS")
        record["functional"] = {"returncode": 0, "l1_pass": True, "l2_pass": True, "l3_pass": True}
        record["attempts"] = [{"round": 0, "returncode": 0, "source": "source.cpp",
                               "source_sha256": hashlib.sha256(b"source\n").hexdigest(),
                               "library": "libtidekv.so",
                               "library_sha256": hashlib.sha256(b"library\n").hexdigest()}]
        self.write_archive(42, {
            directory + "generation-record.json": json.dumps(record),
            directory + "source.cpp": "source\n",
            directory + "libtidekv.so": "library\n",
            directory + "qwen-new-functional.log": "verify worker failed with 1\n",
        })
        outputs = AUDIT.audit(self.runs, self.spec_root, GENERATOR)
        failure = outputs["qwen-new-generation-failure-audit.json"]["api"]
        self.assertEqual(failure["audited_status_counts"], {"EVALUATION_ERROR": 1})
        accounting = outputs["qwen-new-generation-artifact-audit.json"]["api"]["accounting"]
        self.assertEqual(accounting["terminal_model_outcome_records"], 0)

    def test_functional_pass_rejects_nonzero_worker_exit_in_main_log(self):
        directory = "test-model/nonreasoning/B-complete/seed-11/"
        record = self.record(status="FUNCTIONAL_PASS")
        record["functional"] = {"returncode": 0, "l1_pass": True, "l2_pass": True, "l3_pass": True}
        record["attempts"] = [{"round": 0, "returncode": 0, "source": "source.cpp",
                               "source_sha256": hashlib.sha256(b"source\n").hexdigest(),
                               "library": "libtidekv.so",
                               "library_sha256": hashlib.sha256(b"library\n").hexdigest()}]
        self.write_archive(43, {
            directory + "generation-record.json": json.dumps(record),
            directory + "source.cpp": "source\n",
            directory + "libtidekv.so": "library\n",
            directory + "qwen-new-functional.log": json.dumps(
                {"event": "worker_exit", "mode": "verify", "returncode": -6}) + "\n",
        })
        outputs = AUDIT.audit(self.runs, self.spec_root, GENERATOR)
        failure = outputs["qwen-new-generation-failure-audit.json"]["api"]
        self.assertEqual(failure["audited_status_counts"], {"EVALUATION_ERROR": 1})

    def test_functional_pass_rejects_malformed_worker_exit(self):
        cases = ({"mode": "verify", "returncode": "-6"},
                 {"mode": "verify", "returncode": True},
                 {"mode": "verify", "returncode": 1.5},
                 {"mode": "other", "returncode": -6})
        for index, event in enumerate(cases):
            seed = 130 + index
            directory = f"test-model/nonreasoning/B-complete/seed-{seed}/"
            record = self.record(status="FUNCTIONAL_PASS")
            record["requested_seed"] = seed
            record["functional"] = {"returncode": 0, "l1_pass": True, "l2_pass": True, "l3_pass": True}
            record["attempts"] = [{"round": 0, "returncode": 0, "source": "source.cpp",
                                   "source_sha256": hashlib.sha256(b"source\n").hexdigest(),
                                   "library": "libtidekv.so",
                                   "library_sha256": hashlib.sha256(b"library\n").hexdigest()}]
            self.write_archive(130 + index, {
                directory + "generation-record.json": json.dumps(record),
                directory + "source.cpp": "source\n",
                directory + "libtidekv.so": "library\n",
                directory + "functional/verify.log": json.dumps({"event": "worker_exit", **event}) + "\n",
            })
        outputs = AUDIT.audit(self.runs, self.spec_root, GENERATOR)
        accounting = outputs["qwen-new-generation-artifact-audit.json"]["api"]["accounting"]
        self.assertEqual(accounting["integrity_failure_records"], len(cases))
        self.assertEqual(accounting["terminal_model_outcome_records"], 0)
        self.assertEqual(outputs["qwen-new-api-functional-failure-audit.json"]["records"], [])

    def test_worker_exit_mode_is_optional_when_log_role_is_known(self):
        directory = "test-model/nonreasoning/B-complete/seed-11/"
        record = self.record(status="FUNCTIONAL_PASS")
        record["functional"] = {"returncode": 0, "l1_pass": True, "l2_pass": True, "l3_pass": True}
        record["attempts"] = [{"round": 0, "returncode": 0, "source": "source.cpp",
                               "source_sha256": hashlib.sha256(b"source\n").hexdigest(),
                               "library": "libtidekv.so",
                               "library_sha256": hashlib.sha256(b"library\n").hexdigest()}]
        self.write_archive(43, {
            directory + "generation-record.json": json.dumps(record),
            directory + "source.cpp": "source\n",
            directory + "libtidekv.so": "library\n",
            directory + "functional/write.log": json.dumps(
                {"event": "worker_exit", "returncode": 0}) + "\n",
            directory + "functional/verify.log": json.dumps(
                {"event": "worker_exit", "returncode": 0}) + "\n",
        })
        outputs = AUDIT.audit(self.runs, self.spec_root, GENERATOR)
        accounting = outputs["qwen-new-generation-artifact-audit.json"]["api"]["accounting"]
        self.assertEqual(accounting["integrity_failure_records"], 0)
        self.assertEqual(accounting["terminal_model_outcome_records"], 1)

    def test_functional_pass_requires_both_worker_logs(self):
        directory = "test-model/nonreasoning/B-complete/seed-11/"
        record = self.record(status="FUNCTIONAL_PASS")
        record["functional"] = {"returncode": 0, "l1_pass": True, "l2_pass": True, "l3_pass": True}
        record["attempts"] = [{"round": 0, "returncode": 0, "source": "source.cpp",
                               "source_sha256": hashlib.sha256(b"source\n").hexdigest(),
                               "library": "libtidekv.so",
                               "library_sha256": hashlib.sha256(b"library\n").hexdigest()}]
        self.write_archive(43, {
            directory + "generation-record.json": json.dumps(record),
            directory + "source.cpp": "source\n",
            directory + "libtidekv.so": "library\n",
        }, complete_functional_passes=False)
        outputs = AUDIT.audit(self.runs, self.spec_root, GENERATOR)
        accounting = outputs["qwen-new-generation-artifact-audit.json"]["api"]["accounting"]
        self.assertEqual(accounting["terminal_model_outcome_records"], 0)
        self.assertEqual(outputs["qwen-new-generation-failure-audit.json"]["api"]["audited_status_counts"],
                         {"EVALUATION_ERROR": 1})

    def test_worker_exit_mode_conflict_with_log_role_is_integrity_failure(self):
        directory = "test-model/nonreasoning/B-complete/seed-11/"
        record = self.record(status="FUNCTIONAL_PASS")
        record["functional"] = {"returncode": 0, "l1_pass": True, "l2_pass": True, "l3_pass": True}
        record["attempts"] = [{"round": 0, "returncode": 0, "source": "source.cpp",
                               "source_sha256": hashlib.sha256(b"source\n").hexdigest(),
                               "library": "libtidekv.so",
                               "library_sha256": hashlib.sha256(b"library\n").hexdigest()}]
        self.write_archive(43, {
            directory + "generation-record.json": json.dumps(record),
            directory + "source.cpp": "source\n",
            directory + "libtidekv.so": "library\n",
            directory + "functional/verify.log": json.dumps(
                {"event": "worker_exit", "mode": "write", "returncode": 0}) + "\n",
        })
        outputs = AUDIT.audit(self.runs, self.spec_root, GENERATOR)
        accounting = outputs["qwen-new-generation-artifact-audit.json"]["api"]["accounting"]
        self.assertEqual(accounting["integrity_failure_records"], 1)
        self.assertEqual(accounting["terminal_model_outcome_records"], 0)

    def test_failure_worker_mode_is_inferred_from_log_role(self):
        directory = "test-model/nonreasoning/B-complete/seed-11/"
        record = self.record(status="FUNCTIONAL_FAIL")
        record["attempts"] = [{"round": 0, "returncode": 0, "source": "source.cpp",
                               "source_sha256": hashlib.sha256(b"source\n").hexdigest(),
                               "library": "libtidekv.so",
                               "library_sha256": hashlib.sha256(b"library\n").hexdigest()}]
        self.write_archive(43, {
            directory + "generation-record.json": json.dumps(record),
            directory + "source.cpp": "source\n",
            directory + "libtidekv.so": "library\n",
            directory + "functional/write.log": json.dumps(
                {"event": "worker_exit", "returncode": 0}) + "\n",
            directory + "functional/verify.log": json.dumps(
                {"event": "worker_exit", "returncode": -6}) + "\n",
        })
        outputs = AUDIT.audit(self.runs, self.spec_root, GENERATOR)
        functional = outputs["qwen-new-api-functional-failure-audit.json"]
        self.assertEqual(functional["records"][0]["worker"], "verify")
        self.assertEqual(functional["records"][0]["returncode"], -6)

    def test_functional_pass_rejects_recorded_failure_stage(self):
        directory = "test-model/nonreasoning/B-complete/seed-11/"
        cases = (("functional", "worker_signal"), ("record", "worker_signal"),
                 ("functional", False), ("record", 0))
        for index, (location, stage) in enumerate(cases):
            record = self.record(status="FUNCTIONAL_PASS")
            record["requested_seed"] = 45 + index
            record["functional"] = {"returncode": 0, "l1_pass": True, "l2_pass": True, "l3_pass": True}
            if location == "functional":
                record["functional"]["failure_stage"] = stage
            else:
                record["failure_stage"] = stage
            record["attempts"] = [{"round": 0, "returncode": 0, "source": "source.cpp",
                                   "source_sha256": hashlib.sha256(b"source\n").hexdigest(),
                                   "library": "libtidekv.so",
                                   "library_sha256": hashlib.sha256(b"library\n").hexdigest()}]
            self.write_archive(44 + index, {
                directory + "generation-record.json": json.dumps(record),
                directory + "source.cpp": "source\n",
                directory + "libtidekv.so": "library\n",
            })
        outputs = AUDIT.audit(self.runs, self.spec_root, GENERATOR)
        failure = outputs["qwen-new-generation-failure-audit.json"]["api"]
        self.assertEqual(failure["audited_status_counts"], {"EVALUATION_ERROR": len(cases)})

    def test_worker_json_supplies_signal_returncode(self):
        directory = "test-model/nonreasoning/B-complete/seed-11/"
        record = self.record(status="FUNCTIONAL_FAIL")
        record["functional"] = {"first_failing_invariant": "lost_acknowledged_write",
                                "l1_pass": True, "l2_pass": False, "l3_pass": False}
        record["attempts"] = [{"round": 0, "returncode": 0, "source": "source.cpp",
                               "source_sha256": hashlib.sha256(b"source\n").hexdigest(),
                               "library": "libtidekv.so",
                               "library_sha256": hashlib.sha256(b"library\n").hexdigest()}]
        worker_log = "\n".join(json.dumps(event) for event in (
            {"event": "worker_start", "mode": "verify"},
            {"event": "worker_exit", "mode": "verify", "returncode": -11},
        ))
        self.write_archive(40, {
            directory + "generation-record.json": json.dumps(record),
            directory + "source.cpp": "source\n",
            directory + "libtidekv.so": "library\n",
            directory + "qwen-new-functional.log": "verify worker failed with -11\n",
            directory + "functional/verify.log": worker_log,
        })
        outputs = AUDIT.audit(self.runs, self.spec_root, GENERATOR)
        functional = outputs["qwen-new-api-functional-failure-audit.json"]
        self.assertEqual(functional["worker_returncode_counts"], {"-11": 1})
        self.assertEqual(functional["records"][0]["worker"], "verify")
        self.assertEqual(functional["first_failing_invariant_counts"], {"lost_acknowledged_write": 1})

    def test_malformed_worker_exit_invalidates_otherwise_valid_failure(self):
        directory = "test-model/nonreasoning/B-complete/seed-11/"
        record = self.record(status="FUNCTIONAL_FAIL")
        record["attempts"] = [{"round": 0, "returncode": 0, "source": "source.cpp",
                               "source_sha256": hashlib.sha256(b"source\n").hexdigest(),
                               "library": "libtidekv.so",
                               "library_sha256": hashlib.sha256(b"library\n").hexdigest()}]
        worker_log = "\n".join(("[]", "null", '"worker_exit"', "42", json.dumps(
            {"event": "worker_exit", "mode": "write", "returncode": True}), json.dumps(
            {"event": "worker_exit", "mode": "write", "returncode": "1"}), json.dumps(
            {"event": "worker_exit", "mode": "write", "returncode": 1.5}), json.dumps(
            {"event": "worker_exit", "mode": "verify", "returncode": -6})))
        self.write_archive(41, {
            directory + "generation-record.json": json.dumps(record),
            directory + "source.cpp": "source\n",
            directory + "libtidekv.so": "library\n",
            directory + "qwen-new-functional.log": "verify worker failed with -6\n",
            directory + "functional/verify.log": worker_log,
        })
        outputs = AUDIT.audit(self.runs, self.spec_root, GENERATOR)
        accounting = outputs["qwen-new-generation-artifact-audit.json"]["api"]["accounting"]
        self.assertEqual(accounting["integrity_failure_records"], 1)
        self.assertEqual(accounting["terminal_model_outcome_records"], 0)
        self.assertEqual(outputs["qwen-new-api-functional-failure-audit.json"]["records"], [])

    def test_partial_token_usage_is_not_a_known_record_total(self):
        records = [{"api_calls": [{"total_tokens": 10}, {"total_tokens": None}],
                    "attempts": [], "raw_status": "API_ERROR"}]
        summary = AUDIT.token_summary(records)
        self.assertEqual(summary["known_total_tokens_records"], 0)
        self.assertEqual(summary["records_without_token_usage"], 1)
        self.assertEqual(summary["known_total_tokens_sum"], 0)
        self.assertIsNone(summary["known_total_tokens_mean"])

    def test_token_usage_rejects_invalid_numbers(self):
        records = [
            {"api_calls": [{"total_tokens": 7}], "attempts": [], "raw_status": "API_ERROR"},
            {"api_calls": [
                {"total_tokens": True}, {"total_tokens": float("nan")},
                {"total_tokens": float("inf")}, {"total_tokens": float("-inf")},
                {"total_tokens": -1}, {"total_tokens": None},
            ], "attempts": [], "raw_status": "API_ERROR"},
            {"api_calls": [{"total_tokens": False}, {"total_tokens": -2}],
             "attempts": [], "raw_status": "API_ERROR"},
        ]
        summary = AUDIT.token_summary(records)
        self.assertEqual(summary["known_total_tokens_records"], 1)
        self.assertEqual(summary["records_without_token_usage"], 2)
        self.assertEqual(summary["known_total_tokens_sum"], 7)
        self.assertEqual(summary["known_total_tokens_mean"], 7)

    def test_invalid_token_fields_are_integrity_failures(self):
        directory = "test-model/nonreasoning/B-complete/seed-11/"
        response = {"choices": [{"message": {"content": "source"}}],
                    "usage": {"total_tokens": 1}}
        response_text = json.dumps(response)
        response_hash = hashlib.sha256(json.dumps(response, sort_keys=True).encode()).hexdigest()
        values = (-1, True, float("nan"), float("inf"), 10 ** 1000)
        for index, value in enumerate(values):
            record = self.record()
            record["requested_seed"] = 80 + index
            record["api_calls"] = [{"round": 0, "response": "response.json",
                                    "response_sha256": response_hash, "total_tokens": value}]
            member = f"test-model/nonreasoning/B-complete/seed-{80 + index}/"
            self.write_archive(80 + index, {
                member + "generation-record.json": json.dumps(record),
                member + "response.json": response_text,
            })
        outputs = AUDIT.audit(self.runs, self.spec_root, GENERATOR)
        accounting = outputs["qwen-new-generation-artifact-audit.json"]["api"]["accounting"]
        self.assertEqual(accounting["integrity_failure_records"], len(values))
        self.assertEqual(accounting["terminal_model_outcome_records"], 0)

    def test_recorded_tokens_must_match_response_usage(self):
        cases = ((2, 3), (1, True), (None, 3))
        for index, (recorded, reported) in enumerate(cases):
            directory = f"test-model/nonreasoning/B-complete/seed-{90 + index}/"
            response = {"choices": [{"message": {"content": "source"}}],
                        "usage": {"total_tokens": reported}}
            record = self.record()
            record["requested_seed"] = 90 + index
            record["api_calls"] = [{"round": 0, "response": "response.json", "total_tokens": recorded,
                                    "response_sha256": hashlib.sha256(
                                        json.dumps(response, sort_keys=True).encode()).hexdigest()}]
            self.write_archive(90 + index, {
                directory + "generation-record.json": json.dumps(record),
                directory + "response.json": json.dumps(response),
            })
        outputs = AUDIT.audit(self.runs, self.spec_root, GENERATOR)
        accounting = outputs["qwen-new-generation-artifact-audit.json"]["api"]["accounting"]
        self.assertEqual(accounting["integrity_failure_records"], len(cases))
        self.assertEqual(accounting["terminal_model_outcome_records"], 0)

    def test_record_total_must_match_api_call_sum(self):
        directory = "test-model/nonreasoning/B-complete/seed-11/"
        response = {"choices": [{"message": {"content": "source"}}],
                    "usage": {"total_tokens": 3}}
        record = self.record()
        record["total_tokens"] = 999
        record["api_calls"] = [{"round": 0, "response": "response.json", "total_tokens": 3,
                                "response_sha256": hashlib.sha256(
                                    json.dumps(response, sort_keys=True).encode()).hexdigest()}]
        self.write_archive(95, {
            directory + "generation-record.json": json.dumps(record),
            directory + "response.json": json.dumps(response),
        })
        outputs = AUDIT.audit(self.runs, self.spec_root, GENERATOR)
        accounting = outputs["qwen-new-generation-artifact-audit.json"]["api"]["accounting"]
        self.assertEqual(accounting["integrity_failure_records"], 1)
        self.assertEqual(accounting["terminal_model_outcome_records"], 0)

    def test_duplicate_response_keys_are_integrity_failures(self):
        directory = "test-model/nonreasoning/B-complete/seed-11/"
        payload = '{"choices":[{"message":{"content":"source"}}],"usage":{"total_tokens":1,"total_tokens":2}}'
        parsed = json.loads(payload)
        record = self.record()
        record["api_calls"] = [{"round": 0, "response": "response.json", "total_tokens": 2,
                                "response_sha256": hashlib.sha256(
                                    json.dumps(parsed, sort_keys=True).encode()).hexdigest()}]
        self.write_archive(97, {
            directory + "generation-record.json": json.dumps(record),
            directory + "response.json": payload,
        })
        outputs = AUDIT.audit(self.runs, self.spec_root, GENERATOR)
        accounting = outputs["qwen-new-generation-artifact-audit.json"]["api"]["accounting"]
        self.assertEqual(accounting["integrity_failure_records"], 1)

    def test_duplicate_worker_exit_keys_are_integrity_failures(self):
        directory = "test-model/nonreasoning/B-complete/seed-11/"
        record = self.record(status="FUNCTIONAL_PASS")
        record["functional"] = {"returncode": 0, "l1_pass": True, "l2_pass": True, "l3_pass": True}
        record["attempts"] = [{"round": 0, "returncode": 0, "source": "source.cpp",
                               "source_sha256": hashlib.sha256(b"source\n").hexdigest(),
                               "library": "libtidekv.so",
                               "library_sha256": hashlib.sha256(b"library\n").hexdigest()}]
        self.write_archive(98, {
            directory + "generation-record.json": json.dumps(record),
            directory + "source.cpp": "source\n",
            directory + "libtidekv.so": "library\n",
            directory + "functional/verify.log":
                '{"event":"worker_exit","mode":"verify","returncode":0,"returncode":-6}\n',
        })
        outputs = AUDIT.audit(self.runs, self.spec_root, GENERATOR)
        accounting = outputs["qwen-new-generation-artifact-audit.json"]["api"]["accounting"]
        self.assertEqual(accounting["integrity_failure_records"], 1)
        self.assertEqual(accounting["terminal_model_outcome_records"], 0)

    def test_record_total_requires_complete_call_totals(self):
        directory = "test-model/nonreasoning/B-complete/seed-11/"
        responses = ({"choices": [{"message": {"content": "source"}}],
                      "usage": {"total_tokens": 5}},
                     {"choices": [{"message": {"content": "source"}}]})
        record = self.record()
        record["total_tokens"] = 5
        record["api_calls"] = [
            {"round": index, "response": f"response-{index}.json", "total_tokens": 5 if index == 0 else None,
             "response_sha256": hashlib.sha256(
                 json.dumps(response, sort_keys=True).encode()).hexdigest()}
            for index, response in enumerate(responses)
        ]
        entries = {directory + "generation-record.json": json.dumps(record)}
        entries.update({directory + f"response-{index}.json": json.dumps(response)
                        for index, response in enumerate(responses)})
        self.write_archive(96, entries)
        outputs = AUDIT.audit(self.runs, self.spec_root, GENERATOR)
        accounting = outputs["qwen-new-generation-artifact-audit.json"]["api"]["accounting"]
        self.assertEqual(accounting["integrity_failure_records"], 1)

    def test_malformed_response_usage_containers_are_integrity_failures(self):
        cases = ({"choices": [{"message": {"content": "source"}}], "usage": []},
                 {"choices": [{"message": {"content": "source"}}],
                  "usage": {"completion_tokens_details": []}})
        for index, response in enumerate(cases):
            directory = f"test-model/nonreasoning/B-complete/seed-{100 + index}/"
            record = self.record(status="BUILD_PASS")
            record["requested_seed"] = 100 + index
            record["attempts"] = [{"round": 0, "returncode": 0, "source": "source.cpp",
                                   "source_sha256": hashlib.sha256(b"source\n").hexdigest(),
                                   "library": "libtidekv.so",
                                   "library_sha256": hashlib.sha256(b"library\n").hexdigest()}]
            record["api_calls"] = [{"round": 0, "response": "response.json",
                                    "response_sha256": hashlib.sha256(
                                        json.dumps(response, sort_keys=True).encode()).hexdigest()}]
            self.write_archive(100 + index, {
                directory + "generation-record.json": json.dumps(record),
                directory + "source.cpp": "source\n",
                directory + "libtidekv.so": "library\n",
                directory + "response.json": json.dumps(response),
            })
        outputs = AUDIT.audit(self.runs, self.spec_root, GENERATOR)
        accounting = outputs["qwen-new-generation-artifact-audit.json"]["api"]["accounting"]
        self.assertEqual(accounting["integrity_failure_records"], len(cases))
        self.assertEqual(accounting["terminal_model_outcome_records"], 0)

    def test_boolean_attempt_and_api_rounds_are_integrity_failures(self):
        cases = (("attempt", "BUILD_FAIL"), ("api", "API_ERROR"))
        for index, (location, status) in enumerate(cases):
            directory = f"test-model/nonreasoning/B-complete/seed-{110 + index}/"
            record = self.record(status=status)
            record["requested_seed"] = 110 + index
            response = {"choices": [{"message": {"content": "source"}}]}
            if location == "attempt":
                record["attempts"] = [{"round": False, "returncode": 1, "source": "source.cpp",
                                       "source_sha256": hashlib.sha256(b"source\n").hexdigest()}]
            else:
                response = {"choices": [{"message": {"content": "source"}}]}
                record["api_calls"] = [{"round": False, "response": "response.json",
                                        "response_sha256": hashlib.sha256(
                                            json.dumps(response, sort_keys=True).encode()).hexdigest()}]
            entries = {directory + "generation-record.json": json.dumps(record),
                       directory + "source.cpp": "source\n",
                       directory + "response.json": json.dumps(response)}
            self.write_archive(110 + index, entries)
        outputs = AUDIT.audit(self.runs, self.spec_root, GENERATOR)
        accounting = outputs["qwen-new-generation-artifact-audit.json"]["api"]["accounting"]
        self.assertEqual(accounting["integrity_failure_records"], len(cases))

    def test_non_object_attempts_and_api_calls_fail_without_crashing_summaries(self):
        for index, status in enumerate(("BUILD_PASS", "API_ERROR")):
            seed = 140 + index
            directory = f"test-model/nonreasoning/B-complete/seed-{seed}/"
            record = self.record(status=status)
            record["requested_seed"] = seed
            entries = {directory + "generation-record.json": json.dumps(record)}
            if status == "BUILD_PASS":
                record["attempts"] = [None, {"round": 0, "returncode": 0, "source": "source.cpp",
                                             "source_sha256": hashlib.sha256(b"source\n").hexdigest(),
                                             "library": "libtidekv.so",
                                             "library_sha256": hashlib.sha256(b"library\n").hexdigest()}]
                entries[directory + "source.cpp"] = "source\n"
                entries[directory + "libtidekv.so"] = "library\n"
            else:
                record["api_calls"] = [None]
                record["total_tokens"] = 0
            entries[directory + "generation-record.json"] = json.dumps(record)
            self.write_archive(140 + index, entries)
        outputs = AUDIT.audit(self.runs, self.spec_root, GENERATOR)
        artifact = outputs["qwen-new-generation-artifact-audit.json"]
        accounting = artifact["combined_archived"]["accounting"]
        self.assertEqual(accounting["integrity_failure_records"], 2)
        self.assertEqual(accounting["provider_failure_records"], 0)
        self.assertEqual(accounting["verified_build_success_records"], 0)
        self.assertEqual(accounting["distinct_built_library_count"], 0)
        self.assertEqual(artifact["combined_archived"]["unique_implementation_sha256"], 0)
        self.assertEqual(outputs["qwen-new-generation-repair-token-audit.json"]["api"]["api_calls"], 0)

    def test_token_summary_aggregate_overflow_is_unknown(self):
        records = [
            {"api_calls": [{"total_tokens": 1e308}], "attempts": [],
             "raw_status": "API_ERROR", "integrity_verified": True},
            {"api_calls": [{"total_tokens": 1e308}], "attempts": [],
             "raw_status": "API_ERROR", "integrity_verified": True},
        ]
        summary = AUDIT.token_summary(records)
        self.assertEqual(summary["known_total_tokens_records"], 2)
        self.assertIsNone(summary["known_total_tokens_sum"])
        self.assertEqual(summary["known_total_tokens_mean"], 1e308)
        self.assertIsNone(summary["known_total_tokens_median"])

    def test_build_pass_counters_require_verified_library(self):
        base = {"api_calls": [], "attempts": [{"round": 0}, {"round": 1}],
                "raw_status": "BUILD_PASS", "configured_repair_rounds": 1,
                "integrity_verified": True}
        records = [
            {**base, "successful_libraries": [{"round": 0, "library_sha256": "a"}]},
            {**base, "successful_libraries": [{"round": 1, "library_sha256": "b"}]},
            {**base, "successful_libraries": [], "integrity_verified": False},
        ]
        summary = AUDIT.token_summary(records)
        self.assertEqual(summary["first_attempt_build_pass"], 1)
        self.assertEqual(summary["repaired_build_pass"], 1)
        self.assertEqual(summary["integrity_excluded_records"], 1)

    def test_terminal_build_class_recognizes_linker_diagnostics(self):
        diagnostics = [{"diagnostics": ["source.cpp:12: undefined reference to `close'",
                                        "collect2: error: ld returned 1 exit status"]}]
        self.assertEqual(AUDIT.terminal_build_class(diagnostics), "link_error")

    def test_terminal_build_failures_are_separate_from_known_repair_limit(self):
        records = [
            {"api_calls": [], "attempts": [{"round": 0}, {"round": 1}],
             "raw_status": "BUILD_FAIL", "configured_repair_rounds": 1,
             "integrity_verified": True, "successful_libraries": []},
            {"api_calls": [], "attempts": [{"round": 0}, {"round": 1}],
             "raw_status": "BUILD_FAIL", "configured_repair_rounds": None,
             "integrity_verified": True, "successful_libraries": []},
        ]
        summary = AUDIT.token_summary(records)
        self.assertEqual(summary["terminal_build_fail_records"], 2)
        self.assertEqual(summary["build_fail_after_observed_repair_limit"], 1)

    def test_token_usage_excludes_records_without_usage(self):
        records = [
            {"api_calls": [], "attempts": [], "raw_status": "API_ERROR"},
            {"api_calls": [{"total_tokens": 10}], "attempts": [], "raw_status": "API_ERROR"},
            {"api_calls": [{"total_tokens": None}], "attempts": [], "raw_status": "API_ERROR"},
        ]
        summary = AUDIT.token_summary(records)
        self.assertEqual(summary["known_total_tokens_records"], 1)
        self.assertEqual(summary["records_without_token_usage"], 2)
        self.assertEqual(summary["known_total_tokens_sum"], 10)
        self.assertEqual(summary["known_total_tokens_mean"], 10)


if __name__ == "__main__":
    unittest.main()
