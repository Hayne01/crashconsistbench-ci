import hashlib
import importlib.util
import io
import json
import os
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock
import urllib.error

SCRIPT = Path(__file__).with_name("qwen-new-generate-openai.py")
SPEC = importlib.util.spec_from_file_location("qwen_new_generate_openai", SCRIPT)
generation = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(generation)

RUNNER_PATH = Path(__file__).with_name("qwen-new-run-api.py")
RUNNER_SPEC = importlib.util.spec_from_file_location("qwen_new_run_api", RUNNER_PATH)
runner = importlib.util.module_from_spec(RUNNER_SPEC)
RUNNER_SPEC.loader.exec_module(runner)


class GenerationTests(unittest.TestCase):
    def test_extracts_last_cpp_fence(self):
        text = "explanation\n```cpp\nint first;\n```\n```c++\nint second;\n```"
        self.assertEqual(generation.extract_source(text), "int second;\n")

    def test_preserves_unfenced_source(self):
        self.assertEqual(generation.extract_source("int value;\n"), "int value;\n")

    def test_repair_log_excerpt_preserves_both_diagnostic_ends(self):
        log = "FIRST_DIAGNOSTIC\n" + ("x" * 30000) + "\nLAST_DIAGNOSTIC\n"
        excerpt, truncated = generation.repair_log_excerpt(log)
        self.assertTrue(truncated)
        self.assertLessEqual(len(excerpt), generation.REPAIR_LOG_CHARS)
        self.assertIn("FIRST_DIAGNOSTIC", excerpt)
        self.assertIn("LAST_DIAGNOSTIC", excerpt)
        self.assertIn("full log retained", excerpt)
        self.assertEqual(generation.repair_log_excerpt("short"), ("short", False))

    def test_missing_abi_symbol_is_an_implementation_load_failure(self):
        log = "AttributeError: libtidekv.so: undefined symbol: tidekv_abi_version\n"
        self.assertEqual(generation.functional_failure_stage(log), "library_load")
        self.assertEqual(generation.functional_failure_stage("RuntimeError: write worker failed with 1"),
                         "functional_worker")
        self.assertEqual(generation.functional_failure_stage(
            "RuntimeError: write worker failed with 1",
            "AttributeError: libtidekv.so: undefined symbol: tidekv_abi_version\n"),
            "library_load")
        self.assertEqual(generation.functional_failure_stage(
            "subprocess.TimeoutExpired: worker timed out",
            '{"event": "worker_timeout", "timeout_seconds": 60}\n'),
            "worker_timeout")
        self.assertEqual(generation.functional_failure_stage(
            "RuntimeError: write worker failed with -11"), "worker_signal")
        self.assertEqual(generation.functional_failure_stage(
            "RuntimeError: verify worker failed with -6"), "worker_signal")
        self.assertIsNone(generation.functional_failure_stage("Traceback: harness bug\n"))
        self.assertEqual(generation.functional_failure_stage(
            "", '{"event":"worker_exit","mode":"verify","returncode":0,"returncode":-6}\n'),
            "functional_worker")

    def test_standard_request_records_seed_and_temperature(self):
        args = mock.Mock(model="test-model", reasoning=False, max_tokens=100,
                         temperature=0.2, seed=7, base_url="https://example.invalid/v1",
                         api_key="test-only", timeout=10)
        with mock.patch.object(generation, "request_json", return_value={"choices": []}) as request:
            generation.complete(args, [{"role": "user", "content": "prompt"}], 0)
        payload = request.call_args.args[1]
        self.assertEqual(payload["seed"], 7)
        self.assertEqual(payload["temperature"], 0.2)
        self.assertNotIn("max_completion_tokens", payload)

    def test_reasoning_request_omits_unsupported_sampling_fields(self):
        args = mock.Mock(model="test-reasoning", reasoning=True, max_tokens=100,
                         temperature=0.2, seed=7, base_url="https://example.invalid/v1",
                         api_key="test-only", timeout=10)
        with mock.patch.object(generation, "request_json", return_value={"choices": []}) as request:
            generation.complete(args, [{"role": "user", "content": "prompt"}], 0)
        payload = request.call_args.args[1]
        self.assertNotIn("seed", payload)
        self.assertNotIn("temperature", payload)
        self.assertEqual(payload["max_completion_tokens"], 100)

    def test_deepseek_non_thinking_request_omits_undocumented_seed(self):
        args = mock.Mock(model="deepseek-flash", reasoning=False, max_tokens=100,
                         temperature=0.2, seed=7, base_url="https://example.invalid",
                         api_key="test-only", timeout=10, omit_seed=True,
                         reasoning_effort=None, thinking="disabled", thinking_style="deepseek")
        with mock.patch.object(generation, "request_json", return_value={"choices": []}) as request:
            generation.complete(args, [{"role": "user", "content": "prompt"}], 0)
        payload = request.call_args.args[1]
        self.assertNotIn("seed", payload)
        self.assertEqual(payload["temperature"], 0.2)
        self.assertEqual(payload["thinking"], {"type": "disabled"})

    def test_qwen_thinking_control_uses_enable_thinking(self):
        args = mock.Mock(model="qwen4-max", reasoning=False, max_tokens=100,
                         temperature=0.2, seed=7, base_url="https://example.invalid/v1",
                         api_key="test-only", timeout=10, omit_seed=False,
                         reasoning_effort=None, thinking="disabled", thinking_style="qwen",
                         token_field="max_completion_tokens")
        with mock.patch.object(generation, "request_json", return_value={"choices": []}) as request:
            generation.complete(args, [{"role": "user", "content": "prompt"}], 0)
        payload = request.call_args.args[1]
        self.assertIs(payload["enable_thinking"], False)
        self.assertNotIn("thinking", payload)
        self.assertEqual(payload["max_completion_tokens"], 100)

    def test_build_failure_classes_separate_special_tokens(self):
        self.assertEqual(generation.build_failure_class("error: expected unqualified-id before ‘<’ token\n<|im_end|>"),
                         "special_token_in_source")
        self.assertEqual(generation.build_failure_class("error: 'tidekv_last_status' was not declared"),
                         "compiler_error")
        self.assertEqual(generation.build_failure_class("undefined reference to `foo'"), "link_error")

    def test_build_source_bytes_match_recorded_hash(self):
        with tempfile.TemporaryDirectory() as temporary:
            out = Path(temporary)
            source = "int value;\n"
            with mock.patch.object(generation.subprocess, "run",
                                   return_value=SimpleNamespace(returncode=1)):
                attempt = generation.build(source, out, Path("harness/tidekv.h"), 0, "g++")
            source_bytes = (out / attempt["source"]).read_bytes()
            self.assertEqual(source_bytes, source.encode("utf-8"))
            self.assertEqual(hashlib.sha256(source_bytes).hexdigest(), attempt["source_sha256"])

    def test_empty_truncated_content_is_not_sent_to_compiler(self):
        with tempfile.TemporaryDirectory() as temporary:
            out = Path(temporary) / "sample"
            argv = ["generate", "--model", "test-model", "--family", "test",
                    "--out", str(out), "--repair-rounds", "2"]
            response = {"choices": [{"message": {"content": "", "reasoning_content": "thinking"},
                                     "finish_reason": "length"}],
                        "usage": {"completion_tokens_details": {"reasoning_tokens": 100}}}
            with mock.patch("sys.argv", argv), \
                    mock.patch.dict(os.environ, {"OPENAI_API_KEY": "test-only"}), \
                    mock.patch.object(generation, "complete", return_value=response) as complete, \
                    mock.patch.object(generation.subprocess, "run") as compile_run:
                self.assertEqual(generation.main(), 1)
            record = json.loads((out / "generation-record.json").read_text(encoding="utf-8"))
            self.assertEqual(record["status"], "TOKEN_LIMIT_NO_SOURCE")
            self.assertEqual(record["attempts"][0]["failure_class"], "empty_content")
            self.assertEqual(record["api_calls"][0]["reasoning_tokens"], 100)
            self.assertEqual(record["repair_rounds"], 0)
            self.assertEqual(complete.call_count, 1)
            compile_run.assert_not_called()

    def test_repair_api_error_preserves_prior_build_attempt(self):
        with tempfile.TemporaryDirectory() as temporary:
            out = Path(temporary) / "sample"
            argv = ["generate", "--model", "test-model", "--family", "test",
                    "--out", str(out), "--repair-rounds", "1"]
            response = {"choices": [{"message": {"content": "int value;"}}]}
            failed = {"round": 0, "returncode": 1, "library": None,
                      "library_sha256": None, "build_log": "build.log",
                      "failure_class": "compiler_error"}
            with mock.patch("sys.argv", argv), \
                    mock.patch.dict(os.environ, {"OPENAI_API_KEY": "test-only"}), \
                    mock.patch.object(generation, "complete", side_effect=[response, TimeoutError("late")]), \
                    mock.patch.object(generation, "build", return_value=failed), \
                    mock.patch.object(Path, "read_text", return_value="error: broken"):
                self.assertEqual(generation.main(), 1)
            record = json.loads((out / "generation-record.json").read_text(encoding="utf-8"))
            self.assertEqual(record["status"], "REPAIR_API_ERROR")
            self.assertEqual(record["failure_stage"], "repair_api")
            self.assertEqual(len(record["attempts"]), 1)
            self.assertEqual(record["repair_log_evidence"]["full_log"], "build.log")

    def test_long_compiler_log_is_truncated_only_in_repair_prompt(self):
        with tempfile.TemporaryDirectory() as temporary:
            out = Path(temporary) / "sample"
            argv = ["generate", "--model", "test-model", "--family", "test",
                    "--out", str(out), "--repair-rounds", "1"]
            response = {"choices": [{"message": {"content": "int value;"}}]}
            failed = {"round": 0, "returncode": 1, "library": None,
                      "library_sha256": None, "build_log": "build.log",
                      "failure_class": "compiler_error"}
            passed = {"round": 1, "returncode": 0, "library": "libtidekv.so",
                      "library_sha256": "a" * 64, "build_log": "build.log"}
            full_log = "FIRST_DIAGNOSTIC\n" + ("x" * 30000) + "\nLAST_DIAGNOSTIC\n"

            def fake_build(source, output, header, round_index, compiler):
                if round_index == 0:
                    (output / "build.log").write_text(full_log, encoding="utf-8")
                    return failed
                return passed

            with mock.patch("sys.argv", argv), \
                    mock.patch.dict(os.environ, {"OPENAI_API_KEY": "test-only"}), \
                    mock.patch.object(generation, "complete", return_value=response) as complete, \
                    mock.patch.object(generation, "build", side_effect=fake_build):
                self.assertEqual(generation.main(), 0)
            repair_content = complete.call_args_list[1].args[1][2]["content"]
            self.assertIn("FIRST_DIAGNOSTIC", repair_content)
            self.assertIn("LAST_DIAGNOSTIC", repair_content)
            self.assertLess(len(repair_content), 13000)
            self.assertEqual((out / "build.log").read_text(encoding="utf-8"), full_log)
            record = json.loads((out / "generation-record.json").read_text(encoding="utf-8"))
            self.assertEqual(hashlib.sha256((out / "prompt.txt").read_bytes()).hexdigest(),
                             record["prompt_sha256"])
            self.assertEqual(record["api_calls"][1]["repair_log"], {
                "full_log": "build.log", "original_chars": len(full_log),
                "included_chars": len(generation.repair_log_excerpt(full_log)[0]),
                "truncated": True,
            })
            self.assertEqual(record["repair_log_evidence"], record["api_calls"][1]["repair_log"])

    def test_api_error_records_provider_response(self):
        with tempfile.TemporaryDirectory() as temporary:
            out = Path(temporary) / "sample"
            argv = ["generate", "--model", "test-model", "--family", "test",
                    "--out", str(out), "--repair-rounds", "0"]
            error = urllib.error.HTTPError(
                "https://example.invalid", 429, "Too Many Requests", {},
                io.BytesIO(b'{"error":{"code":"insufficient_quota"}}'))
            error.provider_body = '{"error":{"code":"insufficient_quota"}}'
            error.retry_after = "1"
            with mock.patch("sys.argv", argv), \
                    mock.patch.dict(os.environ, {"OPENAI_API_KEY": "test-only"}), \
                    mock.patch.object(generation, "complete", side_effect=error):
                self.assertEqual(generation.main(), 1)
            record = json.loads((out / "generation-record.json").read_text(encoding="utf-8"))
            self.assertEqual(record["status"], "API_ERROR")
            self.assertEqual(record["http_status"], 429)
            self.assertEqual(record["provider_error"], error.provider_body)
            self.assertEqual(record["retry_after"], "1")

    def test_falsey_malformed_usage_is_rejected(self):
        for usage in (0, False, [], ""):
            with self.subTest(usage=usage), self.assertRaisesRegex(ValueError, "usage is malformed"):
                generation.response_details({"choices": [{"message": {"content": "source"}}],
                                             "usage": usage})
        for details in (0, False, [], ""):
            with self.subTest(details=details), self.assertRaisesRegex(ValueError, "usage is malformed"):
                generation.response_details({
                    "choices": [{"message": {"content": "source"}}],
                    "usage": {"completion_tokens_details": details},
                })

    def test_huge_token_usage_is_recorded_without_losing_generation_record(self):
        with tempfile.TemporaryDirectory() as temporary:
            out = Path(temporary) / "sample"
            argv = ["generate", "--model", "test-model", "--family", "test",
                    "--out", str(out), "--repair-rounds", "0"]
            response = {"choices": [{"message": {"content": "int value;"}}],
                        "usage": {"total_tokens": 10 ** 1000}}
            with mock.patch("sys.argv", argv), \
                    mock.patch.dict(os.environ, {"OPENAI_API_KEY": "test-only"}), \
                    mock.patch.object(generation, "complete", return_value=response), \
                    mock.patch.object(generation, "build") as build:
                self.assertEqual(generation.main(), 1)
            record = json.loads((out / "generation-record.json").read_text(encoding="utf-8"))
            self.assertEqual(record["status"], "API_ERROR")
            self.assertEqual(record["failure_stage"], "provider_response")
            self.assertIn("total_tokens is invalid", record["error"])
            self.assertTrue((out / "qwen-new-response-00.json").is_file())
            build.assert_not_called()

    def test_nonzero_functional_evaluator_cannot_pass_with_true_oracle(self):
        with tempfile.TemporaryDirectory() as temporary:
            out = Path(temporary) / "sample"
            argv = ["generate", "--model", "test-model", "--family", "test",
                    "--out", str(out), "--repair-rounds", "0", "--functional"]
            response = {"choices": [{"message": {"content": "int value;"}}]}
            attempt = {"round": 0, "returncode": 0, "library": "libtidekv.so",
                       "library_sha256": "a" * 64, "build_log": "build.log"}

            def fake_run(command, **kwargs):
                functional = out / "functional"
                functional.mkdir()
                (functional / "run-record.json").write_text(json.dumps({
                    "l1_pass": True, "l2_pass": True, "l3_pass": True,
                    "first_failing_invariant": None,
                }), encoding="utf-8")
                return SimpleNamespace(returncode=1, stdout="evaluator failed", stderr="")

            with mock.patch("sys.argv", argv), \
                    mock.patch.dict(os.environ, {"OPENAI_API_KEY": "test-only"}), \
                    mock.patch.object(generation, "complete", return_value=response), \
                    mock.patch.object(generation, "build", return_value=attempt), \
                    mock.patch.object(generation.subprocess, "run", side_effect=fake_run):
                self.assertEqual(generation.main(), 1)
            record = json.loads((out / "generation-record.json").read_text(encoding="utf-8"))
            self.assertEqual(record["status"], "HARNESS_ERROR")
            self.assertEqual(record["functional"]["returncode"], 1)
            self.assertEqual(record["functional"]["failure_stage"], "evaluator_nonzero")
            self.assertIs(record["functional"]["l3_pass"], True)

    def test_provider_numeric_overflow_is_rejected_with_raw_body(self):
        payloads = (
            b'{"choices":[{"message":{"content":"source"}}],"usage":{"total_tokens":'
            + b"1" * 5000 + b"}}",
            b'{"choices":[{"message":{"content":"source"}}],"usage":{"total_tokens":1e999}}',
            b'{"choices":[{"message":{"content":"source"}}],"usage":{"total_tokens":NaN}}',
        )
        for payload in payloads:
            with self.subTest(payload=payload[:80]):
                response = mock.MagicMock()
                response.__enter__.return_value = response
                response.read.return_value = payload
                with mock.patch.object(generation.urllib.request, "urlopen", return_value=response):
                    with self.assertRaises(ValueError) as raised:
                        generation.request_json("https://example.invalid", {}, "test", 10)
                self.assertEqual(raised.exception.provider_body, payload.decode("utf-8"))

    def test_provider_duplicate_keys_are_rejected_with_raw_body(self):
        payload = b'{"choices":[{"message":{"content":"source","content":"other"}}]}'
        response = mock.MagicMock()
        response.__enter__.return_value = response
        response.read.return_value = payload
        with mock.patch.object(generation.urllib.request, "urlopen", return_value=response):
            with self.assertRaisesRegex(ValueError, "duplicate provider response key") as raised:
                generation.request_json("https://example.invalid", {}, "test", 10)
        self.assertEqual(raised.exception.provider_body, payload.decode("utf-8"))

    def test_provider_parse_error_preserves_generation_record(self):
        with tempfile.TemporaryDirectory() as temporary:
            out = Path(temporary) / "sample"
            argv = ["generate", "--model", "test-model", "--family", "test",
                    "--out", str(out), "--repair-rounds", "0"]
            error = ValueError("provider response integer exceeds safety limit")
            error.provider_body = '{"usage":{"total_tokens":' + "1" * 5000 + "}"
            with mock.patch("sys.argv", argv), \
                    mock.patch.dict(os.environ, {"OPENAI_API_KEY": "test-only"}), \
                    mock.patch.object(generation, "complete", side_effect=error), \
                    mock.patch.object(generation, "build") as build:
                self.assertEqual(generation.main(), 1)
            record = json.loads((out / "generation-record.json").read_text(encoding="utf-8"))
            self.assertEqual(record["status"], "API_ERROR")
            self.assertEqual(record["failure_stage"], "generation_api")
            self.assertEqual(record["provider_error"], error.provider_body)
            build.assert_not_called()

    def test_token_total_rejects_incomplete_and_overflowing_usage(self):
        self.assertEqual(generation.token_total([{"total_tokens": 7}, {"total_tokens": 5}]), 12)
        self.assertIsNone(generation.token_total([{"total_tokens": 7}, {"total_tokens": None}]))
        self.assertIsNone(generation.token_total([{"total_tokens": 1e308}, {"total_tokens": 1e308}]))
        self.assertIsNone(generation.token_total([]))

    def test_zero_returncode_functional_evaluator_rejects_worker_failure(self):
        with tempfile.TemporaryDirectory() as temporary:
            out = Path(temporary) / "sample"
            argv = ["generate", "--model", "test-model", "--family", "test",
                    "--out", str(out), "--repair-rounds", "0", "--functional"]
            response = {"choices": [{"message": {"content": "int value;"}}]}
            attempt = {"round": 0, "returncode": 0, "library": "libtidekv.so",
                       "library_sha256": "a" * 64, "build_log": "build.log"}

            def fake_run(command, **kwargs):
                functional = out / "functional"
                functional.mkdir()
                (functional / "run-record.json").write_text(json.dumps({
                    "l1_pass": True, "l2_pass": True, "l3_pass": True,
                    "first_failing_invariant": None,
                }), encoding="utf-8")
                (functional / "verify.log").write_text(json.dumps({
                    "event": "worker_exit", "mode": "verify", "returncode": -6,
                }) + "\n", encoding="utf-8")
                return SimpleNamespace(returncode=0, stdout="", stderr="")

            with mock.patch("sys.argv", argv), \
                    mock.patch.dict(os.environ, {"OPENAI_API_KEY": "test-only"}), \
                    mock.patch.object(generation, "complete", return_value=response), \
                    mock.patch.object(generation, "build", return_value=attempt), \
                    mock.patch.object(generation.subprocess, "run", side_effect=fake_run):
                self.assertEqual(generation.main(), 1)
            record = json.loads((out / "generation-record.json").read_text(encoding="utf-8"))
            self.assertEqual(record["status"], "FUNCTIONAL_FAIL")
            self.assertEqual(record["functional"]["returncode"], 0)
            self.assertEqual(record["functional"]["failure_stage"], "worker_signal")

    def test_malformed_provider_response_is_recorded(self):
        with tempfile.TemporaryDirectory() as temporary:
            out = Path(temporary) / "sample"
            argv = ["generate", "--model", "test-model", "--family", "test",
                    "--out", str(out), "--repair-rounds", "0"]
            response = {"choices": [{"message": {"content": 7}}]}
            with mock.patch("sys.argv", argv), \
                    mock.patch.dict(os.environ, {"OPENAI_API_KEY": "test-only"}), \
                    mock.patch.object(generation, "complete", return_value=response), \
                    mock.patch.object(generation, "build") as build:
                self.assertEqual(generation.main(), 1)
            record = json.loads((out / "generation-record.json").read_text(encoding="utf-8"))
            self.assertEqual(record["status"], "API_ERROR")
            self.assertEqual(record["failure_stage"], "provider_response")
            self.assertTrue((out / "qwen-new-response-00.json").is_file())
            build.assert_not_called()

    def test_build_timeout_is_recorded_as_harness_error(self):
        with tempfile.TemporaryDirectory() as temporary:
            out = Path(temporary) / "sample"
            argv = ["generate", "--model", "test-model", "--family", "test",
                    "--out", str(out), "--repair-rounds", "0"]
            response = {"choices": [{"message": {"content": "int value;"}}]}
            with mock.patch("sys.argv", argv), \
                    mock.patch.dict(os.environ, {"OPENAI_API_KEY": "test-only"}), \
                    mock.patch.object(generation, "complete", return_value=response), \
                    mock.patch.object(generation, "build",
                                      side_effect=generation.subprocess.TimeoutExpired("g++", 180)):
                self.assertEqual(generation.main(), 1)
            record = json.loads((out / "generation-record.json").read_text(encoding="utf-8"))
            self.assertEqual(record["status"], "HARNESS_ERROR")
            self.assertEqual(record["failure_stage"], "build_harness")
            self.assertEqual(record["attempts"], [])

    def test_functional_timeout_is_recorded_as_harness_error(self):
        with tempfile.TemporaryDirectory() as temporary:
            out = Path(temporary) / "sample"
            argv = ["generate", "--model", "test-model", "--family", "test",
                    "--out", str(out), "--repair-rounds", "0", "--functional"]
            response = {"choices": [{"message": {"content": "int value;"}}]}
            attempt = {"round": 0, "returncode": 0, "library": "libtidekv.so",
                       "library_sha256": "a" * 64, "build_log": "build.log"}
            with mock.patch("sys.argv", argv), \
                    mock.patch.dict(os.environ, {"OPENAI_API_KEY": "test-only"}), \
                    mock.patch.object(generation, "complete", return_value=response), \
                    mock.patch.object(generation, "build", return_value=attempt), \
                    mock.patch.object(generation.subprocess, "run", side_effect=
                                      generation.subprocess.TimeoutExpired("run.py", 180)):
                self.assertEqual(generation.main(), 1)
            record = json.loads((out / "generation-record.json").read_text(encoding="utf-8"))
            self.assertEqual(record["status"], "HARNESS_ERROR")
            self.assertEqual(record["functional"]["failure_stage"], "evaluator_timeout")

    def test_malformed_functional_record_is_a_harness_error(self):
        with tempfile.TemporaryDirectory() as temporary:
            out = Path(temporary) / "sample"
            argv = ["generate", "--model", "test-model", "--family", "test",
                    "--out", str(out), "--repair-rounds", "0", "--functional"]
            response = {"choices": [{"message": {"content": "int value;"}}]}
            attempt = {"round": 0, "returncode": 0, "library": "libtidekv.so",
                       "library_sha256": "a" * 64, "build_log": "build.log"}

            def fake_run(command, **kwargs):
                functional = out / "functional"
                functional.mkdir()
                (functional / "run-record.json").write_text("{broken", encoding="utf-8")
                return SimpleNamespace(returncode=1, stdout="failed", stderr="")

            with mock.patch("sys.argv", argv), \
                    mock.patch.dict(os.environ, {"OPENAI_API_KEY": "test-only"}), \
                    mock.patch.object(generation, "complete", return_value=response), \
                    mock.patch.object(generation, "build", return_value=attempt), \
                    mock.patch.object(generation.subprocess, "run", side_effect=fake_run):
                self.assertEqual(generation.main(), 1)
            record = json.loads((out / "generation-record.json").read_text(encoding="utf-8"))
            self.assertEqual(record["status"], "HARNESS_ERROR")
            self.assertEqual(record["functional"]["failure_stage"], "functional_record")

    def test_provider_resource_exhaustion_is_not_retried(self):
        body = '{"error":{"code":"1113","message":"余额不足或无可用资源包,请充值。"}}'
        error = urllib.error.HTTPError("https://example.invalid", 429, "rate limited", {},
                                       io.BytesIO(body.encode("utf-8")))
        with mock.patch.object(generation.urllib.request, "urlopen", side_effect=error) as request, \
                mock.patch.object(generation.time, "sleep") as sleep:
            with self.assertRaises(urllib.error.HTTPError) as raised:
                generation.request_json("https://example.invalid", {}, "test", 10)
        self.assertEqual(raised.exception.code, 429)
        self.assertEqual(raised.exception.provider_body, body)
        self.assertEqual(request.call_count, 1)
        sleep.assert_not_called()

    def test_escaped_provider_resource_exhaustion_is_not_retried(self):
        body = r'{"error":{"code":"1113","message":"\u4f59\u989d\u4e0d\u8db3"}}'
        error = urllib.error.HTTPError(
            "https://example.invalid", 429, "rate limited", {},
            io.BytesIO(body.encode("utf-8")))
        with mock.patch.object(generation.urllib.request, "urlopen", side_effect=error) as request, \
                mock.patch.object(generation.time, "sleep") as sleep:
            with self.assertRaises(urllib.error.HTTPError) as raised:
                generation.request_json("https://example.invalid", {}, "test", 10)
        self.assertEqual(raised.exception.code, 429)
        self.assertEqual(raised.exception.provider_body, body)
        self.assertEqual(request.call_count, 1)
        sleep.assert_not_called()

    def test_transient_rate_limit_is_retried(self):
        error = urllib.error.HTTPError("https://example.invalid", 429, "rate limited", {},
                                       io.BytesIO(b'{"error":{"code":"rate_limit_exceeded"}}'))
        response = mock.MagicMock()
        response.__enter__.return_value = response
        response.read.return_value = b'{"ok": true}'
        with mock.patch.object(generation.urllib.request, "urlopen",
                               side_effect=[error, response]) as request, \
                mock.patch.object(generation.time, "sleep") as sleep:
            self.assertEqual(generation.request_json("https://example.invalid", {}, "test", 10),
                             {"ok": True})
        self.assertEqual(request.call_count, 2)
        sleep.assert_called_once_with(1)

    def test_main_reads_provider_key_from_named_environment_variable(self):
        with tempfile.TemporaryDirectory() as temporary:
            out = Path(temporary) / "sample"
            argv = ["generate", "--model", "test-model", "--model-version", "test-revision",
                    "--family", "test", "--out", str(out), "--repair-rounds", "0",
                    "--api-key-env", "DEEPSEEK_API_KEY", "--provider", "deepseek"]
            response = {"choices": [{"message": {"content": "int value;"}}]}
            attempt = {"round": 0, "returncode": 0, "library": "libtidekv.so",
                       "library_sha256": "a" * 64, "build_log": "build.log"}
            with mock.patch("sys.argv", argv), \
                    mock.patch.dict(os.environ, {"DEEPSEEK_API_KEY": "test-only"}), \
                    mock.patch.object(generation, "complete", return_value=response) as complete, \
                    mock.patch.object(generation, "build", return_value=attempt):
                self.assertEqual(generation.main(), 0)
            self.assertEqual(complete.call_args.args[0].api_key, "test-only")
            record = json.loads((out / "generation-record.json").read_text(encoding="utf-8"))
            self.assertEqual(record["provider"], "deepseek")
            self.assertEqual(record["api_key_env"], "DEEPSEEK_API_KEY")

    def test_api_runner_passes_secret_only_through_environment(self):
        with tempfile.TemporaryDirectory() as temporary:
            out = Path(temporary)
            args = SimpleNamespace(
                out=out, model="test-model", model_version="revision", family="test",
                provider="deepseek", base_url="https://example.invalid/v1",
                api_key_env="DEEPSEEK_API_KEY", temperature=0.2, repair_rounds=0,
                max_tokens=100, token_field="max_tokens", timeout=10,
                compiler="g++", reasoning=False, reasoning_effort=None,
                thinking=None, thinking_style="deepseek", omit_seed=False)

            def fake_run(command, **kwargs):
                sample = out / "B-complete" / "seed-11"
                sample.mkdir(parents=True)
                (sample / "generation-record.json").write_text(
                    json.dumps({"status": "BUILD_PASS"}), encoding="utf-8")
                self.assertNotIn("test-only", " ".join(command))
                self.assertEqual(kwargs["env"]["DEEPSEEK_API_KEY"], "test-only")
                return SimpleNamespace(returncode=0, stdout="", stderr="")

            with mock.patch.dict(os.environ, {"DEEPSEEK_API_KEY": "test-only"}), \
                    mock.patch.object(runner.subprocess, "run", side_effect=fake_run):
                result = runner.run_sample(args, "B-complete.md", 11)
            self.assertEqual(result["status"], "BUILD_PASS")
            self.assertIn("--api-key-env", result["command"])

    def test_main_passes_environment_key_to_request(self):
        with tempfile.TemporaryDirectory() as temporary:
            out = Path(temporary) / "sample"
            argv = ["generate", "--model", "test-model", "--model-version", "test-revision",
                    "--family", "test", "--out", str(out), "--repair-rounds", "0"]
            response = {"choices": [{"message": {"content": "int value;"}}]}
            attempt = {"round": 0, "returncode": 0, "library": "libtidekv.so",
                       "library_sha256": "a" * 64, "build_log": "build.log"}
            with mock.patch("sys.argv", argv), \
                    mock.patch.dict(os.environ, {"OPENAI_API_KEY": "test-only"}), \
                    mock.patch.object(generation, "complete", return_value=response) as complete, \
                    mock.patch.object(generation, "build", return_value=attempt):
                self.assertEqual(generation.main(), 0)
            self.assertEqual(complete.call_args.args[0].api_key, "test-only")
            record = json.loads((out / "generation-record.json").read_text(encoding="utf-8"))
            self.assertEqual(record["status"], "BUILD_PASS")
        self.assertEqual(record["model_version"], "test-revision")


if __name__ == "__main__":
    unittest.main()
