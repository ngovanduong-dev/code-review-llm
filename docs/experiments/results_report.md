# Code Review LLM Evaluation Report (PyRevBench-120 v1.1 TEST_80)

## 1. Experimental Setup

- **Benchmark:** `PyRevBench-120` v1.1 (`manifest_sha256`: `b6c7dd77a406f17f4abed4632f61399c35558d047b4347ad54ca4f032752ee5b`), held-out `TEST_80` split (`80` samples: `40` OSS across `14` permissive-license repositories and `40` controlled; `40` positive / `40` negative; `41` gold defects: `22` semantic, `19` static-detectable).
- **Single-Model Parity:** All LLM-enabled configurations used a single fixed model (`qwen-3.8-27b` on `cerebras`, `temperature=0.1`, `max_llm_calls=6`, `max_input_tokens=12000`, `max_output_tokens=8000`, `rpm_limit=20`, `max_retries=3`).
- **Evaluation Protocol:** 1-to-1 Hungarian matching (`line_tolerance=3`, `require_category=True`), dual reporting (`End-to-End` counting `FAILED` runs' gold defects as `FN`, and `Completed-Only`), False Alarm Rate (`FAR`) on valid negative samples alongside `FP/PR`, PR-clustered paired bootstrap (`B=2000`, `seed=42`, two-sided Phipson-Smyth p-value), and McNemar's test.
- **Completion Coverage:**
  - Tier 1 (4 modes + `--no-verify` ablation, `repeat_idx=1`): `80/80` samples across all 6 configurations.
  - Tier 2 (ContextCRBench policy ablation on `D_HYBRID`, `repeat_idx=1`): `80/80` samples across `DIFF_ONLY`, `DIFF_AST`, `DIFF_AST_INTENT` (plus zero-call `--no-verify` counterparts).
  - Tier 3 (Multi-repeat stability, `repeat_idx=1, 2, 3`): `3/3` complete repeats (`80/80` samples per repeat) across `B_LLM`, `C_CONCAT`, `D_HYBRID`, and `--no-verify` variants.
  - Total unique upstream API calls: `660` (`902,777` actual input tokens, `1,313,628` actual output tokens; `1,872` total sample-level invocations including deterministic SQLite cache replays; `UsageSource=ACTUAL` on 100% of LLM calls).

## 2. Main Mode & Verification Ablation (`TEST_80`, `repeat_idx=1`)

| Configuration | View | Samples | OK/Part/Fail | Micro P | Micro R | Micro F1 | 95% CI (E2E F1) | Macro-Cat F1 | FAR | FP/PR | Actual Tok (In/Out) | p50 ms | p95 ms |
| --- | --- | ---: | ---: | ---: | ---: | ---: | --- | ---: | ---: | ---: | ---: | ---: | ---: |
| `A_STATIC` | End-to-End | 80 | 80/0/0 | 1.000 | 0.463 | 0.633 | [0.471, 0.765] | 0.587 | 0.000 | 0.000 | 0/0 | 1979.2 | 2423.8 |
| `A_STATIC` | Completed-Only | 80 | 80/0/0 | 1.000 | 0.463 | 0.633 | - | 0.587 | 0.000 | 0.000 | 0/0 | 1979.2 | 2423.8 |
| `B_LLM (--no-verify)` | End-to-End | 80 | 71/0/9 | 0.538 | 0.683 | 0.602 | [0.483, 0.711] | 0.494 | 0.257 | 0.338 | 137814/235984 | 2229.6 | 6863.6 |
| `B_LLM (--no-verify)` | Completed-Only | 71 | 71/0/0 | 0.538 | 0.778 | 0.636 | - | 0.517 | 0.257 | 0.338 | 110600/170663 | 2035.0 | 6200.9 |
| `B_LLM` | End-to-End | 80 | 71/0/9 | 0.583 | 0.683 | 0.629 | [0.506, 0.739] | 0.505 | 0.229 | 0.282 | 188052/308549 | 3520.6 | 9650.3 |
| `B_LLM` | Completed-Only | 71 | 71/0/0 | 0.583 | 0.778 | 0.667 | - | 0.532 | 0.229 | 0.282 | 160838/243228 | 3194.6 | 9549.2 |
| `C_CONCAT` | End-to-End | 80 | 74/6/0 | 0.430 | 0.902 | 0.583 | [0.504, 0.661] | 0.472 | 0.250 | 0.613 | 137814/237266 | 4987.0 | 9182.0 |
| `C_CONCAT` | Completed-Only | 74 | 74/0/0 | 0.424 | 0.923 | 0.581 | - | 0.467 | 0.278 | 0.662 | 122098/189266 | 4739.2 | 8879.0 |
| `D_HYBRID (--no-verify)` | End-to-End | 80 | 73/7/0 | 0.578 | 0.902 | 0.705 | [0.604, 0.795] | 0.582 | 0.250 | 0.338 | 138849/241836 | 4780.2 | 9684.5 |
| `D_HYBRID (--no-verify)` | Completed-Only | 73 | 73/0/0 | 0.565 | 0.921 | 0.700 | - | 0.572 | 0.278 | 0.370 | 118602/185836 | 4543.4 | 8962.8 |
| `D_HYBRID` | End-to-End | 80 | 73/7/0 | 0.618 | 0.829 | 0.708 | [0.611, 0.797] | 0.574 | 0.200 | 0.263 | 201602/338577 | 5952.4 | 12312.5 |
| `D_HYBRID` | Completed-Only | 73 | 73/0/0 | 0.604 | 0.842 | 0.703 | - | 0.559 | 0.222 | 0.288 | 181355/282577 | 5632.7 | 12372.2 |

![Mode and Verification Ablation](ablation_modes_f1.png)

## 3. ContextCRBench Policy Ablation (`D_HYBRID`, `TEST_80`, `repeat_idx=1`)

| Context Policy | Verify | OK/Part/Fail | Micro P | Micro R | Micro F1 | 95% CI (E2E F1) | Macro-Cat F1 | FAR | FP/PR | Actual Tok (In/Out) | p95 ms |
| --- | --- | ---: | ---: | ---: | ---: | --- | ---: | ---: | ---: | ---: | ---: |
| `DIFF_ONLY` | True | 67/13/0 | 0.590 | 0.878 | 0.706 | [0.608, 0.796] | 0.528 | 0.275 | 0.312 | 144954/310817 | 10939.1 |
| `DIFF_ONLY` | False | 69/11/0 | 0.557 | 0.951 | 0.703 | [0.617, 0.785] | 0.666 | 0.300 | 0.388 | 99626/233599 | 11478.9 |
| `DIFF_AST` | True | 66/14/0 | 0.643 | 0.878 | 0.742 | [0.652, 0.826] | 0.600 | 0.150 | 0.250 | 189313/312740 | 13938.3 |
| `DIFF_AST` | False | 69/11/0 | 0.609 | 0.951 | 0.743 | [0.667, 0.816] | 0.739 | 0.175 | 0.312 | 135862/231040 | 10910.9 |
| `DIFF_AST_INTENT` | True | 73/7/0 | 0.618 | 0.829 | 0.708 | [0.611, 0.797] | 0.574 | 0.200 | 0.263 | 201602/338577 | 12312.5 |
| `DIFF_AST_INTENT` | False | 73/7/0 | 0.578 | 0.902 | 0.705 | [0.604, 0.795] | 0.582 | 0.250 | 0.338 | 138849/241836 | 9684.5 |

![Context Policy Ablation](ablation_context_f1.png)

**Observation on Context Policies:** Adding enclosing AST definitions and cross-file callee signatures (`DIFF_AST` vs `DIFF_ONLY`) raised End-to-End F1 from `0.706` to `0.742` (`+0.036`) and reduced `FAR` from `0.275` to `0.150` (`-45.5%` relative). Adding PR title/description (`DIFF_AST_INTENT`) halved `PARTIAL` schema-overflow runs (`14` to `7`) by reducing ambiguity, though verbose PR text lowered F1 slightly (`0.708` vs `0.742`) due to extra candidate sensitivity on negative samples (`FAR` `0.200` vs `0.150`).

## 4. Dataset Slice Breakdown (`End-to-End`, `repeat_idx=1`)

| Configuration | `TEST_OSS_40` (F1 / P / R / FAR) | `TEST_CTRL_40` (F1 / P / R / FAR) | `TEST_SEMANTIC` (22 defects, F1 / R) | `TEST_STATIC` (19 defects, F1 / R) |
| --- | --- | --- | --- | --- |
| `A_STATIC` | 0.583 / 1.000 / 0.412 / 0.000 | 0.667 / 1.000 / 0.500 / 0.000 | 0.000 / 0.000 | 1.000 / 1.000 |
| `B_LLM (--no-verify)` | 0.533 / 0.615 / 0.471 / 0.143 | 0.635 / 0.513 / 0.833 / 0.429 | 0.735 / 0.818 | 0.588 / 0.526 |
| `B_LLM` | 0.533 / 0.615 / 0.471 / 0.143 | 0.678 / 0.571 / 0.833 / 0.357 | 0.766 / 0.818 | 0.588 / 0.526 |
| `C_CONCAT` | 0.698 / 0.577 / 0.882 / 0.125 | 0.524 / 0.367 / 0.917 / 0.438 | 0.735 / 0.818 | 0.567 / 1.000 |
| `D_HYBRID (--no-verify)` | 0.769 / 0.682 / 0.882 / 0.125 | 0.667 / 0.524 / 0.917 / 0.438 | 0.735 / 0.818 | 0.844 / 1.000 |
| `D_HYBRID` | 0.686 / 0.667 / 0.706 / 0.125 | 0.721 / 0.595 / 0.917 / 0.313 | 0.766 / 0.818 | 0.780 / 0.842 |
| `D_HYBRID (DIFF_ONLY)` | 0.722 / 0.684 / 0.765 / 0.167 | 0.697 / 0.548 / 0.958 / 0.438 | 0.884 / 0.864 | 0.756 / 0.895 |
| `D_HYBRID (DIFF_AST)` | 0.718 / 0.636 / 0.824 / 0.125 | 0.759 / 0.647 / 0.917 / 0.188 | 0.844 / 0.864 | 0.739 / 0.895 |

## 5. Diff-Size Strata & Localization Tolerance Curves (End-to-End Micro F1)

| Configuration | `SMALL` | `MEDIUM` | `LARGE` | `tol=0` | `tol=1` | `tol=2` | `tol=3` | `tol=5` |
| --- | --- | --- | --- | --- | --- | --- | --- | --- |
| `A_STATIC` | 0.604 | 1.000 | 0.667 | 0.633 | 0.633 | 0.633 | 0.633 | 0.633 |
| `B_LLM (--no-verify)` | 0.651 | 0.000 | 0.333 | 0.559 | 0.581 | 0.581 | 0.602 | 0.602 |
| `B_LLM` | 0.667 | 0.000 | 0.400 | 0.584 | 0.607 | 0.607 | 0.629 | 0.629 |
| `C_CONCAT` | 0.611 | 0.400 | 0.444 | 0.567 | 0.567 | 0.567 | 0.583 | 0.583 |
| `D_HYBRID (--no-verify)` | 0.733 | 0.571 | 0.500 | 0.686 | 0.686 | 0.686 | 0.705 | 0.705 |
| `D_HYBRID` | 0.721 | 0.500 | 0.667 | 0.688 | 0.688 | 0.688 | 0.708 | 0.708 |
| `D_HYBRID (DIFF_ONLY)` | 0.719 | 0.571 | 0.667 | 0.706 | 0.706 | 0.706 | 0.706 | 0.706 |
| `D_HYBRID (DIFF_AST)` | 0.767 | 0.333 | 0.800 | 0.742 | 0.742 | 0.742 | 0.742 | 0.742 |

## 6. Pipeline Funnel & Fix Pre-Verification (`repeat_idx=1`)

Across static-enabled runs, `DifferentialStaticEngine` isolated `295` pre-existing static warnings at `merge_base` (`FilterStatus.PRE_EXISTING`), preventing legacy noise from reaching LLM prompts or final reports:

| Configuration | Raw Static (`AST/Bandit/Ruff`) | Raw LLM | `PRE_EXISTING` | `DROPPED_DUPLICATE` | `DROPPED_UNGROUNDED` | Final Kept | Multi-Source Merged | Fix `VERIFIED` / `UNVERIFIED` / `N/A` |
| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | --- |
| `A_STATIC` | 322 (75/26/221) | 0 | 295 | 8 | 0 | 19 | 8 | 0 / 0 / 19 |
| `B_LLM (--no-verify)` | 0 | 52 | 0 | 0 | 0 | 52 | 0 | 7 / 45 / 0 |
| `B_LLM` | 0 | 52 | 0 | 0 | 4 | 48 | 0 | 7 / 41 / 0 |
| `C_CONCAT` | 322 (75/26/221) | 59 | 295 | 0 | 0 | 86 | 0 | 9 / 50 / 27 |
| `D_HYBRID (--no-verify)` | 322 (75/26/221) | 56 | 295 | 18 | 1 | 64 | 10 | 7 / 48 / 9 |
| `D_HYBRID` | 322 (75/26/221) | 56 | 295 | 18 | 10 | 55 | 10 | 6 / 43 / 6 |
| `D_HYBRID (DIFF_AST)` | 322 (75/26/221) | 52 | 295 | 15 | 8 | 56 | 10 | 4 / 41 / 11 |

`SemanticMerger` eliminated `18` duplicate findings in `D_HYBRID` (producing `10` multi-source corroborated findings) compared to `0` deduplication in `C_CONCAT` (`86` unmerged findings, `FP/PR=0.613`). `SelectiveVerificationFilter` dropped `9` additional low-impact candidates in `D_HYBRID` (`10` total including `1` `code_evidence_mismatch` caught by `DeterministicGroundingGate`), lowering `FAR` from `0.250` to `0.200`.

## 7. Multi-Repeat Stability (`repeat_idx = 1, 2, 3`, 80/80 Samples Each)

| Configuration | Repeats | E2E Precision (Mean +/- SD) | E2E Recall (Mean +/- SD) | E2E F1 (Mean +/- SD) | FAR (Mean +/- SD) | FP/PR (Mean +/- SD) | p95 ms (Mean +/- SD) |
| --- | --- | ---: | ---: | ---: | ---: | ---: | ---: |
| `B_LLM (--no-verify)` | 3/3 | 0.536 +/- 0.015 | 0.675 +/- 0.014 | 0.597 +/- 0.015 | 0.271 +/- 0.038 | 0.348 +/- 0.013 | 7246.9 +/- 349.8 |
| `B_LLM` | 3/3 | 0.576 +/- 0.012 | 0.650 +/- 0.037 | 0.610 +/- 0.017 | 0.233 +/- 0.023 | 0.285 +/- 0.026 | 8987.9 +/- 804.4 |
| `C_CONCAT` | 3/3 | 0.446 +/- 0.014 | 0.902 +/- 0.000 | 0.597 +/- 0.013 | 0.250 +/- 0.050 | 0.575 +/- 0.033 | 9609.0 +/- 555.2 |
| `D_HYBRID (--no-verify)` | 3/3 | 0.577 +/- 0.026 | 0.919 +/- 0.014 | 0.709 +/- 0.020 | 0.250 +/- 0.050 | 0.346 +/- 0.038 | 9816.2 +/- 204.5 |
| `D_HYBRID` | 3/3 | 0.612 +/- 0.017 | 0.846 +/- 0.014 | 0.710 +/- 0.011 | 0.208 +/- 0.038 | 0.275 +/- 0.022 | 12135.0 +/- 764.9 |

## 8. Paired Statistical Inference (PR-Clustered Bootstrap & McNemar)

### 8.1 Primary Pass (`repeat_idx=1`, 80 PR Clusters, `B=2000`, `seed=42`)

| Comparison (Treatment - Baseline) | Delta F1 | 95% CI (Delta F1) | Bootstrap p | McNemar p | Risk Diff | Odds Ratio | n01 / n10 |
| --- | ---: | --- | ---: | ---: | ---: | ---: | --- |
| `D_HYBRID` vs `A_STATIC` | +0.075 | [-0.091, +0.264] | 0.3988 | 0.8597 | -0.025 | 0.882 | 15 / 17 |
| `D_HYBRID` vs `B_LLM` | +0.079 | [+0.017, +0.156] | 0.0090 | 0.0391 | +0.088 | 8.000 | 8 / 1 |
| `D_HYBRID` vs `C_CONCAT` | +0.126 | [+0.052, +0.199] | 0.0020 | 0.0574 | +0.100 | 3.667 | 11 / 3 |
| `D_HYBRID` vs `D_HYBRID (--no-verify)` | +0.004 | [-0.046, +0.051] | 0.8436 | 1.0000 | +0.013 | 1.500 | 3 / 2 |
| `B_LLM` vs `B_LLM (--no-verify)` | +0.027 | [+0.006, +0.056] | 0.0390 | 0.5000 | +0.025 | N/A | 2 / 0 |
| `D_HYBRID (DIFF_AST_INTENT)` vs `D_HYBRID (DIFF_ONLY)` | +0.002 | [-0.107, +0.106] | 0.9815 | 1.0000 | +0.013 | 1.100 | 11 / 10 |
| `D_HYBRID (DIFF_AST_INTENT)` vs `D_HYBRID (DIFF_AST)` | -0.034 | [-0.115, +0.039] | 0.3798 | 0.5811 | -0.038 | 0.625 | 5 / 8 |
| `D_HYBRID (DIFF_AST)` vs `D_HYBRID (DIFF_ONLY)` | +0.036 | [-0.067, +0.142] | 0.5017 | 0.4545 | +0.050 | 1.667 | 10 / 6 |

### 8.2 Pooled 3-Repeat PR-Clustered Comparison (`240` Observations across `80` PR Clusters)

| Comparison (Treatment - Baseline) | Delta F1 | 95% CI (Delta F1) | Bootstrap p | McNemar p | Risk Diff | Odds Ratio | n01 / n10 |
| --- | ---: | --- | ---: | ---: | ---: | ---: | --- |
| `D_HYBRID` vs `A_STATIC` | +0.077 | [-0.086, +0.255] | 0.3748 | 0.8357 | -0.013 | 0.938 | 45 / 48 |
| `D_HYBRID` vs `B_LLM` | +0.099 | [+0.038, +0.172] | 0.0010 | 0.0000 | +0.121 | 8.250 | 33 / 4 |
| `D_HYBRID` vs `C_CONCAT` | +0.113 | [+0.044, +0.180] | 0.0020 | 0.0007 | +0.092 | 3.750 | 30 / 8 |
| `D_HYBRID` vs `D_HYBRID (--no-verify)` | +0.001 | [-0.037, +0.037] | 0.9005 | 1.0000 | +0.004 | 1.167 | 7 / 6 |
| `B_LLM` vs `B_LLM (--no-verify)` | +0.014 | [-0.015, +0.040] | 0.3238 | 0.5078 | +0.013 | 2.000 | 6 / 3 |

## 9. Pareto Trade-offs (Quality vs Latency & Token Cost)

![Quality-Latency Pareto Frontier](pareto_f1_latency.png)

![Quality-Token Cost Pareto Frontier](pareto_f1_tokens.png)

## 10. Qualitative Error Analysis (Real `TEST_80` Case Studies)

1. **`oss_060` (`urllib3/urllib3`, `numeric_overflow`, `src/urllib3/util/retry.py:337`) — Semantic OSS Defect Caught by `D_HYBRID`:**
   - `A_STATIC` reported `0` findings (`FN=1`). `D_HYBRID` accurately localized `src/urllib3/util/retry.py:337` (`FUNCTIONAL`): *"Backoff computation can raise OverflowError for large consecutive error counts"* (`TP=1, FP=0`).
2. **`ctrl_031` (`ctrl/clean-19`, clean negative PR, `core/med1.py:4`) — False Positive Suppressed by `SelectiveVerificationFilter`:**
   - Without verification (`--no-verify`), `D_HYBRID` raised an unactionable maintainability warning (*"Repeated near-identical step helpers"*, `FP=1`). With `SelectiveVerificationFilter` enabled, `py_verify_v1` dropped it (`DROPPED_UNGROUNDED`), restoring `TP=0, FP=0, FN=0`.
3. **`oss_045` (`pytest-dev/pytest`, `_pytest/logging.py:127, 337, 354`) — Grounding Gate Defense + Verifier Recall Trade-off:**
   - `DeterministicGroundingGate` rejected a hallucinated LLM finding at line `127` (`code_evidence_mismatch`) before verification. `D_HYBRID` also caught the real static-detectable `F821` defect at line `354` (*"Undefined name `capture_log` in ValueError message"*, `FixVerificationStatus.VERIFIED`). However, `SelectiveVerificationFilter` dropped both the Ruff `[SIM117]` and LLM findings at line `337` as pure readability suggestions lacking a runtime failure trigger, explaining why verification trims `FAR` (`0.250` -> `0.200`) at a small recall cost (`0.902` -> `0.829`).
4. **`oss_049` (`pytest-dev/pytest`, `unchecked_index_error`, `src/_pytest/nodes.py:546`) — Strict Category Mismatch:**
   - `D_HYBRID` localized line `546` accurately (*"Unguarded access to exc.args[0] may raise IndexError"*), but tagged the category `MAINTAINABILITY` rather than gold `FUNCTIONAL`, yielding `FP=1, FN=1` under strict `require_category=True` evaluation.
5. **`oss_059` (`urllib3/urllib3`, `lru_key_replacement`, `src/urllib3/_collections.py:95`) — Token Ceiling `PARTIAL` Run:**
   - On `oss_059`, the reasoning model exhausted the `8,000`-token `max_output_tokens` budget prior to emitting final JSON (`SCHEMA_ERROR`), causing `D_HYBRID` to degrade gracefully to `RunStatus.PARTIAL` (`FN=1`) while `B_LLM` failed completely (`RunStatus.FAILED`).
