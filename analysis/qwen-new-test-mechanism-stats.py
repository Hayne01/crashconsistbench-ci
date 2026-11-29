import contextlib
import importlib.util
import io
import json
import math
import tempfile
import unittest
from pathlib import Path
from unittest import mock


MODULE_PATH = Path(__file__).with_name("qwen-new-mechanism-stats.py")
SPEC = importlib.util.spec_from_file_location("qwen_new_mechanism_stats", MODULE_PATH)
stats = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(stats)


def implementation(identity="impl-1", model="model-a", spec="N", family="family-a"):
    return {
        "implementation_id": identity,
        "family": family,
        "model": model,
        "spec": spec,
        "implementation_sha256": identity.ljust(64, "0")[:64],
        "cells": {
            "000": {"strict_pass": True, "any_pass": True, "technical_repeats": 5},
            "100": {"strict_pass": False, "any_pass": True, "technical_repeats": 5},
            "010": {"strict_pass": True, "any_pass": True, "technical_repeats": 5},
            "001": {"strict_pass": True, "any_pass": True, "technical_repeats": 5},
            "110": {"strict_pass": False, "any_pass": True, "technical_repeats": 5},
            "101": {"strict_pass": True, "any_pass": True, "technical_repeats": 5},
            "011": {"strict_pass": True, "any_pass": True, "technical_repeats": 5},
            "111": {"strict_pass": False, "any_pass": True, "technical_repeats": 5},
        },
    }


def write_jsonl(path, rows):
    path.write_text("".join(json.dumps(row) + "\n" for row in rows), encoding="utf-8")


def primary_spec():
    return {
        "status": "prespecified",
        "primary_tests": [
            {"test_id": "knowledge_probe_subgroup", "method": "paired_wilcoxon", "pairs": [
                {"implementation_id": "k1", "control": False, "intervention": True},
                {"implementation_id": "k2", "control": True, "intervention": True},
                {"implementation_id": "k3", "control": False, "intervention": True},
            ]},
            {"test_id": "I1_repair", "method": "paired_wilcoxon", "pairs": [
                {"implementation_id": "i1", "control": False, "intervention": True},
                {"implementation_id": "i2", "control": False, "intervention": False},
                {"implementation_id": "i3", "control": True, "intervention": True},
            ]},
            {"test_id": "three_way_interaction", "method": "three_way_cluster_sign_flip"},
        ],
    }


class DescriptiveTests(unittest.TestCase):
    def test_hand_calculated_binary_statistics(self):
        result = stats.binary_summary([True, False, True, False])
        self.assertEqual(result["n_independent_implementations"], 4)
        self.assertEqual(result["pass_n"], 2)
        self.assertEqual(result["pass_proportion"], 0.5)
        self.assertAlmostEqual(result["mean"], 0.5)
        self.assertAlmostEqual(result["sample_sd"], math.sqrt(1 / 3))
        self.assertAlmostEqual(result["wilson_95_ci"][0], 0.15003898915214947)
        self.assertAlmostEqual(result["wilson_95_ci"][1], 0.8499610108478505)

    def test_known_wilson_interval(self):
        low, high = stats.wilson_interval(5, 10)
        self.assertAlmostEqual(low, 0.236593090512564)
        self.assertAlmostEqual(high, 0.763406909487436)

    def test_sd_undefined_for_one_implementation(self):
        self.assertIsNone(stats.binary_summary([True])["sample_sd"])

    def test_summary_never_counts_technical_repeats(self):
        rows = [implementation("a"), implementation("b")]
        rows[1]["cells"]["100"]["strict_pass"] = True
        for row in rows:
            for cell in stats.CELLS:
                row["cells"][cell]["technical_repeats"] = 5
        result = stats.summarize_implementations(rows)
        group = result["groups"][0]
        self.assertEqual(group["n_independent_implementations"], 2)
        cell = group["strict_pass"]["100"]
        self.assertEqual(cell["n_independent_implementations"], 2)
        self.assertEqual(cell["pass_n"], 1)
        self.assertEqual(cell["pass_proportion"], 0.5)
        self.assertEqual(group["any_pass"]["100"]["pass_proportion"], 1.0)
        self.assertEqual(group["strict_failure"]["100"]["pass_n"], 1)
        self.assertEqual(group["strict_failure"]["100"]["pass_proportion"], 0.5)

    def test_missing_optional_any_pass_is_not_imputed(self):
        rows = [implementation("a"), implementation("b")]
        del rows[1]["cells"]["100"]["any_pass"]
        result = stats.summarize_implementations(rows)
        cell = result["groups"][0]["any_pass"]["100"]
        self.assertEqual(cell["status"], "not_reported")
        self.assertEqual(cell["observed_n"], 1)
        self.assertEqual(cell["missing_n"], 1)
        self.assertNotIn("pass_proportion", cell)

    def test_build_summary_is_intention_to_treat(self):
        rows = [implementation("a"), implementation("b")]
        rows[0]["build_pass"] = False
        rows[1]["build_pass"] = True
        group = stats.summarize_implementations(rows)["groups"][0]
        result = group["build_pass_intention_to_treat"]
        self.assertEqual(result["n_independent_implementations"], 2)
        self.assertEqual(result["pass_proportion"], 0.5)
        self.assertEqual(group["n_build_failures_excluded_from_crash"], 1)
        self.assertEqual(group["n_independent_implementations"], 1)
        self.assertEqual(group["strict_pass"]["100"]["pass_n"], 0)


class ContrastAndBootstrapTests(unittest.TestCase):
    def test_hand_calculated_three_way_contrasts(self):
        values = [0.0, 0.4, 0.3, 0.2, 0.5, 0.6, 0.7, 0.8]
        means = dict(zip(stats.CELLS, values))
        self.assertAlmostEqual(sum(stats.PROTOCOL_CONTRAST[c] * v for c, v in means.items()), -0.1)
        self.assertEqual(stats.PROTOCOL_CONTRAST["111"], 1)
        self.assertEqual(sum(stats.PROTOCOL_CONTRAST.values()), 0)

    def test_contrast_from_complete_binary_implementations(self):
        rows = [implementation("a"), implementation("b")]
        # a: W-only pass; b: M-only pass.  The failure-risk contrast is -1 for each.
        for cell in stats.CELLS:
            rows[0]["cells"][cell]["strict_pass"] = cell == "100"
            rows[1]["cells"][cell]["strict_pass"] = cell == "010"
        self.assertEqual(stats.contrast_estimate(rows, stats.PROTOCOL_CONTRAST, "strict_failure"), -1.0)
        self.assertEqual(stats.contrast_estimate([rows[0]], stats.PROTOCOL_CONTRAST, "strict_failure"), -1.0)
        self.assertEqual(stats.contrast_estimate([rows[1]], stats.PROTOCOL_CONTRAST, "strict_failure"), -1.0)

    def test_cluster_bootstrap_reproducible(self):
        rows = [implementation("a"), implementation("b"), implementation("c")]
        first = stats.cluster_bootstrap(rows, stats.PROTOCOL_CONTRAST, iterations=257, seed=19)
        second = stats.cluster_bootstrap(rows, stats.PROTOCOL_CONTRAST, iterations=257, seed=19)
        self.assertEqual(first, second)
        self.assertEqual(first["n_clusters"], 3)
        self.assertEqual(first["iterations"], 257)
        self.assertEqual(first["resampling_unit"], "all eight cells of one implementation resampled together")
        self.assertLessEqual(first["percentile_95_ci"][0], first["percentile_95_ci"][1])

    def test_percentile_linear_interpolation(self):
        self.assertEqual(stats.percentile([0, 10], 0.5), 5)
        self.assertEqual(stats.percentile([3, 1, 2], 0), 1)
        self.assertEqual(stats.percentile([3, 1, 2], 1), 3)

    def test_exact_cluster_sign_flip_hand_value(self):
        first = implementation("a")
        second = implementation("b")
        for cell in stats.CELLS:
            first["cells"][cell]["strict_pass"] = cell == "100"
            second["cells"][cell]["strict_pass"] = cell == "100"
        result = stats.cluster_sign_flip_p([first, second], stats.PROTOCOL_CONTRAST)
        self.assertEqual(result["n_permutations"], 4)
        self.assertEqual(result["p_value"], 0.5)

    def test_monte_carlo_sign_flip_reproducible(self):
        rows = [implementation(str(index)) for index in range(17)]
        first = stats.cluster_sign_flip_p(rows, stats.PROTOCOL_CONTRAST, permutations=101, seed=7)
        second = stats.cluster_sign_flip_p(rows, stats.PROTOCOL_CONTRAST, permutations=101, seed=7)
        self.assertEqual(first, second)
        self.assertIn("Monte Carlo", first["method"])

    def test_three_way_uses_protocol_failure_risk_contrast(self):
        result = stats.three_way_analysis([implementation("a"), implementation("b")], 101, 101, 3)
        primary = result["primary_contrast"]
        self.assertEqual(primary["contrast_id"], "protocol_three_way_risk_difference")
        self.assertEqual(primary["outcome"], "strict_failure")
        self.assertEqual(primary["coefficients_WMP_order"], stats.PROTOCOL_CONTRAST)
        self.assertEqual(primary["estimate"], 1.0)
        self.assertEqual(primary["coefficient_sum"], 0)
        self.assertNotIn("secondary_conventional_interaction", result)
        self.assertNotIn("baseline_dependence_warning", primary)

    def test_analyze_keeps_model_spec_estimates_separate(self):
        rows = [implementation("a", model="model-a", spec="N"),
                implementation("b", model="model-b", spec="F")]
        result = stats.analyze(rows, bootstrap_iterations=31, sign_flip_permutations=31, seed=3)
        self.assertEqual(result["three_way"]["primary_estimand_unit"], "model_configuration x specification")
        groups = result["three_way"]["by_model_spec"]
        self.assertEqual([(item["model"], item["spec"]) for item in groups],
                         [("model-a", "N"), ("model-b", "F")])
        self.assertTrue(all(item["n_independent_implementations"] == 1 for item in groups))
        self.assertIn("pooled_sensitivity", result["three_way"])
        self.assertIn("not a substitute", result["three_way"]["pooled_note"])


class PairedAndHolmTests(unittest.TestCase):
    def test_wilcoxon_hand_normal_approximation(self):
        pairs = [{"implementation_id": str(index), "control": 0, "intervention": value}
                 for index, value in enumerate([1, 2, 3, 4, 5])]
        result = stats.paired_wilcoxon(pairs)
        self.assertEqual(result["w_plus"], 15)
        self.assertEqual(result["w_minus"], 0)
        self.assertAlmostEqual(result["z"], 7 / math.sqrt(13.75))
        self.assertAlmostEqual(result["p_value"], math.erfc((7 / math.sqrt(13.75)) / math.sqrt(2)))
        self.assertEqual(result["rank_biserial"], 1)

    def test_wilcoxon_tie_correction_for_boolean_pairs(self):
        pairs = [
            {"implementation_id": "a", "control": False, "intervention": True},
            {"implementation_id": "b", "control": True, "intervention": False},
            {"implementation_id": "c", "control": False, "intervention": True},
            {"implementation_id": "d", "control": True, "intervention": False},
        ]
        result = stats.paired_wilcoxon(pairs)
        self.assertEqual(result["w_plus"], 5)
        self.assertEqual(result["w_minus"], 5)
        self.assertAlmostEqual(result["null_variance"], 6.25)
        self.assertAlmostEqual(result["tie_correction"], 1.25)
        self.assertEqual(result["p_value"], 1.0)

    def test_wilcoxon_zero_differences(self):
        result = stats.paired_wilcoxon([
            {"implementation_id": "a", "control": True, "intervention": True},
            {"implementation_id": "b", "control": False, "intervention": False},
        ])
        self.assertEqual(result["n_nonzero_differences"], 0)
        self.assertEqual(result["p_value"], 1.0)

    def test_wilcoxon_rejects_duplicate_pair_id(self):
        with self.assertRaisesRegex(stats.InputError, "duplicate implementation_id"):
            stats.paired_wilcoxon([
                {"implementation_id": "a", "control": 0, "intervention": 1},
                {"implementation_id": "a", "control": 1, "intervention": 0},
            ])

    def test_holm_hand_values_and_monotonicity(self):
        result = stats.holm_adjust([
            {"test_id": "a", "p_value": 0.01},
            {"test_id": "b", "p_value": 0.04},
            {"test_id": "c", "p_value": 0.03},
        ])
        self.assertEqual([item["p_value_holm"] for item in result], [0.03, 0.06, 0.06])
        capped = stats.holm_adjust([{"test_id": "a", "p_value": 0.9}, {"test_id": "b", "p_value": 0.8}])
        self.assertEqual([item["p_value_holm"] for item in capped], [1.0, 1.0])

    def test_three_prespecified_tests_receive_holm(self):
        result = stats.run_primary_tests(primary_spec(), [implementation("a"), implementation("b")], 101, 101, 3)
        self.assertEqual(len(result["tests"]), 3)
        self.assertEqual(len(result["holm"]), 3)
        self.assertEqual({item["test_id"] for item in result["tests"]}, set(stats.PRIMARY_TEST_IDS))
        interaction = next(item for item in result["tests"] if item["test_id"] == "three_way_interaction")
        self.assertEqual(interaction["outcome"], "strict_failure")
        self.assertEqual(interaction["contrast_id"], "protocol_three_way_risk_difference")
        for test in result["tests"]:
            self.assertIn("p_value_holm", test)

    def test_missing_primary_test_family_is_rejected(self):
        spec = primary_spec()
        spec["primary_tests"].pop()
        with self.assertRaisesRegex(stats.InputError, "exactly the three prespecified IDs"):
            stats.run_primary_tests(spec, [implementation()], 10, 10, 1)

    def test_paired_method_never_uses_mann_whitney(self):
        result = stats.paired_wilcoxon([
            {"implementation_id": "a", "control": False, "intervention": True},
            {"implementation_id": "b", "control": True, "intervention": False},
        ])
        self.assertIn("Wilcoxon", result["method"])
        self.assertNotIn("Mann", result["method"])


class InputValidationTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.path = Path(self.tmp.name) / "implementations.jsonl"

    def tearDown(self):
        self.tmp.cleanup()

    def read(self, rows):
        write_jsonl(self.path, rows)
        return stats.read_implementations(self.path)

    def test_duplicate_implementation_id_rejected(self):
        with self.assertRaisesRegex(stats.InputError, "duplicate implementation_id"):
            self.read([implementation("same"), implementation("same")])

    def test_duplicate_source_hash_rejected_as_technical_repeat(self):
        rows = [implementation("a"), implementation("b")]
        rows[1]["implementation_sha256"] = rows[0]["implementation_sha256"]
        with self.assertRaisesRegex(stats.InputError, "technical repeats cannot increase n"):
            self.read(rows)

    def test_explicit_technical_repeat_row_rejected(self):
        row = implementation("repeat")
        row["technical_repeat_of"] = "original"
        with self.assertRaisesRegex(stats.InputError, "technical repeat row is not allowed"):
            self.read([row])

    def test_duplicate_generation_unit_rejected(self):
        rows = [implementation("a"), implementation("b")]
        rows[0]["generation_seed"] = 11
        rows[1]["generation_seed"] = 11
        with self.assertRaisesRegex(stats.InputError, "duplicate generation unit"):
            self.read(rows)

    def test_missing_factorial_cell_rejected(self):
        row = implementation()
        del row["cells"]["101"]
        with self.assertRaisesRegex(stats.InputError, "incomplete factorial grid"):
            self.read([row])

    def test_extra_factorial_cell_rejected(self):
        row = implementation()
        row["cells"]["WMP"] = {"strict_pass": True}
        with self.assertRaisesRegex(stats.InputError, "incomplete factorial grid"):
            self.read([row])

    def test_integer_is_not_a_boolean_outcome(self):
        row = implementation()
        row["cells"]["100"]["strict_pass"] = 1
        with self.assertRaisesRegex(stats.InputError, "JSON boolean"):
            self.read([row])

    def test_null_and_not_evaluated_are_not_pass(self):
        for value in (None, "not_evaluated", "not evaluated", "pending"):
            with self.subTest(value=value):
                row = implementation()
                row["cells"]["111"]["strict_pass"] = value
                with self.assertRaisesRegex(stats.InputError, "JSON boolean"):
                    self.read([row])

    def test_explicit_not_evaluated_status_rejected(self):
        row = implementation()
        row["cells"]["111"]["evaluation_status"] = "not_evaluated"
        with self.assertRaisesRegex(stats.InputError, "not evaluated/missing"):
            self.read([row])

    def test_wrong_technical_repeat_count_rejected(self):
        row = implementation()
        row["cells"]["100"]["technical_repeats"] = 4
        with self.assertRaisesRegex(stats.InputError, "exactly 5"):
            self.read([row])

    def test_invalid_any_pass_rejected(self):
        row = implementation()
        row["cells"]["111"]["any_pass"] = "yes"
        with self.assertRaisesRegex(stats.InputError, "JSON boolean"):
            self.read([row])

    def test_invalid_spec_rejected(self):
        row = implementation()
        row["spec"] = "A"
        with self.assertRaisesRegex(stats.InputError, "N/P/F"):
            self.read([row])

    def test_all_build_failures_are_not_crash_evaluated(self):
        row = implementation()
        row["build_pass"] = False
        group = stats.summarize_implementations([row])["groups"][0]
        self.assertEqual(group["strict_pass"]["000"]["status"], "not_evaluated")
        with self.assertRaisesRegex(stats.InputError, "no buildable implementations"):
            stats.analyze([row])

    def test_empty_input_rejected(self):
        self.path.write_text("\n", encoding="utf-8")
        with self.assertRaisesRegex(stats.InputError, "no implementation rows"):
            stats.read_implementations(self.path)


class ManifestTests(unittest.TestCase):
    def test_template_is_complete_and_explicitly_unexecuted(self):
        manifest = stats.create_design_template()
        result = stats.validate_manifest(manifest)
        self.assertEqual(manifest["status"], "design_not_executed")
        self.assertEqual(len(manifest["models"]), 4)
        self.assertEqual(len({model["family"] for model in manifest["models"]}), 2)
        self.assertEqual(len(manifest["implementations"]), 120)
        self.assertEqual(result["n_implementation_units"], 120)
        self.assertEqual(result["execution_claim"], "none")
        self.assertTrue(all(row["status"] == "design_not_executed" for row in manifest["implementations"]))
        self.assertTrue(all(model["provider_revision"] is None for model in manifest["models"]))

    def test_template_passes_json_schema(self):
        import jsonschema
        manifest = stats.create_design_template()
        schema = json.loads(stats.SCHEMA_PATH.read_text(encoding="utf-8"))
        jsonschema.Draft202012Validator(schema).validate(manifest)

    def test_missing_model_spec_seed_unit_rejected(self):
        manifest = stats.create_design_template()
        manifest["implementations"].pop()
        with self.assertRaisesRegex(stats.InputError, "incomplete model/spec/seed grid"):
            stats.validate_manifest(manifest)

    def test_duplicate_implementation_rejected(self):
        manifest = stats.create_design_template()
        manifest["implementations"][1]["implementation_id"] = manifest["implementations"][0]["implementation_id"]
        with self.assertRaisesRegex(stats.InputError, "duplicate implementation_id"):
            stats.validate_manifest(manifest)

    def test_invalid_seed_rejected(self):
        manifest = stats.create_design_template()
        manifest["implementations"][0]["seed"] = 12
        with self.assertRaisesRegex(stats.InputError, "expected one of"):
            stats.validate_manifest(manifest)

    def test_one_family_rejected(self):
        manifest = stats.create_design_template()
        for model in manifest["models"]:
            model["family"] = "one-family"
        for row in manifest["implementations"]:
            row["family"] = "one-family"
        with self.assertRaisesRegex(stats.InputError, "at least two distinct families"):
            stats.validate_manifest(manifest)

    def test_three_models_rejected(self):
        manifest = stats.create_design_template()
        manifest["models"] = manifest["models"][:3]
        with self.assertRaisesRegex(stats.InputError, "4-6 model configurations"):
            stats.validate_manifest(manifest)

    def test_design_counts_must_match_models_and_families(self):
        manifest = stats.create_design_template()
        manifest["generation_design"]["n_model_configurations"] = 5
        with self.assertRaisesRegex(stats.InputError, "does not match models"):
            stats.validate_manifest(manifest)

    def test_executed_manifest_requires_provider_revision(self):
        manifest = stats.create_design_template()
        manifest["status"] = "executed"
        for row in manifest["implementations"]:
            row["status"] = "generated"
        with self.assertRaisesRegex(stats.InputError, "provider_revision"):
            stats.validate_manifest(manifest)

    def test_executed_manifest_requires_complete_decoding_record(self):
        manifest = stats.create_design_template()
        manifest["status"] = "executed"
        for model in manifest["models"]:
            model["provider_revision"] = "revision-1"
            model["decoding"]["status"] = "executed"
            model["decoding"]["other_parameters"] = {"top_p": 1.0}
        for row in manifest["implementations"]:
            row["status"] = "generated"
        self.assertEqual(stats.validate_manifest(manifest)["status"], "valid")
        manifest["models"][0]["decoding"]["other_parameters"] = None
        with self.assertRaisesRegex(stats.InputError, "other_parameters"):
            stats.validate_manifest(manifest)

    def test_decoding_limit_and_required_parameters(self):
        manifest = stats.create_design_template()
        manifest["models"][0]["decoding"]["max_output_tokens"] = 40000
        with self.assertRaisesRegex(stats.InputError, "32768"):
            stats.validate_manifest(manifest)
        manifest = stats.create_design_template()
        del manifest["models"][0]["decoding"]["temperature"]
        with self.assertRaisesRegex(stats.InputError, "temperature"):
            stats.validate_manifest(manifest)


class OptionalAndPowerTests(unittest.TestCase):
    def test_missing_statsmodels_is_explicit_unavailable(self):
        with mock.patch.object(stats.importlib, "import_module", side_effect=ModuleNotFoundError("statsmodels")):
            result = stats.optional_mixed_effects([implementation()])
        self.assertEqual(result["status"], "explicit_unavailable")
        self.assertIn("statsmodels", result["optional_dependency_path"])
        self.assertIn("standard library", result["core_analysis_impact"])

    def test_core_analysis_still_runs_without_mixed_dependency(self):
        with mock.patch.object(stats.importlib, "import_module", side_effect=ModuleNotFoundError("statsmodels")):
            result = stats.analyze([implementation("a"), implementation("b")], primary_spec(), 51, 51, 5, True)
        self.assertEqual(result["summary"]["groups"][0]["n_independent_implementations"], 2)
        self.assertEqual(result["mixed_effects_logistic"]["status"], "explicit_unavailable")
        self.assertEqual(len(result["primary_tests"]["holm"]), 3)

    def test_power_simulation_reproducible_and_uses_icc(self):
        arguments = dict(build_rate=0.8, failure_rate=0.3, icc=0.2, mde=0.2,
                         alpha=0.05, power=0.8, replicates=40, max_n=20, seed=9)
        first = stats.power_simulation(**arguments)
        second = stats.power_simulation(**arguments)
        self.assertEqual(first, second)
        self.assertAlmostEqual(first["stage0_intention_to_treat_marginal_failure_probability"], 0.44)
        self.assertEqual(len(first["power_curve"]), 4)
        self.assertIn("ICC", first["assumptions"][2])
        self.assertIn("strict-failure", first["estimand"])
        lower_icc = stats.power_simulation(**{**arguments, "icc": 0.0})
        self.assertNotEqual(first["power_curve"], lower_icc["power_curve"])

    def test_power_nonidentifiable_cases(self):
        self.assertEqual(stats.power_simulation(0, 0.3, 0.2)["status"], "not_identifiable")
        self.assertEqual(stats.power_simulation(0.8, 0.3, 1)["status"], "not_identifiable")
        self.assertEqual(stats.power_simulation(0.1, 0, 0.2, mde=0.9)["status"], "not_identifiable")
        with self.assertRaisesRegex(stats.InputError, "strictly between"):
            stats.power_simulation(0.8, 0.3, 0.2, alpha=0)

    def test_power_inputs_are_validated(self):
        with self.assertRaisesRegex(stats.InputError, "probability"):
            stats.power_simulation(1.2, 0.3, 0.2)
        with self.assertRaisesRegex(stats.InputError, "replicates"):
            stats.power_simulation(0.8, 0.3, 0.2, replicates=0)


class CliTests(unittest.TestCase):
    def test_summarize_and_analyze_cli(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            input_path = root / "qwen-new-input.jsonl"
            rows = [implementation("a"), implementation("b")]
            rows[1]["cells"]["100"]["strict_pass"] = True
            write_jsonl(input_path, rows)
            summary_path = root / "qwen-new-summary.json"
            with contextlib.redirect_stdout(io.StringIO()):
                status = stats.main(["summarize", "--input", str(input_path), "--output", str(summary_path)])
            self.assertEqual(status, 0)
            self.assertEqual(json.loads(summary_path.read_text())["groups"][0]["strict_pass"]["100"]["pass_n"], 1)
            test_path = root / "qwen-new-tests.json"
            test_path.write_text(json.dumps(primary_spec()), encoding="utf-8")
            analysis_path = root / "qwen-new-analysis.json"
            with contextlib.redirect_stdout(io.StringIO()):
                status = stats.main([
                    "analyze", "--input", str(input_path), "--tests", str(test_path),
                    "--output", str(analysis_path), "--bootstrap-iterations", "51",
                    "--sign-flip-permutations", "51", "--mixed-effects",
                ])
            self.assertEqual(status, 0)
            result = json.loads(analysis_path.read_text())
            self.assertEqual(len(result["primary_tests"]["holm"]), 3)
            self.assertEqual(result["mixed_effects_logistic"]["status"], "explicit_unavailable")

    def test_invalid_cli_input_returns_two(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            input_path = root / "qwen-new-input.jsonl"
            row = implementation()
            row["cells"]["000"]["strict_pass"] = None
            write_jsonl(input_path, [row])
            error = io.StringIO()
            with contextlib.redirect_stderr(error):
                status = stats.main(["summarize", "--input", str(input_path),
                                     "--output", str(root / "qwen-new-output.json")])
            self.assertEqual(status, 2)
            self.assertIn("JSON boolean", error.getvalue())


if __name__ == "__main__":
    unittest.main()
