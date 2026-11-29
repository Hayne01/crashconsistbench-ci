# Mechanism Study Protocol (MS-01)

Status: frozen design, 28 November 2026. No result in this document is an observation. Execution is gated by the evaluator-validity checks in Section 2.

## 1. Claim and competing explanations

The target claim is not merely that generated implementations fail. It is that some failures persist when the relevant persistence facts are explicitly supplied and when each individual barrier is implemented, but emerge when WAL recovery, MANIFEST fallback, and directory persistence must be composed under a common crash cut.

Three explanations are distinguished:

- **K — knowledge deficit:** the model lacks the relevant POSIX persistence facts or cannot recall them in context.
- **C — composition failure:** the model can state and implement the facts separately but does not preserve their joint state-transition preconditions.
- **T — translation/general generation failure:** output-format, length, build, or general code-generation problems prevent the persistence behavior from being tested.

T is measured, not treated as a crash-consistency result. K and C are operational hypotheses; the study does not claim direct access to training data and therefore cannot rule out every training-corpus explanation.

## 2. Evaluator-validity gate

No model-rate or mechanism claim is released until all of the following have machine-readable evidence:

1. S1–S10 seeded defects are detected by their intended oracle, with per-defect and per-class recall reported.
2. Correct-reference positive controls and deliberately incorrect negative controls pass and fail as intended.
3. F4/F6 controls include at least two nonempty MANIFEST generations so that fallback to a nonempty prior slot is exercised.
4. Every scored run has nonempty worker logs containing command metadata, exit status, and elapsed time; the validator rejects empty logs.
5. File-role bindings are audited per implementation. Missing or ambiguous roles produce `inapplicable`, never a pass.
6. At least one real-system adapter completes functional, crash/reopen, and corruption controls. Its unsupported invariants are marked not evaluated.
7. A small algebraic persistence model has positive and negative tests for acknowledged-write preservation, watermark soundness, and publication ordering.

A failed gate blocks the affected claim only; it does not justify imputing a zero failure rate.

## 3. Specification factor

Three semantically equivalent Complete-B renderings are used:

- N: natural-language obligations;
- P: pseudocode procedures;
- F: formal state variables and safety properties.

All use the same public header, scored workload, fault semantics, and O01–O18 obligation map. A/B remain a separate specification-blindness control and are never pooled with N/P/F. File hashes and review decisions are recorded before generation.

## 4. Generation design and unit of independence

The initial main cohort is fixed at:

- 4–6 model configurations from at least two families, selected before generation;
- 3 specifications (N/P/F);
- 10 independent generation seeds per model/specification cell: `11, 29, 47, 83, 131, 179, 227, 281, 337, 389` (amended 2026-11-28 to meet the minimum cell-size requirement);
- one generation and one build attempt per seed;
- maximum 32,768 output tokens, temperature 0.2 where supported, recorded provider/model revision and all decoding parameters.

Closed models are used only through permitted APIs under their terms. No reverse engineering, quota evasion, or prompt designed to reproduce copyrighted source is allowed. Open-weight runs pin model digest, tokenizer, runtime, and hardware.

A deterministic **format-only control** may extract one fenced C++ block and remove surrounding prose. It may not alter code, repair syntax, add includes, or change semantics. Its outcomes form a separate cohort and are never pooled with raw outputs.

The independent sample is a distinct generated implementation, identified by prompt/response/source/binary hashes. Five crash repeats of one implementation are technical replicates, not five independent implementations. Build failure is reported intention-to-treat. Conditional crash rates also report best/worst bounds over all generated seeds so that conditioning on buildability is visible.

Stopping is fixed at the cells above. A build-failure follow-up may add at most five prespecified seeds per affected model/spec cell, analyzed separately. Log-only repair is a later intervention with at most two rounds, not part of the primary generation cohort.

## 5. Knowledge and representation intervention

After a primary implementation fails, it enters a matched intervention only if it builds and has a reproducible failing trace. The following information is held at equal token length within each comparison:

- **I0:** failure log plus length-matched nontechnical text.
- **I1:** I0 plus authoritative persistence facts covering WAL sync, temporary-file sync, rename, parent-directory sync, MANIFEST-slot sync, and recovery order.
- **I2:** I1 plus an abstract state-transition graph of durable and volatile sets, without C code.
- **I3 positive control:** I1 plus one minimal correct publication fragment. This tests ordinary repair ability, not the K/C mechanism by itself.

Before intervention, a six-item blinded knowledge probe asks the model to order the publication operations, distinguish `fsync` from `fdatasync`, predict the effect of losing a directory entry, identify the first invalid WAL record, explain the contiguous watermark, and predict MANIFEST fallback. Probe scoring is frozen before answers are viewed. A high score is at least 5/6 with both publication-order items correct; a low score is at most 3/6. Intermediate scores are retained but not used for the mechanistic subgroup contrast.

I1 tests whether supplying facts repairs behavior. I2 tests whether an explicit composition representation helps beyond facts. I3 guards against the possibility that only concrete code transfer is effective.

## 6. Fault factor and nonlinearity

Every buildable implementation receives the full 2^3 fault-presence design, crossed with the no-fault control:

- **W:** torn WAL tail at a recorded byte offset;
- **M:** invalid newest MANIFEST slot after at least two nonempty generations;
- **P:** parent-directory synchronization withheld at the SST publication boundary.

Each cell has five technical crash repeats from the same immutable binary and prespecified workload seed. A cell passes strictly only if all five repeats pass L3; an `any-pass` sensitivity analysis is also reported. File mutations, syscall traces, and crash cuts are hashed. P is a deterministic ordering mutation, not a claim of hardware power-loss simulation. F2 and device-cache loss remain excluded until a persistence-aware injector is validated.

The primary mechanistic outcome is L3 failure. Let $q_{wmp}$ be the strict L3 failure probability at fault-presence bits $(w,m,p)\in\{0,1\}^3$. The primary three-way risk difference is the zero-sum interaction
\[
\Delta_3 = q_{111}-q_{110}-q_{101}-q_{011}+q_{100}+q_{010}+q_{001}-q_{000}.
\]
It is the observed triple-fault risk minus the additive prediction from all lower-order terms. No non-zero-sum contrast is substituted for this estimand. Secondary outcomes identify the first violated invariant, recovered MANIFEST version, WAL truncation offset, watermark, missing directory event, and acknowledged-record loss.

A **composition cliff** is supported only if all three single-fault cells have at least 80% strict pass, the triple-fault cell has at least 50% strict failure, and the three-way risk difference is at least 30 percentage points with a 95% cluster-bootstrap lower bound above zero. It is rejected if the upper bound is below 15 points or if single-fault behavior is already too poor to define a safe-to-fragile transition.

## 7. Statistical analysis

- Report mean ± sample standard deviation over independent implementations, plus 95% intervals. Run-level repeat dispersion is reported separately.
- Use a mixed-effects logistic model with fixed W/M/P effects and interactions, a random intercept for implementation, and model-family clustering when supported by the observed data.
- Use implementation-cluster bootstrap intervals for risk differences. Resample implementations, not technical repeats.
- Use Mann–Whitney U only for independent groups. Use Wilcoxon signed-rank or a paired mixed model for matched seeds/specifications/interventions. The earlier protocol's use of Mann–Whitney for paired comparisons is withdrawn.
- Apply Holm correction to the three primary mechanistic tests: knowledge-probe subgroup contrast, I1 repair contrast, and three-way interaction.
- Report exact numerator/denominator, effect size, interval, corrected p value, missingness, and inapplicable runs. `Not evaluated` is never a pass.
- No pass@k estimate uses technical repeats as `n`. Diversity clusters and the clustering threshold are frozen before the main cohort is unblinded.
- A priori power simulation must use Stage-0 build/failure rates, implementation intraclass correlation, the 20-point minimum practical effect, alpha 0.05, and power 0.80. If the fixed cohort is underpowered, the result is labeled exploratory and the cohort is extended before confirmatory testing.

## 8. Falsification matrix

| Observation | Supported interpretation | What remains unexcluded |
|---|---|---|
| Low probe score; I1 improves both single and combined faults | Knowledge availability contributes | Whether the model could retain facts without intervention |
| High probe score and high single-fault pass; I1 does not help; I2 reduces the three-way interaction | Fact-to-code composition/representation failure | Model-specific reasoning strategies |
| Only I3 helps | General code transfer/repair ability | A specific knowledge or composition mechanism |
| All interventions fall within the equivalence margin | No detected intervention effect | Insufficient power and untested prompts |
| Raw build failure dominates; format-only control restores buildability | Generation-format bottleneck T | Persistence knowledge until builds exist |
| Effect appears in one small model only | Model/configuration-specific result | Family-general and training-corpus claims |
| Triple-fault failure is additive | No nonlinear composition cliff | Local defects may still exist |
| Single faults already fail widely | No safe-to-fragile cliff can be defined | Broad protocol-implementation failure |

## 9. Environment and real-system controls

Durable comparisons use ext4 and XFS on recorded kernels and mount options. tmpfs is a negative control for volatile semantics and is never evidence of durable correctness. The same crash image is copied before each reopen because recovery may truncate or checkpoint it. At least five environment repeats are technical repeats unless independent machines or images are used.

SQLite, LevelDB, and RocksDB adapters are controls for applicability, not human baselines for the TideKV protocol. Report which invariants each adapter can expose, which are native diagnostics, and which are not evaluated. Comparison with Jepsen, Toxiproxy, or Polaris is restricted to shared workload/fault/oracle dimensions; distributed-network, cache-consistency, and production-availability metrics are not interchangeable with single-process persistence checks.

Any suspected new real-system bug requires a minimal reproducer, version/commit, configuration, raw image, independent rerun, and upstream issue/CVE search. It is called novel only after public-record triage; absence of a found report is not proof of novelty.

## 10. Coverage-guided exploration and formal model

Coverage-guided fuzzing complements but does not replace the factorial design. Fuzz the C ABI operation sequence and recovery-file bytes with ASan/UBSan. Record edge coverage, syscall-boundary coverage, crash phase, file role, truncation offset, and unique first-failing invariants. Out-of-process crash/reopen requires a supervisor; an in-process libFuzzer iteration is not a crash test.

The algebraic model enumerates legal persistent/volatile state cuts for a bounded key set and checks S1–S6. It can refute an abstract transition system but cannot prove a compiled implementation or filesystem correct. Source-level symbolic execution is limited to small parsing/checksum transitions unless a full system environment is available.

## 11. Required artifact manifest

Every released result includes: protocol and spec hashes; model/runtime/build configuration; raw prompts and responses; source and binary hashes; generation seeds and decoding parameters; workload/fault descriptors; nonempty logs; crash images or their content hashes; recovery diagnostics; run records; analysis code; environment image digest; CI logs; and a machine-readable claim-to-evidence map. Missing items are listed explicitly rather than replaced by narrative assurance.
