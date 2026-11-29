#!/usr/bin/env python3
"""Mechanism-study statistics with a standard-library-only primary analysis path.

Input is JSONL, one independently generated implementation per line.  Cell keys
are bits in W, M, P order: 000 (no fault), 100 (W), 010 (M), 001 (P), 110 (WM),
101 (WP), 011 (MP), 111 (WMP).  strict_pass means all five technical repeats
passed L3.  Technical repeats must already have been collapsed by the caller;
this module never turns repeat rows into additional independent observations.

The protocol-specified primary estimand is the zero-sum three-way risk difference
    Delta_3 = p111 - p110 - p101 - p011 + p100 + p010 + p001 - p000.
It is reported as protocol_three_way_risk_difference and is invariant to adding
the same baseline risk to all eight cells.

Paired tests use a two-sided Wilcoxon signed-rank normal approximation with
average ranks, tie correction, and continuity correction.  This is deliberate:
Boolean paired differences have tied absolute ranks, for which a tie-free
"exact" Wilcoxon null distribution would be incorrect.  Mann-Whitney is never
used for paired data.

The optional mixed-effects path imports statsmodels/pandas only when requested.
It uses a Laplace/VB Bayesian binomial mixed GLM (implementation random
intercept), not a silently substituted linear model.  A separate family random
intercept sensitivity fit is attempted when at least two families are present.
"""

import argparse
import hashlib
import importlib
import itertools
import json
import math
import random
import statistics
import sys
from collections import Counter, defaultdict
from datetime import datetime, timezone
from pathlib import Path
from statistics import NormalDist

ROOT = Path(__file__).resolve().parents[1]
SCHEMA_PATH = Path(__file__).with_name("qwen-new-cohort-manifest.schema.json")
PROTOCOL_PATH = ROOT / "protocol" / "qwen-new-mechanism-study.md"
SEEDS = (11, 29, 47, 83, 131, 179, 227, 281, 337, 389)
SPECS = ("N", "P", "F")
CELLS = ("000", "100", "010", "001", "110", "101", "011", "111")
BITS = {cell: tuple(int(bit) for bit in cell) for cell in CELLS}
PROTOCOL_CONTRAST = {
    "000": -1, "100": 1, "010": 1, "001": 1,
    "110": -1, "101": -1, "011": -1, "111": 1,
}
PRIMARY_TEST_IDS = ("knowledge_probe_subgroup", "I1_repair", "three_way_interaction")
PENDING_VALUES = ("", "pending", "not_evaluated", "not evaluated", None)


class InputError(ValueError):
    """A machine-readable input or analysis precondition failed."""


def _nonempty_string(value, location):
    if not isinstance(value, str) or not value.strip():
        raise InputError(f"{location}: expected a nonempty string")
    return value


def _boolean(value, location):
    if type(value) is not bool:  # bool is intentionally not interchangeable with 0/1.
        raise InputError(f"{location}: expected a JSON boolean, got {value!r}")
    return value


def _probability(value, location):
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise InputError(f"{location}: expected a finite probability")
    value = float(value)
    if not math.isfinite(value) or not 0 <= value <= 1:
        raise InputError(f"{location}: probability must be finite and in [0, 1]")
    return value


def read_json(path):
    try:
        return json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise InputError(f"{path}: {exc}") from exc


def read_implementations(path):
    """Read and strictly validate one-independent-implementation-per-line JSONL."""
    records = []
    try:
        with Path(path).open(encoding="utf-8") as handle:
            for line_number, line in enumerate(handle, 1):
                if not line.strip():
                    continue
                try:
                    value = json.loads(line)
                except ValueError as exc:
                    raise InputError(f"{path}:{line_number}: invalid JSON: {exc}") from exc
                if not isinstance(value, dict):
                    raise InputError(f"{path}:{line_number}: expected an object")
                records.append(validate_implementation(value, f"{path}:{line_number}"))
    except OSError as exc:
        raise InputError(f"{path}: {exc}") from exc
    if not records:
        raise InputError(f"{path}: no implementation rows")
    ids = [row["implementation_id"] for row in records]
    duplicates = sorted(key for key, count in Counter(ids).items() if count > 1)
    if duplicates:
        raise InputError(f"duplicate implementation_id: {duplicates}")
    # If source provenance is supplied, two IDs for one source/binary are
    # technical repeats and must be collapsed, not counted as independent.
    for field in ("implementation_sha256", "binary_sha256", "technical_repeat_of"):
        seen = {}
        for row in records:
            if field in row:
                identity = row[field]
                location = f"implementation {row['implementation_id']}"
                if field == "technical_repeat_of":
                    raise InputError(f"{location}: technical repeat row is not allowed; collapse it first")
                _nonempty_string(identity, f"{location}.{field}")
                if identity in seen:
                    raise InputError(
                        f"{location}: duplicate {field} {identity!r} with {seen[identity]}; "
                        "technical repeats cannot increase n"
                    )
                seen[identity] = row["implementation_id"]
    generation_cells = {}
    for row in records:
        if "generation_seed" in row:
            seed = row["generation_seed"]
            if type(seed) is not int:
                raise InputError(f"implementation {row['implementation_id']}: generation_seed must be an integer")
            key = (row["family"], row["model"], row["spec"], seed)
            if key in generation_cells:
                raise InputError(
                    f"implementation {row['implementation_id']}: duplicate generation unit {key} "
                    f"with {generation_cells[key]}; technical repeats cannot increase n"
                )
            generation_cells[key] = row["implementation_id"]
    return records


def validate_implementation(row, location="implementation"):
    if not isinstance(row, dict):
        raise InputError(f"{location}: expected an object")
    result = dict(row)
    for field in ("implementation_id", "family", "model", "spec"):
        result[field] = _nonempty_string(row.get(field), f"{location}.{field}")
    if result["spec"] not in SPECS:
        raise InputError(f"{location}.spec: expected one of N/P/F")
    cells = row.get("cells")
    if not isinstance(cells, dict):
        raise InputError(f"{location}.cells: expected all eight W/M/P cells")
    missing = sorted(set(CELLS) - set(cells))
    extra = sorted(set(cells) - set(CELLS))
    if missing or extra:
        raise InputError(f"{location}.cells: incomplete factorial grid; missing={missing}, extra={extra}")
    normalized_cells = {}
    for cell in CELLS:
        value = cells[cell]
        cell_location = f"{location}.cells.{cell}"
        if not isinstance(value, dict):
            raise InputError(f"{cell_location}: expected an object")
        normalized = dict(value)
        normalized["strict_pass"] = _boolean(value.get("strict_pass"), f"{cell_location}.strict_pass")
        if "any_pass" in value:
            normalized["any_pass"] = _boolean(value["any_pass"], f"{cell_location}.any_pass")
        if "evaluation_status" in normalized:
            status = normalized["evaluation_status"]
            if not isinstance(status, str) or status.lower() in PENDING_VALUES:
                raise InputError(f"{cell_location}: not evaluated/missing cannot be scored as pass or fail")
            if status.lower() != "evaluated":
                raise InputError(f"{cell_location}.evaluation_status: expected 'evaluated'")
        if "technical_repeats" in normalized:
            count = normalized["technical_repeats"]
            if type(count) is not int or count != 5:
                raise InputError(f"{cell_location}.technical_repeats: protocol requires exactly 5 technical crash repeats")
        normalized_cells[cell] = normalized
    result["cells"] = normalized_cells
    if "build_pass" in row:
        result["build_pass"] = _boolean(row["build_pass"], f"{location}.build_pass")
    return result


def wilson_interval(successes, n, z=1.959963984540054):
    """Two-sided 95% Wilson score interval for a binomial proportion."""
    if n <= 0 or not 0 <= successes <= n:
        raise InputError("Wilson interval requires 0 <= successes <= n and n > 0")
    p = successes / n
    denominator = 1 + z * z / n
    center = (p + z * z / (2 * n)) / denominator
    radius = z * math.sqrt(p * (1 - p) / n + z * z / (4 * n * n)) / denominator
    return (max(0.0, center - radius), min(1.0, center + radius))


def binary_summary(values):
    n = len(values)
    if not n:
        raise InputError("binary_summary requires at least one observation")
    successes = sum(values)
    low, high = wilson_interval(successes, n)
    return {
        "n_independent_implementations": n,
        "pass_n": successes,
        "fail_n": n - successes,
        "pass_proportion": successes / n,
        "mean": successes / n,
        "sample_sd": statistics.stdev(values) if n > 1 else None,
        "sample_sd_note": "undefined for n=1; never replaced with zero" if n == 1 else "sample SD (ddof=1)",
        "wilson_95_ci": [low, high],
        "interval_method": "Wilson score, z=1.959963984540054",
    }


def summarize_implementations(rows):
    groups = defaultdict(list)
    for row in rows:
        groups[(row["model"], row["spec"])].append(row)
    output = []
    for (model, spec), members in sorted(groups.items()):
        scored = [row for row in members if row.get("build_pass", True)]
        group = {
            "family": sorted({row["family"] for row in members}),
            "model": model,
            "spec": spec,
            "n_generation_implementations": len(members),
            "n_independent_implementations": len(scored),
            "n_build_failures_excluded_from_crash": len(members) - len(scored),
            "strict_pass": {},
            "strict_failure": {},
            "any_pass": {},
        }
        if all("build_pass" in row for row in members):
            group["build_pass_intention_to_treat"] = binary_summary([row["build_pass"] for row in members])
        else:
            group["build_pass_intention_to_treat"] = {
                "status": "not_reported", "missing_n": sum("build_pass" not in row for row in members)
            }
        for cell in CELLS:
            if scored:
                group["strict_pass"][cell] = binary_summary(
                    [row["cells"][cell]["strict_pass"] for row in scored]
                )
                group["strict_failure"][cell] = binary_summary(
                    [not row["cells"][cell]["strict_pass"] for row in scored]
                )
                present = [row["cells"][cell]["any_pass"] for row in scored if "any_pass" in row["cells"][cell]]
                if len(present) == len(scored):
                    group["any_pass"][cell] = binary_summary(present)
                else:
                    group["any_pass"][cell] = {
                        "status": "not_reported", "observed_n": len(present),
                        "missing_n": len(scored) - len(present),
                        "note": "Missing any_pass is not imputed and is never treated as pass.",
                    }
            else:
                group["strict_pass"][cell] = {"status": "not_evaluated", "n_independent_implementations": 0,
                                              "reason": "no buildable implementations"}
                group["strict_failure"][cell] = {"status": "not_evaluated", "n_independent_implementations": 0,
                                                 "reason": "no buildable implementations"}
                group["any_pass"][cell] = {"status": "not_evaluated", "observed_n": 0,
                                           "reason": "no buildable implementations"}
        output.append(group)
    return {
        "outcome": "strict_pass (all five technical L3 repeats passed); primary mechanism outcome is strict_failure",
        "primary_outcome": "strict_failure",
        "unit_of_independence": "distinct implementation; technical repeats never increase n",
        "cell_bit_order": "W,M,P",
        "groups": output,
        "missingness": {"strict_pass_missing_n": 0, "inapplicable_n": 0,
                        "note": "Input validation rejects missing/not-evaluated strict cells rather than imputing outcomes."},
    }


def _row_vector(row, outcome="strict_pass"):
    if outcome == "strict_pass":
        return [int(row["cells"][cell]["strict_pass"]) for cell in CELLS]
    if outcome == "strict_failure":
        return [int(not row["cells"][cell]["strict_pass"]) for cell in CELLS]
    raise InputError(f"unsupported outcome: {outcome}")


def contrast_estimate(rows, coefficients, outcome="strict_pass"):
    if not rows:
        raise InputError("contrast requires at least one implementation")
    vectors = [_row_vector(row, outcome) for row in rows]
    means = [sum(vector[index] for vector in vectors) / len(vectors)
             for index in range(len(CELLS))]
    return sum(coefficients[cell] * mean for cell, mean in zip(CELLS, means))


def percentile(values, probability):
    ordered = sorted(values)
    if not ordered:
        raise InputError("percentile requires observations")
    position = (len(ordered) - 1) * probability
    lower = math.floor(position)
    upper = math.ceil(position)
    if lower == upper:
        return ordered[lower]
    fraction = position - lower
    return ordered[lower] * (1 - fraction) + ordered[upper] * fraction


def cluster_bootstrap(rows, coefficients, iterations=10000, seed=20261128, outcome="strict_pass"):
    """Percentile cluster bootstrap; each draw resamples whole implementations."""
    if type(iterations) is not int or iterations < 1:
        raise InputError("bootstrap iterations must be a positive integer")
    if type(seed) is not int:
        raise InputError("bootstrap seed must be an integer")
    vectors = [_row_vector(row, outcome) for row in rows]
    rng = random.Random(seed)
    n = len(vectors)
    estimates = []
    for _ in range(iterations):
        sampled = [vectors[rng.randrange(n)] for _ in range(n)]
        estimates.append(sum(coefficients[cell] * sum(vector[j] for vector in sampled) / n
                             for j, cell in enumerate(CELLS)))
    return {
        "estimate": contrast_estimate(rows, coefficients, outcome),
        "percentile_95_ci": [percentile(estimates, 0.025), percentile(estimates, 0.975)],
        "method": "implementation-cluster bootstrap, percentile interval",
        "n_clusters": n,
        "iterations": iterations,
        "seed": seed,
        "resampling_unit": "all eight cells of one implementation resampled together",
        "outcome": outcome,
    }


def cluster_sign_flip_p(rows, coefficients, permutations=None, seed=20261129, exact_limit=16,
                        outcome="strict_pass"):
    """Two-sided implementation-cluster sign-flip test of a profile contrast.

    Each implementation's eight-cell vector is centered to remove its baseline,
    then its sign is flipped as one cluster.  For zero-sum coefficients this is
    the usual centered-profile randomization test.  For nonzero-sum requested
    coefficients (which are baseline-dependent), the p value explicitly applies
    to the implementation-centered profile contrast, not the uncentered point
    estimate.  Up to exact_limit clusters all 2**n signs are enumerated.
    Otherwise a seeded Monte Carlo p value includes the observed allocation
    (+1 correction).  This is a permutation p value, not a bootstrap-tail p value.
    """
    if type(seed) is not int:
        raise InputError("sign-flip seed must be an integer")
    if abs(sum(coefficients.values())) > 1e-12:
        estimand_note = "nonzero-sum coefficients: p value is for the implementation-centered profile contrast"
    else:
        estimand_note = "zero-sum coefficients: p value is for the centered-profile risk contrast"
    if permutations is None:
        permutations = 10000
    if type(permutations) is not int or permutations < 1:
        raise InputError("sign-flip permutations must be a positive integer")
    vectors = [_row_vector(row, outcome) for row in rows]
    n = len(vectors)
    centered = []
    for vector in vectors:
        center = sum(vector) / len(CELLS)
        centered.append([value - center for value in vector])
    observed = sum(sum(coefficients[cell] * vector[j] for j, cell in enumerate(CELLS))
                   for vector in centered) / n
    tolerance = 1e-12
    if n <= exact_limit:
        extreme = 0
        total = 0
        for signs in itertools.product((-1, 1), repeat=n):
            value = sum(sign * sum(coefficients[cell] * vector[j] for j, cell in enumerate(CELLS))
                        for sign, vector in zip(signs, centered)) / n
            extreme += abs(value) >= abs(observed) - tolerance
            total += 1
        return {"p_value": extreme / total, "method": "exact cluster sign-flip permutation",
                "n_clusters": n, "n_permutations": total, "seed": None,
                "estimand_note": estimand_note}
    rng = random.Random(seed)
    extreme = 1  # Include the observed sign allocation in the Monte Carlo p value.
    for _ in range(permutations - 1):
        value = 0.0
        for vector in centered:
            sign = -1 if rng.getrandbits(1) else 1
            value += sign * sum(coefficients[cell] * vector[j] for j, cell in enumerate(CELLS))
        value /= n
        extreme += abs(value) >= abs(observed) - tolerance
    return {"p_value": extreme / permutations, "method": "Monte Carlo cluster sign-flip permutation (+1)",
            "n_clusters": n, "n_permutations": permutations, "seed": seed,
            "estimand_note": estimand_note,
            "note": "Monte Carlo p-value resolution is 1/permutations; not an exact p value."}


def three_way_analysis(rows, bootstrap_iterations=10000, sign_flip_permutations=10000, seed=20261128):
    protocol = cluster_bootstrap(rows, PROTOCOL_CONTRAST, bootstrap_iterations, seed,
                                 outcome="strict_failure")
    protocol["contrast_id"] = "protocol_three_way_risk_difference"
    protocol["coefficients_WMP_order"] = PROTOCOL_CONTRAST
    protocol["coefficient_sum"] = sum(PROTOCOL_CONTRAST.values())
    protocol["definition"] = "p111 - p110 - p101 - p011 + p100 + p010 + p001 - p000"
    protocol["interpretation"] = (
        "Positive values indicate super-additive strict-failure interaction in the protocol's signed convention; "
        "negative values indicate sub-additive interaction."
    )
    sign_flip = cluster_sign_flip_p(rows, PROTOCOL_CONTRAST, sign_flip_permutations, seed + 1,
                                    outcome="strict_failure")
    protocol["p_value"] = sign_flip["p_value"]
    protocol["p_value_method"] = sign_flip
    return {"primary_contrast": protocol,
            "scale": "signed probability contrast; multiply by 100 for percentage points",
            "bootstrap_seed": seed}


def _numeric_paired_value(value, location):
    if isinstance(value, bool):
        return float(value)
    if isinstance(value, (int, float)) and math.isfinite(value):
        return float(value)
    raise InputError(f"{location}: expected a Boolean or finite numeric paired outcome")


def _average_ranks(values):
    order = sorted(range(len(values)), key=values.__getitem__)
    ranks = [0.0] * len(values)
    index = 0
    while index < len(order):
        end = index + 1
        while end < len(order) and values[order[end]] == values[order[index]]:
            end += 1
        rank = ((index + 1) + end) / 2
        for position in range(index, end):
            ranks[order[position]] = rank
        index = end
    return ranks


def paired_wilcoxon(pairs):
    """Two-sided, tie-corrected Wilcoxon signed-rank normal approximation."""
    if not isinstance(pairs, list) or not pairs:
        raise InputError("paired Wilcoxon requires a nonempty pairs array")
    seen = set()
    differences = []
    for index, pair in enumerate(pairs):
        if not isinstance(pair, dict):
            raise InputError(f"pairs[{index}]: expected an object")
        identity = _nonempty_string(pair.get("implementation_id"), f"pairs[{index}].implementation_id")
        if identity in seen:
            raise InputError(f"paired Wilcoxon: duplicate implementation_id {identity}")
        seen.add(identity)
        control = _numeric_paired_value(pair.get("control"), f"pairs[{index}].control")
        intervention = _numeric_paired_value(pair.get("intervention"), f"pairs[{index}].intervention")
        differences.append(intervention - control)
    nonzero = [value for value in differences if value != 0]
    n = len(nonzero)
    result = {
        "method": "Wilcoxon signed-rank, two-sided normal approximation",
        "corrections": ["average ranks for ties", "tie-corrected null variance", "continuity correction"],
        "n_pairs": len(differences), "n_nonzero_differences": n,
        "n_zero_differences": len(differences) - n,
        "mean_paired_difference": statistics.fmean(differences),
        "median_paired_difference": statistics.median(differences),
    }
    if n == 0:
        result.update({"w_plus": 0.0, "w_minus": 0.0, "z": 0.0, "p_value": 1.0,
                       "rank_biserial": 0.0, "note": "All differences zero; p=1 by convention."})
        return result
    ranks = _average_ranks([abs(value) for value in nonzero])
    w_plus = sum(rank for value, rank in zip(nonzero, ranks) if value > 0)
    w_minus = sum(rank for value, rank in zip(nonzero, ranks) if value < 0)
    mean_rank_sum = n * (n + 1) / 4
    variance = n * (n + 1) * (2 * n + 1) / 24
    tie_counts = Counter(abs(value) for value in nonzero)
    tie_correction = sum(count ** 3 - count for count in tie_counts.values()) / 48
    variance -= tie_correction
    if variance <= 0:
        raise InputError("paired Wilcoxon: nonpositive tie-corrected variance")
    z = max(0.0, (abs(w_plus - mean_rank_sum) - 0.5) / math.sqrt(variance))
    result.update({
        "w_plus": w_plus, "w_minus": w_minus, "z": z,
        "p_value": math.erfc(z / math.sqrt(2)),
        "rank_biserial": (w_plus - w_minus) / (w_plus + w_minus),
        "null_variance": variance, "tie_correction": tie_correction,
        "documentation": (
            "Normal approximation is used even for small n. Boolean differences always tie in absolute "
            "rank, so a tie-free exact null is not applicable. Zero differences are omitted from ranks."
        ),
    })
    return result


def holm_adjust(tests):
    """Holm step-down adjusted p values; input order is retained in output."""
    if not isinstance(tests, list) or not tests:
        raise InputError("Holm adjustment requires a nonempty test list")
    by_id = {}
    for test in tests:
        identity = _nonempty_string(test.get("test_id"), "test_id")
        if identity in by_id:
            raise InputError(f"Holm adjustment: duplicate test_id {identity}")
        p = _probability(test.get("p_value"), f"{identity}.p_value")
        by_id[identity] = p
    ordered = sorted(by_id, key=lambda identity: (by_id[identity], identity))
    running = 0.0
    adjusted = {}
    m = len(ordered)
    for rank, identity in enumerate(ordered):
        running = max(running, (m - rank) * by_id[identity])
        adjusted[identity] = min(1.0, running)
    return [{"test_id": test["test_id"], "p_value_raw": by_id[test["test_id"]],
             "p_value_holm": adjusted[test["test_id"]], "reject_at_0_05": adjusted[test["test_id"]] <= 0.05}
            for test in tests]


def run_primary_tests(test_spec, rows, bootstrap_iterations, sign_flip_permutations, seed):
    if not isinstance(test_spec, dict) or test_spec.get("status") != "prespecified":
        raise InputError("primary test specification must have status='prespecified'")
    declarations = test_spec.get("primary_tests")
    if not isinstance(declarations, list):
        raise InputError("primary test specification requires primary_tests")
    ids = [item.get("test_id") for item in declarations if isinstance(item, dict)]
    if set(ids) != set(PRIMARY_TEST_IDS) or len(ids) != len(PRIMARY_TEST_IDS):
        raise InputError(f"primary tests must be exactly the three prespecified IDs: {PRIMARY_TEST_IDS}")
    results = []
    for declaration in declarations:
        identity = declaration["test_id"]
        method = declaration.get("method")
        if identity == "three_way_interaction":
            if method != "three_way_cluster_sign_flip":
                raise InputError("three_way_interaction method must be three_way_cluster_sign_flip")
            result = cluster_sign_flip_p(rows, PROTOCOL_CONTRAST, sign_flip_permutations, seed + 1,
                                         outcome="strict_failure")
            result["outcome"] = "strict_failure"
            result["contrast_id"] = "protocol_three_way_risk_difference"
        elif method == "paired_wilcoxon":
            result = paired_wilcoxon(declaration.get("pairs"))
        else:
            raise InputError(f"{identity}: unsupported prespecified method {method!r}")
        result["test_id"] = identity
        results.append(result)
    adjusted = holm_adjust(results)
    adjusted_by_id = {item["test_id"]: item for item in adjusted}
    for result in results:
        result["p_value_holm"] = adjusted_by_id[result["test_id"]]["p_value_holm"]
    return {
        "status": "prespecified_three_test_family",
        "tests": results,
        "holm": adjusted,
        "note": "Holm controls family-wise error across exactly the three protocol primary tests.",
    }


def optional_mixed_effects(rows):
    """Optional Bayesian binomial GLMM; never pretends a fallback is mixed-effects."""
    try:
        statsmodels = importlib.import_module("statsmodels.api")
        pandas = importlib.import_module("pandas")
        numpy = importlib.import_module("numpy")
    except (ImportError, ModuleNotFoundError) as exc:
        return {
            "status": "explicit_unavailable",
            "reason": f"optional mixed-effects dependency could not be imported: {exc}",
            "optional_dependency_path": "python -m pip install statsmodels pandas",
            "core_analysis_impact": "none; descriptive, bootstrap, permutation, Wilcoxon and Holm use only the standard library",
        }

    def fit(random_effect):
        long_rows = []
        outcomes = []
        for row in rows:
            for cell in CELLS:
                w, m, p = BITS[cell]
                long_rows.append((w, m, p, w * m, w * p, m * p, w * m * p))
                outcomes.append(int(row["cells"][cell]["strict_pass"]))
        exog = numpy.column_stack([numpy.ones(len(long_rows))] + [
            numpy.array([values[index] for values in long_rows], dtype=float) for index in range(7)
        ])
        labels = [row[random_effect] for row in rows for _ in CELLS]
        # BinomialBayesMixedGLM requires a random-design matrix plus group labels.
        vc = pandas.DataFrame({"intercept": numpy.ones(len(long_rows))})
        model = statsmodels.BinomialBayesMixedGLM(
            numpy.asarray(outcomes, dtype=float), exog, exog_vc=vc,
            ident_level=pandas.Series(labels),
        )
        fitted = model.fit()
        names = ("Intercept", "W", "M", "P", "WM", "WP", "MP", "WMP")
        return {
            "status": "fitted", "random_intercept": random_effect,
            "method": "statsmodels BinomialBayesMixedGLM (Bayesian/VB mixed logistic)",
            "fixed_effects": [
                {"term": name, "log_odds_coefficient": float(fitted.params[index]),
                 "posterior_sd": float(fitted.bse[index]),
                 "approximate_two_sided_p": float(fitted.pvalues[index]),
                 "odds_ratio": math.exp(float(fitted.params[index]))
                 if abs(float(fitted.params[index])) < 700 else None}
                for index, name in enumerate(names)
            ],
            "converged": bool(getattr(fitted, "converged", True)),
            "note": "posterior_sd/p values are model-based VB approximations, not cluster-robust frequentist inference",
        }

    output = {"status": "fitted", "n_implementations": len(rows), "n_observations": 8 * len(rows),
              "fixed_effects": "W/M/P and all interactions"}
    try:
        output["implementation_random_intercept"] = fit("implementation_id")
    except Exception as exc:  # Optional fit failures must remain explicit and nonfatal.
        output["implementation_random_intercept"] = {
            "status": "fit_failed", "error_type": type(exc).__name__, "reason": str(exc)
        }
    families = sorted({row["family"] for row in rows})
    if len(families) >= 2:
        try:
            output["family_random_intercept_sensitivity"] = fit("family")
            output["family_clustering_note"] = (
                "Separate family-random-intercept sensitivity fit; not a simultaneous crossed "
                "implementation+family model and not a cluster-robust covariance claim."
            )
        except Exception as exc:
            output["family_random_intercept_sensitivity"] = {
                "status": "fit_failed", "error_type": type(exc).__name__, "reason": str(exc)
            }
    else:
        output["family_random_intercept_sensitivity"] = {
            "status": "explicit_unavailable", "reason": "fewer than two observed families"
        }
    return output


def analyze(rows, tests=None, bootstrap_iterations=10000, sign_flip_permutations=10000,
            seed=20261128, mixed_effects=False, input_label="caller_supplied_not_independently_verified"):
    scored_rows = [row for row in rows if row.get("build_pass", True)]
    if not scored_rows:
        raise InputError("no buildable implementations: crash/bootstrap analysis is not evaluable")
    groups = defaultdict(list)
    for row in scored_rows:
        groups[(row["model"], row["spec"])].append(row)
    by_model_spec = []
    for (model, spec), members in sorted(groups.items()):
        by_model_spec.append({
            "model": model,
            "spec": spec,
            "n_independent_implementations": len(members),
            "analysis": three_way_analysis(
                members, bootstrap_iterations, sign_flip_permutations, seed
            ),
        })
    result = {
        "analysis_status": "computed_from_supplied_implementation_rows",
        "input_label": input_label,
        "n_generation_implementations": len(rows),
        "n_build_failures_excluded_from_crash": len(rows) - len(scored_rows),
        "summary": summarize_implementations(rows),
        "three_way": {
            "primary_estimand_unit": "model_configuration x specification",
            "by_model_spec": by_model_spec,
            "pooled_sensitivity": three_way_analysis(
                scored_rows, bootstrap_iterations, sign_flip_permutations, seed
            ),
            "pooled_note": "Pooled across model/spec groups; not a substitute for group-specific primary estimates.",
        },
        "mixed_effects_logistic": optional_mixed_effects(scored_rows) if mixed_effects else {"status": "not_requested"},
    }
    if tests is not None:
        result["primary_tests"] = run_primary_tests(
            tests, scored_rows, bootstrap_iterations, sign_flip_permutations, seed
        )
    else:
        result["primary_tests"] = {
            "status": "not_supplied",
            "note": "No Holm family-wise claim is made without all three prespecified primary tests.",
        }
    return result


def _validate_decoding(decoding, location, design=False):
    if not isinstance(decoding, dict):
        raise InputError(f"{location}: decoding object is required")
    temperature = decoding.get("temperature")
    if isinstance(temperature, bool) or not isinstance(temperature, (int, float)) or not math.isfinite(temperature):
        raise InputError(f"{location}.temperature: finite number required")
    tokens = decoding.get("max_output_tokens")
    if type(tokens) is not int or not 1 <= tokens <= 32768:
        raise InputError(f"{location}.max_output_tokens: integer in [1, 32768] required")
    if design and (float(temperature) != 0.2 or tokens != 32768):
        raise InputError(f"{location}: design template must record temperature=0.2 and max_output_tokens=32768")
    if design:
        if decoding.get("status") != "planned_not_executed":
            raise InputError(f"{location}.status: design decoding must be planned_not_executed")
    else:
        if decoding.get("status") != "executed" or not isinstance(decoding.get("other_parameters"), dict):
            raise InputError(f"{location}: executed decoding requires status='executed' and an other_parameters object")


def create_design_template():
    """Create a fixed 4-configuration DESIGN, never an executed cohort."""
    models = []
    for index in range(1, 5):
        family = f"design-family-{1 if index <= 2 else 2}"
        models.append({
            "model": f"design-model-{index}", "family": family,
            "provider": "design-placeholder-not-selected", "provider_revision": None,
            "decoding": {"temperature": 0.2, "max_output_tokens": 32768,
                         "other_parameters": None, "status": "planned_not_executed"},
        })
    rows = []
    for model in models:
        for spec in SPECS:
            for seed in SEEDS:
                rows.append({
                    "implementation_id": f"design-{model['model']}-{spec}-seed-{seed}",
                    "family": model["family"], "model": model["model"], "spec": spec,
                    "seed": seed, "status": "design_not_executed",
                    "generation_record_path": None, "implementation_sha256": None,
                    "binary_sha256": None,
                })
    manifest = {
        "schema_version": "qwen-new-cohort-manifest-v1",
        "study_id": "qwen-new-mechanism-study-MS-01",
        "status": "design_not_executed",
        "protocol_path": "protocol/qwen-new-mechanism-study.md",
        "protocol_sha256": hashlib.sha256(PROTOCOL_PATH.read_bytes()).hexdigest(),
        "generation_design": {"n_model_configurations": 4, "n_families": 2,
                              "specs": list(SPECS), "generation_seeds": list(SEEDS),
                              "build_attempts_per_seed": 1, "technical_crash_repeats_per_cell": 5},
        "models": models, "implementations": rows,
        "notice": "DESIGN ONLY. Placeholder configurations/families are not selected or run models. No outcome data.",
    }
    validate_manifest(manifest)
    return manifest


def validate_manifest(manifest):
    """Semantic validation supplementing the JSON schema (dynamic completeness)."""
    if not isinstance(manifest, dict):
        raise InputError("manifest: expected an object")
    status = manifest.get("status")
    if status not in ("design_not_executed", "executed", "analysis_ready"):
        raise InputError("manifest.status: invalid or missing")
    models = manifest.get("models")
    rows = manifest.get("implementations")
    if not isinstance(models, list) or not 4 <= len(models) <= 6:
        raise InputError("manifest.models: expected 4-6 model configurations")
    if not isinstance(rows, list) or not rows:
        raise InputError("manifest.implementations: expected a nonempty array")
    model_by_name = {}
    families = set()
    for index, model in enumerate(models):
        location = f"models[{index}]"
        name = _nonempty_string(model.get("model"), f"{location}.model")
        family = _nonempty_string(model.get("family"), f"{location}.family")
        if name in model_by_name:
            raise InputError(f"manifest: duplicate model configuration {name}")
        model_by_name[name] = model
        families.add(family)
        revision = model.get("provider_revision")
        if status == "design_not_executed":
            if revision is not None:
                raise InputError(f"{location}.provider_revision: design template must use null")
        else:
            _nonempty_string(revision, f"{location}.provider_revision")
            if revision.lower() in PENDING_VALUES:
                raise InputError(f"{location}.provider_revision: unresolved metadata")
        _validate_decoding(model.get("decoding"), f"{location}.decoding", status == "design_not_executed")
    if len(families) < 2:
        raise InputError("manifest.models: at least two distinct families are required")
    design = manifest.get("generation_design")
    if not isinstance(design, dict):
        raise InputError("manifest.generation_design: object required")
    if design.get("n_model_configurations") != len(models):
        raise InputError("manifest.generation_design.n_model_configurations does not match models")
    if design.get("n_families") != len(families):
        raise InputError("manifest.generation_design.n_families does not match observed families")
    if set(design.get("specs", [])) != set(SPECS) or len(design.get("specs", [])) != len(SPECS):
        raise InputError("manifest.generation_design.specs must be exactly N/P/F")
    if set(design.get("generation_seeds", [])) != set(SEEDS) or len(design.get("generation_seeds", [])) != len(SEEDS):
        raise InputError(f"manifest.generation_design.generation_seeds must be exactly {SEEDS}")
    if design.get("build_attempts_per_seed") != 1 or design.get("technical_crash_repeats_per_cell") != 5:
        raise InputError("manifest.generation_design: require one build attempt and five technical repeats")
    expected = {(name, spec, seed) for name in model_by_name for spec in SPECS for seed in SEEDS}
    observed = set()
    ids = set()
    for index, row in enumerate(rows):
        location = f"implementations[{index}]"
        identity = _nonempty_string(row.get("implementation_id"), f"{location}.implementation_id")
        if identity in ids:
            raise InputError(f"manifest: duplicate implementation_id {identity}")
        ids.add(identity)
        name = _nonempty_string(row.get("model"), f"{location}.model")
        spec = row.get("spec")
        seed = row.get("seed")
        family = _nonempty_string(row.get("family"), f"{location}.family")
        if name not in model_by_name:
            raise InputError(f"{location}: unknown model configuration {name}")
        if family != model_by_name[name]["family"]:
            raise InputError(f"{location}: family does not match model configuration")
        if spec not in SPECS:
            raise InputError(f"{location}.spec: expected N/P/F")
        if type(seed) is not int or seed not in SEEDS:
            raise InputError(f"{location}.seed: expected one of {SEEDS}")
        key = (name, spec, seed)
        if key in observed:
            raise InputError(f"{location}: duplicate model/spec/seed unit {key}")
        observed.add(key)
        row_status = row.get("status")
        allowed = ("design_not_executed",) if status == "design_not_executed" else (
            "generated", "build_failed", "build_succeeded"
        )
        if row_status not in allowed:
            raise InputError(f"{location}.status: expected one of {allowed}")
    missing = sorted(expected - observed)
    extra = sorted(observed - expected)
    if missing or extra:
        raise InputError(f"manifest: incomplete model/spec/seed grid; missing={missing}, extra={extra}")
    return {"status": "valid", "manifest_status": status, "n_models": len(models),
            "n_families": len(families), "n_implementation_units": len(rows),
            "expected_implementation_units": len(expected),
            "provider_revision_and_decoding_recorded": True,
            "execution_claim": "none" if status == "design_not_executed" else "caller-supplied executed manifest"}


def validate_manifest_file(path):
    manifest = read_json(path)
    try:
        import jsonschema
    except ImportError as exc:
        raise InputError("manifest schema validation requires optional dependency jsonschema: "
                         "python -m pip install jsonschema") from exc
    schema = read_json(SCHEMA_PATH)
    try:
        jsonschema.Draft202012Validator(schema).validate(manifest)
    except jsonschema.ValidationError as exc:
        location = ".".join(str(part) for part in exc.absolute_path) or "<root>"
        raise InputError(f"manifest schema violation at {location}: {exc.message}") from exc
    result = validate_manifest(manifest)
    result["schema"] = "qwen-new-cohort-manifest.schema.json"
    return result


def _copula_power_once(rng, probabilities, coefficients, icc, n, critical):
    """One Gaussian-copula simulated cohort and analytic normal-approximation test."""
    thresholds = [NormalDist().inv_cdf(1 - probability) if 0 < probability < 1
                  else (-math.inf if probability == 0 else math.inf) for probability in probabilities]
    root_icc = math.sqrt(icc)
    root_independent = math.sqrt(1 - icc)
    contrast_sum = 0.0
    for _ in range(n):
        shared = rng.gauss(0.0, 1.0)
        for index, coefficient in enumerate(coefficients):
            if coefficient:
                latent = root_icc * shared + root_independent * rng.gauss(0.0, 1.0)
                contrast_sum += coefficient * int(latent > thresholds[index])
    estimate = contrast_sum / n
    standard_deviations = [math.sqrt(max(0.0, p * (1 - p))) for p in probabilities]
    variance = sum(coefficients[index] ** 2 * standard_deviations[index] ** 2
                   for index in range(len(CELLS)))
    for left in range(len(CELLS)):
        for right in range(left + 1, len(CELLS)):
            variance += (2 * icc * coefficients[left] * coefficients[right]
                         * standard_deviations[left] * standard_deviations[right])
    standard_error = math.sqrt(variance / n)
    if standard_error == 0:
        return float(abs(estimate) > 1e-12)
    return abs(estimate / standard_error) >= critical


def power_simulation(build_rate, failure_rate, icc, mde=0.20, alpha=0.05, power=0.80,
                     replicates=2000, max_n=500, seed=20261128, n_step=5):
    """A priori Monte Carlo power for the protocol three-way failure-risk contrast.

    failure_rate is conditional on building.  The Stage-0 intention-to-treat
    marginal failure probability is 1 - build_rate*(1-failure_rate), so a build
    failure counts as a primary-outcome failure.  The alternative adds MDE in
    the contrast's direction, divided by the sum of absolute coefficients (8).
    A Gaussian copula uses the requested latent within-implementation ICC;
    realized binary correlation is approximate when cell probabilities differ.
    Inference uses a two-sided normal approximation with the corresponding
    binary alternative covariance.  The result is a sample-size suggestion on
    the stated n grid, not an exact guarantee or observed result.
    """
    build_rate = _probability(build_rate, "build_rate")
    failure_rate = _probability(failure_rate, "failure_rate")
    icc = _probability(icc, "icc")
    mde = _probability(mde, "mde")
    alpha = _probability(alpha, "alpha")
    power = _probability(power, "power")
    if not 0 < alpha < 1 or not 0 < power < 1:
        raise InputError("alpha and power must be strictly between zero and one")
    if mde <= 0:
        raise InputError("mde must be positive")
    if icc >= 1:
        return {"status": "not_identifiable", "reason": "ICC=1 leaves no independent within-cluster contrast variation."}
    if build_rate == 0:
        return {"status": "not_identifiable", "reason": "No buildable implementations means crash outcomes cannot identify a mechanism effect."}
    if type(replicates) is not int or replicates < 1:
        raise InputError("replicates must be a positive integer")
    if type(max_n) is not int or max_n < 5 or type(n_step) is not int or n_step < 1:
        raise InputError("max_n must be >=5 and n_step must be a positive integer")
    if type(seed) is not int:
        raise InputError("power seed must be an integer")
    p0 = 1 - build_rate * (1 - failure_rate)
    if p0 in (0, 1):
        return {"status": "not_identifiable",
                "reason": "Stage-0 marginal failure probability is on a boundary; a 20-point normal-approximation contrast is not identifiable."}
    coefficients = [PROTOCOL_CONTRAST[cell] for cell in CELLS]
    absolute_sum = sum(abs(value) for value in coefficients)
    alternative = [p0 + mde * coefficient / absolute_sum for coefficient in coefficients]
    if any(probability > 1 or probability < 0 for probability in alternative):
        return {"status": "not_identifiable",
                "reason": "The positive-direction 20-point contrast would move a cell probability outside [0,1].",
                "stage0_marginal_failure_probability": p0, "alternative_cell_probabilities": alternative}
    critical = NormalDist().inv_cdf(1 - alpha / 2)
    rng = random.Random(seed)
    grid = list(range(n_step, max_n + 1, n_step))
    # n=5 is always assessed for the frozen design, even if n_step differs.
    if 5 not in grid:
        grid = sorted(set(grid + [5]))
    curve = []
    suggestion = None
    fixed_result = None
    for n in grid:
        successes = sum(_copula_power_once(rng, alternative, coefficients, icc, n, critical)
                        for _ in range(replicates))
        achieved = successes / replicates
        low, high = wilson_interval(successes, replicates)
        entry = {"n_independent_implementations_per_model_spec": n,
                 "simulated_power": achieved, "monte_carlo_wilson_95_ci": [low, high],
                 "replicates": replicates}
        curve.append(entry)
        if n == 5:
            fixed_result = entry
        if suggestion is None and achieved >= power:
            suggestion = entry
    if fixed_result is None:
        raise InputError("power grid unexpectedly omitted n=5")
    return {
        "status": "suggestion" if suggestion else "no_recommendation_within_search_limit",
        "inputs": {"stage0_build_rate": build_rate, "stage0_failure_rate_given_build": failure_rate,
                   "implementation_icc": icc, "mde_absolute_failure_probability": mde,
                   "alpha_two_sided": alpha, "target_power": power},
        "stage0_intention_to_treat_marginal_failure_probability": p0,
        "alternative_cell_probabilities_WMP_order": dict(zip(CELLS, alternative)),
        "estimand": "protocol_three_way_risk_difference strict-failure contrast per model/spec cell",
        "method": "Gaussian-copula binary simulation; implementation ICC; two-sided normal-approximation power",
        "assumptions": [
            "failure_rate is conditional on a successful build; build failures count as intention-to-treat failures",
            "alternative probabilities shift in proportion to the specified contrast coefficients",
            "ICC is the Gaussian-copula latent within-implementation correlation; realized binary correlation is approximate when cell probabilities differ",
            "equal weight for all eight cells and n independent implementations per model/spec",
            "no technical repeat is counted as an independent implementation",
        ],
        "fixed_design_n_per_model_spec": 5, "fixed_design_result": fixed_result,
        "fixed_design_underpowered_at_target": fixed_result["simulated_power"] < power,
        "suggested_n_per_model_spec": suggestion["n_independent_implementations_per_model_spec"] if suggestion else None,
        "suggestion_is_first_passing_n_grid_point": suggestion is not None,
        "n_grid_step": n_step, "search_max_n": max_n,
        "seed": seed, "power_curve": curve,
        "caution": "Simulation-based planning only. Report Monte Carlo uncertainty; replace Stage-0 inputs with audited observations before confirmatory use.",
    }


def _write_json(path, value):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(value, indent=2, sort_keys=True, allow_nan=False) + "\n", encoding="utf-8")


def build_parser():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    subparsers = parser.add_subparsers(dest="command", required=True)
    template = subparsers.add_parser("template", help="write the fixed, explicitly unexecuted cohort design")
    template.add_argument("--output", required=True)
    validate = subparsers.add_parser("validate-manifest", help="validate schema and model/spec/seed completeness")
    validate.add_argument("--manifest", required=True)
    validate.add_argument("--output")
    summarize = subparsers.add_parser("summarize", help="implementation-level cell proportions and Wilson intervals")
    summarize.add_argument("--input", required=True)
    summarize.add_argument("--output", required=True)
    analyze_parser = subparsers.add_parser("analyze", help="cluster bootstrap, primary tests and optional mixed logistic")
    analyze_parser.add_argument("--input", required=True)
    analyze_parser.add_argument("--output", required=True)
    analyze_parser.add_argument("--tests", help="prespecified three-test JSON")
    analyze_parser.add_argument("--mixed-effects", action="store_true")
    analyze_parser.add_argument("--bootstrap-iterations", type=int, default=10000)
    analyze_parser.add_argument("--sign-flip-permutations", type=int, default=10000)
    analyze_parser.add_argument("--seed", type=int, default=20261128)
    analyze_parser.add_argument("--input-label", default="caller_supplied_not_independently_verified")
    power = subparsers.add_parser("power", help="Stage-0 a priori Monte Carlo power simulation")
    power.add_argument("--build-rate", type=float, required=True)
    power.add_argument("--failure-rate", type=float, required=True,
                       help="crash failure rate conditional on build success")
    power.add_argument("--icc", type=float, required=True)
    power.add_argument("--mde", type=float, default=0.20)
    power.add_argument("--alpha", type=float, default=0.05)
    power.add_argument("--power", type=float, default=0.80)
    power.add_argument("--replicates", type=int, default=2000)
    power.add_argument("--max-n", type=int, default=500)
    power.add_argument("--n-step", type=int, default=5)
    power.add_argument("--seed", type=int, default=20261128)
    power.add_argument("--input-label", default="caller_supplied_not_independently_verified")
    power.add_argument("--output", required=True)
    return parser


def main(argv=None):
    args = build_parser().parse_args(argv)
    try:
        if args.command == "template":
            result = create_design_template()
            _write_json(args.output, result)
        elif args.command == "validate-manifest":
            result = validate_manifest_file(args.manifest)
            if args.output:
                _write_json(args.output, result)
        elif args.command == "summarize":
            result = summarize_implementations(read_implementations(args.input))
            _write_json(args.output, result)
        elif args.command == "analyze":
            tests = read_json(args.tests) if args.tests else None
            result = analyze(read_implementations(args.input), tests,
                             args.bootstrap_iterations, args.sign_flip_permutations,
                             args.seed, args.mixed_effects, args.input_label)
            result["generated_at_utc"] = datetime.now(timezone.utc).isoformat()
            _write_json(args.output, result)
        elif args.command == "power":
            result = power_simulation(args.build_rate, args.failure_rate, args.icc, args.mde,
                                      args.alpha, args.power, args.replicates, args.max_n,
                                      args.seed, args.n_step)
            result["input_label"] = args.input_label
            result["generated_at_utc"] = datetime.now(timezone.utc).isoformat()
            _write_json(args.output, result)
        else:
            raise InputError(f"unknown command {args.command}")
        print(json.dumps(result, indent=2, sort_keys=True, allow_nan=False))
        return 0
    except InputError as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
