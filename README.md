# code-review-llm

Deterministic-DAG hybrid pull request review engine for Python combining differential static analysis (`Ruff`, `Bandit`, custom AST probes) with bounded AST context packaging, structured LLM review, deterministic AST evidence grounding, selective verification filtering, and SARIF 2.1.0 reporting.

## Architecture Overview

`code-review-llm` executes a fixed, cycle-free 8-stage pipeline with hard file, diff-line, token, call-count, and timeout budgets:

1. **Ingest and Guardrails:** Parses unified diffs (`LEFT`/`RIGHT` coordinates) from local git, snapshot pairs, GitHub REST PRs, or HMAC-SHA256 webhooks with traversal/symlink rejection, origin-boundary SSRF checks, fork PR blocking, and `MISSING_PATCH` tracking.
2. **Differential Static Analysis:** Runs `Ruff`, `Bandit`, and `AST01`-`AST06` on both `merge_base` and `head`, projecting line numbers through the unified diff to isolate `PRE_EXISTING` warnings from newly introduced defects.
3. **Deterministic Grounding Gate:** Validates file aliases (renames), line bounds, hunk membership, verbatim `code_evidence`, and AST identifier existence (excluding `sys.stdlib_module_names` and remediation lead-ins).
4. **Bounded AST Context Packaging:** Extracts enclosing functions/classes, imports, cross-file callee signatures, and PR intent under three controlled policies (`DIFF_ONLY`, `DIFF_AST`, `DIFF_AST_INTENT`) within `max_input_tokens`.
5. **Structured LLM Review:** Invokes `py_review_v1` with `<untrusted_*>` XML fencing, strict Pydantic JSON output, and `RateLimitedRouter` pacing/retries.
6. **Selective Verification Filter:** Runs `py_verify_v1` (toggleable via `--no-verify`) to audit static and LLM candidates (`KEEP`, `DROP`, `NEEDS_VERIFICATION`).
7. **Semantic Merger and AST Fix Pre-Verifier:** Clusters findings across tools by rule family and token overlap (`tol=2`, `>=0.45`), preserves multi-source attribution, and AST-validates `suggested_fix` patches (`VERIFIED` / `UNVERIFIED` / `NOT_APPLICABLE`).
8. **5-Dimension / 5-Status Quality Rubric and Reporters:** Evaluates `FUNCTIONAL`, `SECURITY`, `PERFORMANCE`, `MAINTAINABILITY`, and `CONVENTION` (`ISSUES_FOUND`, `NEEDS_VERIFICATION`, `NO_ISSUES_OBSERVED`, `INSUFFICIENT_INFO`, `NOT_APPLICABLE`) and emits deterministic redacted JSON, injection-safe Markdown, and SARIF 2.1.0.

### Experimental Modes

| Mode | Differential Static | `<static_signals>` in Prompt | Selective Verification | Cross-Source Merge | Default `context_policy` |
| --- | --- | --- | --- | --- | --- |
| `A_STATIC` | Yes | N/A (`0` LLM calls) | No | Static-only | `NOT_APPLICABLE` |
| `B_LLM` | No | No | Optional (`--no-verify`) | LLM-only | `DIFF_AST_INTENT` |
| `C_CONCAT` | Yes | No | No | No (`concat\|...`) | `DIFF_AST_INTENT` |
| `D_HYBRID` | Yes | Yes (token-budgeted) | Optional (`--no-verify`) | Yes (multi-source) | `DIFF_AST_INTENT` |

## Installation and Usage

### Local Installation (`uv`)

```bash
git clone https://github.com/ngovanduong-dev/code-review-llm.git
cd code-review-llm
uv sync --frozen
```

### CLI Reference

```bash
# Initialize SQLite WAL database (20-table schema)
uv run code-review-llm init-db --db ./code_review_llm.db

# Run offline static differential review (JSON and SARIF 2.1.0)
uv run code-review-llm review . --base HEAD~1 --head HEAD --mode A_STATIC --db ./code_review_llm.db --format json --output ./review.json
uv run code-review-llm review . --base HEAD~1 --head HEAD --mode A_STATIC --db ./code_review_llm.db --format sarif --output ./review.sarif

# Run hybrid LLM review (requires explicit --allow-external-llm opt-in)
uv run code-review-llm review . --base HEAD~1 --head HEAD --mode D_HYBRID --provider cerebras --model qwen-3.8-27b --allow-external-llm --db ./code_review_llm.db

# Review a GitHub Pull Request and optionally publish comments
uv run code-review-llm review-pr owner/repo 42 --mode D_HYBRID --provider cerebras --model qwen-3.8-27b --allow-external-llm --format sarif --output ./pr42.sarif

# Start web dashboard and webhook receiver
uv run code-review-llm serve --db ./code_review_llm.db --host 127.0.0.1 --port 8000

# Inspect stored runs, export JSON, or purge expired 7-day raw artifacts
uv run code-review-llm history --db ./code_review_llm.db --limit 20
uv run code-review-llm export 1 --db ./code_review_llm.db --output ./run1.json
uv run code-review-llm purge --db ./code_review_llm.db
```

### Docker and Production Service

```bash
cp .env.example .env
docker compose up --build
```

For `$0` cloud deployment on Render.com (`render.yaml`) or Hugging Face Spaces (`Dockerfile`), async GitHub webhook execution (`CODE_REVIEW_LLM_WEBHOOK_AUTORUN=true`), live PR Console triggers (`POST /api/reviews/github`), operator auth (`CODE_REVIEW_LLM_API_TOKEN`), and per-repository `.code-review-llm.yaml` configuration, see [docs/deployment.md](docs/deployment.md) and [DESIGN.md](DESIGN.md).

### GitHub Action

Reference `./action.yml` in a workflow (inputs are passed strictly through `env:` blocks):

```yaml
- uses: ./
  with:
    repo: ${{ github.repository }}
    pr-number: ${{ github.event.pull_request.number }}
    mode: A_STATIC
    format: sarif
    output: code-review-llm.sarif
```

## PyRevBench-120 v1.1 Benchmark

`datasets/pyrevbench_120/` contains `120` Python PR snapshots (`40` Dev / `80` Held-out Test; `60` permissive-license OSS commits across `15` repositories and `60` controlled samples; `60` positive / `60` negative) with zero `(repo, bug_family)` split leakage and SHA-256 manifest verification (`b6c7dd77a406f17f4abed4632f61399c35558d047b4347ad54ca4f032752ee5b`).

The held-out `TEST_80` split contains `40` positive PRs (`41` gold defects: `22` semantic, `19` static-detectable) and `40` negative PRs (`40` OSS / `40` controlled).

## Official `TEST_80` Results

All LLM-enabled experiments were evaluated under single-model parity (`qwen-3.8-27b` via `cerebras`, `temperature=0.1`, `max_llm_calls=6`, `max_input_tokens=12000`, `max_output_tokens=8000`) using 1-to-1 Hungarian matching (`line_tolerance=3`, `require_category=True`). Metrics are reported both **End-to-End** (`FAILED` runs' gold defects counted as `FN`) and **Completed-Only**.

| Configuration (`repeat_idx=1`) | OK/Part/Fail | E2E P | E2E R | E2E F1 | E2E 95% CI | E2E FAR | FP/PR | Comp-Only F1 | Actual Tok (In/Out) | p95 ms |
| --- | ---: | ---: | ---: | ---: | --- | ---: | ---: | ---: | ---: | ---: |
| `A_STATIC` | 80/0/0 | 1.000 | 0.463 | 0.633 | [0.471, 0.765] | 0.000 | 0.000 | 0.633 | 0 / 0 | 2423.8 |
| `B_LLM (--no-verify)` | 71/0/9 | 0.538 | 0.683 | 0.602 | [0.483, 0.711] | 0.257 | 0.338 | 0.636 | 137814 / 235984 | 6863.6 |
| `B_LLM` | 71/0/9 | 0.583 | 0.683 | 0.629 | [0.506, 0.739] | 0.229 | 0.282 | 0.667 | 188052 / 308549 | 9650.3 |
| `C_CONCAT` | 74/6/0 | 0.430 | 0.902 | 0.583 | [0.504, 0.661] | 0.250 | 0.613 | 0.581 | 137814 / 237266 | 9182.0 |
| `D_HYBRID (--no-verify)` | 73/7/0 | 0.578 | 0.902 | 0.705 | [0.604, 0.795] | 0.250 | 0.338 | 0.700 | 138849 / 241836 | 9684.5 |
| `D_HYBRID (DIFF_AST_INTENT)` | 73/7/0 | 0.618 | 0.829 | 0.708 | [0.611, 0.797] | 0.200 | 0.263 | 0.703 | 201602 / 338577 | 12312.5 |
| `D_HYBRID (DIFF_ONLY)` | 67/13/0 | 0.590 | 0.878 | 0.706 | [0.608, 0.796] | 0.275 | 0.312 | 0.697 | 144954 / 310817 | 10939.1 |
| `D_HYBRID (DIFF_AST)` | 66/14/0 | 0.643 | 0.878 | 0.742 | [0.652, 0.826] | 0.150 | 0.250 | 0.729 | 189313 / 312740 | 13938.3 |

### Multi-Repeat Stability (`3/3` Repeats on `TEST_80`)

| Configuration | Repeats | E2E Precision (Mean +/- SD) | E2E Recall (Mean +/- SD) | E2E F1 (Mean +/- SD) | FAR (Mean +/- SD) |
| --- | --- | ---: | ---: | ---: | ---: |
| `B_LLM (--no-verify)` | 3/3 | 0.536 +/- 0.015 | 0.675 +/- 0.014 | 0.597 +/- 0.015 | 0.271 +/- 0.038 |
| `B_LLM` | 3/3 | 0.576 +/- 0.012 | 0.650 +/- 0.037 | 0.610 +/- 0.017 | 0.233 +/- 0.023 |
| `C_CONCAT` | 3/3 | 0.446 +/- 0.014 | 0.902 +/- 0.000 | 0.597 +/- 0.013 | 0.250 +/- 0.050 |
| `D_HYBRID (--no-verify)` | 3/3 | 0.577 +/- 0.026 | 0.919 +/- 0.014 | 0.709 +/- 0.020 | 0.250 +/- 0.050 |
| `D_HYBRID` | 3/3 | 0.612 +/- 0.017 | 0.846 +/- 0.014 | 0.710 +/- 0.011 | 0.208 +/- 0.038 |

### Cross-Model Verification (`TEST_OSS_40`)

To verify that the hybrid architecture transfers beyond the primary reasoning model (`qwen-3.8-27b`), `B_LLM` and `D_HYBRID` (`DIFF_AST_INTENT`, `verify_enabled=True`) were evaluated on the 40 open-source PRs of `TEST_80` (`17` gold defects) using `gemini-3.5-flash-lite` (default `$0` runtime model):

| Model & Mode | OK/Part/Fail | E2E P | E2E R | E2E F1 | FAR | FP/PR | Actual Tok (In/Out) | p95 ms |
| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| `qwen-3.8-27b` · `B_LLM` | 33/0/7 | 0.615 | 0.471 | 0.533 | 0.143 | 0.152 | 111257 / 197207 | 11197.2 |
| `qwen-3.8-27b` · `D_HYBRID` | 34/6/0 | 0.667 | 0.706 | 0.686 | 0.125 | 0.150 | 120091 / 215792 | 13410.1 |
| `gemini-3.5-flash-lite` · `B_LLM` | 40/0/0 | 0.667 | 0.118 | 0.200 | 0.000 | 0.025 | 71794 / 2661 | 5833.4 |
| `gemini-3.5-flash-lite` · `D_HYBRID` | 40/0/0 | 0.778 | 0.412 | 0.538 | 0.000 | 0.050 | 81846 / 3457 | 10656.1 |

`D_HYBRID` significantly outperformed `B_LLM` on both models (Gemini `ΔF1=+0.338`, `p=0.0070`; Qwen `ΔF1=+0.152`, `p=0.0420`). Full details are in [docs/experiments/cross_model_gemini.md](docs/experiments/cross_model_gemini.md) and [docs/experiments/cross_model_gemini.json](docs/experiments/cross_model_gemini.json).

Full statistical breakdowns, PR-clustered bootstrap CIs, McNemar tests, candidate funnel metrics, and qualitative case studies are available in [docs/experiments/results_report.md](docs/experiments/results_report.md) and [docs/experiments/summary.json](docs/experiments/summary.json).

- [Mode and Verification Ablation Chart](docs/experiments/ablation_modes_f1.png)
- [Context Policy Ablation Chart](docs/experiments/ablation_context_f1.png)
- [Quality-Latency Pareto Chart](docs/experiments/pareto_f1_latency.png)
- [Quality-Token Cost Pareto Chart](docs/experiments/pareto_f1_tokens.png)

## Reproducibility

### Clean-Room Verification and Offline Evaluation

```bash
git clone https://github.com/ngovanduong-dev/code-review-llm.git
cd code-review-llm
uv sync --frozen
uv run python -m evaluation.validate_dataset
uv run pytest -q
uv run code-review-llm init-db --db ./tmp_demo.db
uv run code-review-llm review . --base HEAD~1 --head HEAD --mode A_STATIC --exclude "datasets/*" --db ./tmp_demo.db --format json --output ./tmp_demo.json
uv run code-review-llm review . --base HEAD~1 --head HEAD --mode A_STATIC --exclude "datasets/*" --db ./tmp_demo.db --format sarif --output ./tmp_demo.sarif
uv run python -m evaluation.runner datasets/pyrevbench_120 ./tmp_eval.db A_STATIC test 1
```

### Live Checkpointed Benchmark Run

```bash
export CEREBRAS_API_KEY="your-key"
uv run python -m evaluation.runner datasets/pyrevbench_120 ./eval_checkpoints.db D_HYBRID test 1 \
  --provider cerebras --model qwen-3.8-27b --context-policy DIFF_AST_INTENT \
  --rpm-limit 20 --allow-external-llm --ablation-zero-call --experiment-id t1_d_hybrid
```

## Limitations and Threats to Validity

- **Python Scope and Token Ceiling:** Static differential analysis and AST grounding target Python (`.py`/`.pyi`) changes only. Reasoning models (`qwen-3.8-27b`) share `max_output_tokens=8000` across internal reasoning and JSON output, producing `7/80` `PARTIAL` runs in `D_HYBRID` and `9/80` `FAILED` runs in `B_LLM` during primary pass `repeat_idx=1`.
- **Single-Model Primary Parity + Cross-Model Subset:** The full `TEST_80` ablation suite locks one fixed model (`qwen-3.8-27b`) at `temperature=0.1` to isolate pipeline effects without confounding provider switches; a complementary cross-model check on `TEST_OSS_40` (`gemini-3.5-flash-lite`) confirms the same hybrid gain (`ΔF1=+0.338`, `p=0.0070`) with zero schema errors and lower recall due to shorter non-thinking output.
- **Category Strictness and Verification Recall Trade-off:** Under strict `require_category=True` matching, valid findings localized to exact lines with an adjacent category label (`MAINTAINABILITY` vs `FUNCTIONAL`) count as `FP+FN`. `SelectiveVerificationFilter` lowers `FAR` (`0.250` -> `0.200`) by dropping low-impact style warnings, occasionally suppressing valid maintainability candidates.
- **Benchmark Scale:** `PyRevBench-120` covers `80` held-out test PRs (`40` OSS from `14` repositories, `40` controlled); statistical power is sufficient to establish significant `D_HYBRID` gains over `B_LLM` (`p=0.0090`) and `C_CONCAT` (`p=0.0020`), while smaller differences between context policies remain within 95% bootstrap intervals.
