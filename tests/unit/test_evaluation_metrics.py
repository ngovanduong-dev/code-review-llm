import itertools
import math
import random
import subprocess
import sys
from pathlib import Path

from evaluation import (
    CachingReplayProvider,
    CheckpointStore,
    ExperimentComparisonRow,
    GoldDefect,
    MetricTriple,
    SampleEvalRecord,
    build_sample_mcnemar_outcomes,
    evaluate_records,
    hungarian_min_cost,
    match_predictions_to_gold,
    mcnemar_test,
    paired_cluster_bootstrap,
    run_experiment,
    run_zero_call_verify_ablation,
    write_evaluation_bundle,
)
from pydantic import BaseModel

from code_review_llm.analyzers import DifferentialStaticEngine, StaticToolOutput
from code_review_llm.diff import ParsedFileDiff
from code_review_llm.domain import (
    CallStatus,
    Category,
    ContextPolicy,
    DiffSide,
    EvidenceStatus,
    ExecutionMode,
    FindingCandidate,
    FindingKind,
    FixVerificationStatus,
    ReviewFinding,
    ReviewPolicy,
    RunStatus,
    Severity,
    SourceType,
    UsageSource,
)
from code_review_llm.llm import (
    LLMCandidateItem,
    LLMReviewOutput,
    LLMVerifyDecision,
    LLMVerifyOutput,
    ProviderResponse,
)

DATASET_DIR = Path(__file__).resolve().parents[2] / "datasets" / "pyrevbench_120"
REPO_ROOT = Path(__file__).resolve().parents[2]


def _pred(
    fp_id: str,
    file_path: str,
    start: int,
    end: int,
    cat: Category = Category.FUNCTIONAL,
    side: DiffSide = DiffSide.RIGHT,
) -> ReviewFinding:
    return ReviewFinding(
        issue_fingerprint=fp_id,
        file_path=file_path,
        diff_side=side,
        start_line=start,
        end_line=end,
        category=cat,
        finding_kind=FindingKind.DEFECT,
        severity=Severity.HIGH,
        evidence_status=EvidenceStatus.GROUNDED,
        title=f"Issue {fp_id}",
        explanation="Explanation",
        code_evidence="x = 1",
        fix_verification_status=FixVerificationStatus.NOT_APPLICABLE,
        sources=[SourceType.AST_CUSTOM],
    )


def _gold(
    did: str,
    file_path: str,
    start: int,
    end: int,
    cat: Category = Category.FUNCTIONAL,
    side: DiffSide = DiffSide.RIGHT,
) -> GoldDefect:
    return GoldDefect(
        defect_id=did,
        file_path=file_path,
        diff_side=side,
        start_line=start,
        end_line=end,
        category=cat,
        severity=Severity.HIGH,
        bug_family="test_family",
        description="Gold bug",
        is_static_detectable=True,
    )


def _rec(
    sid: str,
    is_neg: bool = False,
    status: RunStatus = RunStatus.COMPLETED,
    preds: tuple[ReviewFinding, ...] = (),
    gold: tuple[GoldDefect, ...] = (),
    cluster_id: str | None = None,
    repeat_idx: int = 1,
    latency_ms: float = 10.0,
    usage_source: UsageSource = UsageSource.NONE,
    in_tok: int = 0,
    out_tok: int = 0,
    llm_calls: int = 0,
) -> SampleEvalRecord:
    return SampleEvalRecord(
        sample_id=sid,
        split="test",
        origin="controlled",
        diff_size_stratum="SMALL",
        is_negative=is_neg,
        run_status=status,
        is_full_coverage=(status == RunStatus.COMPLETED),
        latency_ms=latency_ms,
        llm_calls=llm_calls,
        input_tokens=in_tok,
        output_tokens=out_tok,
        usage_source=usage_source,
        predictions=preds,
        gold_defects=gold,
        cluster_id=cluster_id or sid,
        repeat_idx=repeat_idx,
    )


def _brute_force_min_cost(mat: list[list[float]]) -> float:
    n_rows = len(mat)
    n_cols = len(mat[0]) if n_rows else 0
    k = min(n_rows, n_cols)
    best = float("inf")
    for rows in itertools.combinations(range(n_rows), k):
        for cols in itertools.permutations(range(n_cols), k):
            cost = sum(mat[r][c] for r, c in zip(rows, cols, strict=True))
            if cost < best:
                best = cost
    return best


def test_hungarian_bruteforce_oracle_and_matching_edge_cases() -> None:
    assert hungarian_min_cost([]) == {}
    assert hungarian_min_cost([[], []]) == {}

    rng = random.Random(2026)
    shapes = [(1, 4), (4, 1), (2, 5), (5, 2), (3, 3), (4, 6), (6, 4), (6, 6)]
    for trial in range(150):
        r, c = shapes[trial % len(shapes)]
        if trial % 5 == 0:
            mat = [[float(rng.choice([-1_000_000, -100, 0])) for _ in range(c)] for _ in range(r)]
        else:
            mat = [[rng.uniform(-1_000_000.0, 50.0) for _ in range(c)] for _ in range(r)]
        assign = hungarian_min_cost(mat)
        assert len(assign) == min(r, c)
        assert len(set(assign.values())) == len(assign)
        actual_cost = sum(mat[row][col] for row, col in assign.items())
        oracle_cost = _brute_force_min_cost(mat)
        assert abs(actual_cost - oracle_cost) < 1e-6

    double_preds = [_pred("p1", "./a\\sub.py", 5, 5), _pred("p2", "a/sub.py", 6, 6)]
    single_gold = [_gold("g1", "a/sub.py", 5, 5)]
    out_dc = match_predictions_to_gold(double_preds, single_gold, line_tolerance=2)
    assert out_dc.tp == 1 and out_dc.fp == 1 and out_dc.fn == 0

    multiline_pred = [_pred("pm", "m.py", 10, 20)]
    multiline_gold = [_gold("gm", "m.py", 18, 25)]
    out_ov = match_predictions_to_gold(multiline_pred, multiline_gold, line_tolerance=0)
    assert out_ov.tp == 1 and out_ov.matched_pairs[0].line_distance == 0

    wrong_side = match_predictions_to_gold(
        [_pred("pl", "s.py", 5, 5, side=DiffSide.LEFT)],
        [_gold("gr", "s.py", 5, 5, side=DiffSide.RIGHT)],
        line_tolerance=3,
    )
    assert wrong_side.tp == 0 and wrong_side.fp == 1 and wrong_side.fn == 1

    cat_pref = match_predictions_to_gold(
        [
            _pred("p_sec", "c.py", 10, 10, cat=Category.SECURITY),
            _pred("p_func", "c.py", 10, 10, cat=Category.FUNCTIONAL),
        ],
        [_gold("g_func", "c.py", 10, 10, cat=Category.FUNCTIONAL)],
        line_tolerance=3,
        require_category=False,
    )
    assert cat_pref.tp == 1 and cat_pref.matched_pairs[0].pred_index == 1

    huge_tol = match_predictions_to_gold(
        [_pred("p_far", "f.py", 1, 1)],
        [_gold("g_far", "f.py", 50_000, 50_000)],
        line_tolerance=100_000,
    )
    assert huge_tol.tp == 1 and huge_tol.matched_pairs[0].line_distance == 49_999


def test_zero_denom_na_far_and_end_to_end_partial_failed_views() -> None:
    empty = MetricTriple.from_counts(0, 0, 0)
    assert empty.precision is None and empty.recall is None and empty.f1 is None

    neg_only = MetricTriple.from_counts(0, 2, 0)
    assert neg_only.precision == 0.0 and neg_only.recall is None and neg_only.f1 is None

    missed_pos = MetricTriple.from_counts(0, 0, 2)
    assert missed_pos.precision is None and missed_pos.recall == 0.0 and missed_pos.f1 == 0.0

    empty_summary = evaluate_records([])
    assert empty_summary.end_to_end.sample_count == 0
    assert empty_summary.end_to_end.latency_p50_ms is None
    assert empty_summary.end_to_end.latency_p95_ms is None
    assert empty_summary.end_to_end.far is None
    assert empty_summary.end_to_end.fp_per_pr is None

    single_summary = evaluate_records([_rec("only", is_neg=True, latency_ms=42.5)])
    assert single_summary.end_to_end.latency_p50_ms == 42.5
    assert single_summary.end_to_end.latency_p95_ms == 42.5

    records = [
        _rec(
            "pos_ok",
            is_neg=False,
            status=RunStatus.COMPLETED,
            preds=(_pred("p1", "a.py", 1, 1),),
            gold=(_gold("g1", "a.py", 1, 1),),
            latency_ms=10.0,
            usage_source=UsageSource.ACTUAL,
            in_tok=100,
            out_tok=25,
            llm_calls=1,
        ),
        _rec(
            "pos_partial",
            is_neg=False,
            status=RunStatus.PARTIAL,
            preds=(_pred("p_part", "p.py", 2, 2), _pred("fp_part", "p.py", 9, 9)),
            gold=(_gold("gp", "p.py", 2, 2),),
            latency_ms=30.0,
            usage_source=UsageSource.ACTUAL,
            in_tok=120,
            out_tok=30,
            llm_calls=1,
        ),
        _rec(
            "pos_fail",
            is_neg=False,
            status=RunStatus.FAILED,
            preds=(_pred("stale_p", "b.py", 1, 1),),
            gold=(_gold("g2", "b.py", 1, 1), _gold("g3", "b.py", 5, 5)),
            latency_ms=50.0,
            usage_source=UsageSource.ACTUAL,
            in_tok=80,
            out_tok=0,
            llm_calls=1,
        ),
        _rec(
            "neg_fail",
            is_neg=True,
            status=RunStatus.FAILED,
            preds=(_pred("stale_neg", "n0.py", 1, 1),),
            latency_ms=40.0,
            usage_source=UsageSource.NONE,
            llm_calls=1,
        ),
        _rec(
            "neg_fp",
            is_neg=True,
            status=RunStatus.COMPLETED,
            preds=(_pred("fp1", "c.py", 1, 1), _pred("fp2", "c.py", 2, 2)),
            latency_ms=15.0,
            usage_source=UsageSource.ESTIMATED,
            in_tok=60,
            out_tok=10,
            llm_calls=1,
        ),
        _rec("neg_clean", is_neg=True, status=RunStatus.COMPLETED, latency_ms=12.0),
    ]
    summary = evaluate_records(records)
    e2e = summary.end_to_end
    comp = summary.completed_only

    assert comp.sample_count == 3
    assert comp.completed_samples == 3 and comp.partial_samples == 0 and comp.failed_samples == 0
    assert comp.micro.tp == 1 and comp.micro.fp == 2 and comp.micro.fn == 0

    assert e2e.sample_count == 6
    assert e2e.completed_samples == 3 and e2e.partial_samples == 1 and e2e.failed_samples == 2
    assert e2e.positive_samples == 3 and e2e.negative_samples == 3
    assert e2e.valid_negative_samples == 2 and e2e.failed_negative_samples == 1
    assert e2e.micro.tp == 2 and e2e.micro.fp == 3 and e2e.micro.fn == 2
    assert e2e.far == 0.5
    assert e2e.neg_fp_per_pr == 1.0
    assert e2e.fp_per_pr == 0.75
    assert e2e.tokens_by_usage_source[UsageSource.ACTUAL.value] == {
        "samples": 3,
        "input_tokens": 300,
        "output_tokens": 55,
    }


def test_paired_cluster_bootstrap_and_mcnemar_edge_cases() -> None:
    same_a = [
        _rec(
            f"s{i}",
            is_neg=(i >= 4),
            preds=(_pred(f"p{i}", "a.py", 1, 1),) if i < 2 else (),
            gold=(_gold(f"g{i}", "a.py", 1, 1),) if i < 4 else (),
            cluster_id=f"c{i // 2}",
            repeat_idx=r,
        )
        for i in range(6)
        for r in (1, 2)
    ]
    boot_same = paired_cluster_bootstrap(same_a, same_a, n_resamples=100, seed=7)
    assert boot_same.n_clusters == 3
    assert boot_same.n_samples == 12
    assert boot_same.micro_f1.delta == 0.0
    assert boot_same.micro_f1.p_value == 1.0

    mixed_a = [
        _rec("neg_0", is_neg=True, preds=(_pred("nfp0", "a.py", 1, 1),), cluster_id="neg_0"),
        _rec("neg_1", is_neg=True, cluster_id="neg_1"),
        _rec("neg_2", is_neg=True, cluster_id="neg_2"),
        _rec("pos_0", is_neg=False, gold=(_gold("gp0", "b.py", 1, 1),), cluster_id="pos_0"),
    ]
    mixed_b = [
        _rec("neg_0", is_neg=True, cluster_id="neg_0"),
        _rec("neg_1", is_neg=True, cluster_id="neg_1"),
        _rec("neg_2", is_neg=True, cluster_id="neg_2"),
        _rec(
            "pos_0",
            is_neg=False,
            preds=(_pred("pb0", "b.py", 1, 1),),
            gold=(_gold("gp0", "b.py", 1, 1),),
            cluster_id="pos_0",
        ),
    ]
    boot_mixed = paired_cluster_bootstrap(mixed_a, mixed_b, n_resamples=80, seed=11)
    assert 0 < boot_mixed.micro_f1.valid_resamples < 80
    assert boot_mixed.micro_f1.p_value is not None and 0.0 < boot_mixed.micro_f1.p_value <= 1.0
    assert 0 < boot_mixed.far.valid_resamples <= 80

    boot_b = [
        _rec(
            f"m{i}",
            preds=(_pred(f"pa{i}", "a.py", 1, 1),) if i % 2 == 0 else (),
            gold=(_gold(f"mg{i}", "a.py", 1, 1),),
            cluster_id=f"mc{i // 2}",
        )
        for i in range(10)
    ]
    boot_b_better = [
        _rec(
            f"m{i}",
            preds=(_pred(f"pb{i}", "a.py", 1, 1),),
            gold=(_gold(f"mg{i}", "a.py", 1, 1),),
            cluster_id=f"mc{i // 2}",
        )
        for i in range(10)
    ]
    rep1 = paired_cluster_bootstrap(boot_b, boot_b_better, n_resamples=200, seed=42)
    rep2 = paired_cluster_bootstrap(boot_b, boot_b_better, n_resamples=200, seed=42)
    assert rep1 == rep2
    assert rep1.micro_f1.delta is not None and rep1.micro_f1.delta > 0.0
    assert rep1.micro_f1.p_value is not None and 0.0 < rep1.micro_f1.p_value <= 1.0

    oa_m, ob_m = build_sample_mcnemar_outcomes(boot_b, boot_b_better)
    assert len(oa_m) == 10 and sum(oa_m) == 5 and sum(ob_m) == 10

    zero_disc = mcnemar_test([True, False, True], [True, False, True])
    assert zero_disc.p_value == 1.0 and zero_disc.odds_ratio is None

    oa_25 = [False] * 20 + [True] * 5
    ob_25 = [True] * 20 + [False] * 5
    res_25 = mcnemar_test(oa_25, ob_25)
    assert res_25.method == "exact_binomial"
    expected_25 = min(1.0, 2.0 * math.ldexp(sum(math.comb(25, i) for i in range(6)), -25))
    assert abs(res_25.p_value - expected_25) < 1e-12

    oa_26 = [False] * 13 + [True] * 13
    ob_26 = [True] * 13 + [False] * 13
    res_tie = mcnemar_test(oa_26, ob_26)
    assert res_tie.method == "chi2_continuity_corrected"
    assert res_tie.chi2_stat == 0.0 and res_tie.p_value == 1.0

    oa_large = [False] * 24 + [True] * 6
    ob_large = [True] * 24 + [False] * 6
    res_chi2 = mcnemar_test(oa_large, ob_large)
    assert res_chi2.method == "chi2_continuity_corrected"
    expected_chi2 = (17.0**2) / 30.0
    assert res_chi2.chi2_stat is not None and abs(res_chi2.chi2_stat - expected_chi2) < 1e-12
    assert abs(res_chi2.p_value - math.erfc(math.sqrt(expected_chi2 / 2.0))) < 1e-12


class _CountingFakeProvider:
    provider_name = "fake_remote"

    def __init__(
        self,
        target_file: str,
        target_line: int,
        code_ev: str,
        review_latency_ms: int = 1900,
    ) -> None:
        self.calls = 0
        self.target_file = target_file
        self.target_line = target_line
        self.code_ev = code_ev
        self.review_latency_ms = review_latency_ms
        self.fail_review = False

    def generate_structured(
        self,
        system_prompt: str,
        user_prompt: str,
        schema_cls: type[BaseModel],
        model_name: str,
        temperature: float = 0.1,
        max_output_tokens: int = 4096,
        timeout_seconds: int = 60,
    ) -> ProviderResponse:
        self.calls += 1
        if schema_cls is LLMReviewOutput and self.fail_review:
            return ProviderResponse(
                call_status=CallStatus.PROVIDER_ERROR,
                resolved_model_name=model_name,
                latency_ms=45,
                error_detail="HTTP 429 rate limited",
                retryable=False,
            )
        if schema_cls is LLMReviewOutput:
            out: BaseModel = LLMReviewOutput(
                findings=[
                    LLMCandidateItem(
                        file_path=self.target_file,
                        diff_side=DiffSide.RIGHT,
                        start_line=self.target_line,
                        end_line=self.target_line,
                        category=Category.FUNCTIONAL,
                        finding_kind=FindingKind.DEFECT,
                        severity=Severity.HIGH,
                        evidence_status=EvidenceStatus.GROUNDED,
                        title="Grounded synthetic issue",
                        explanation="Synthetic finding grounded on added diff line",
                        code_evidence=self.code_ev,
                    )
                ]
            )
            lat = self.review_latency_ms
        else:
            out = LLMVerifyOutput(
                decisions=[LLMVerifyDecision(candidate_index=0, verdict="DROP", reason="ablation drop")]
            )
            lat = 250
        return ProviderResponse(
            call_status=CallStatus.SUCCESS,
            resolved_model_name=model_name,
            parsed=out,
            raw_text=out.model_dump_json(),
            input_tokens=120,
            output_tokens=40,
            usage_source=UsageSource.ACTUAL,
            latency_ms=lat,
        )


class _UnsortedStubStaticEngine(DifferentialStaticEngine):
    def __init__(self) -> None:
        super().__init__()
        self.calls = 0

    def analyze(
        self,
        parsed_files: list[ParsedFileDiff],
        base_contents: dict[str, str],
        head_contents: dict[str, str],
    ) -> StaticToolOutput:
        self.calls += 1
        pf = next(p for p in parsed_files if p.hunks and p.all_changed_right_lines)
        ln = min(pf.all_changed_right_lines)
        c1 = FindingCandidate(
            file_path=pf.display_path,
            source_type=SourceType.AST_CUSTOM,
            diff_side=DiffSide.RIGHT,
            start_line=ln,
            end_line=ln,
            category=Category.CONVENTION,
            severity=Severity.LOW,
            title="Z stub",
            raw_message="z issue",
            code_evidence="",
            rule_code="AST99",
        )
        c2 = FindingCandidate(
            file_path=pf.display_path,
            source_type=SourceType.AST_CUSTOM,
            diff_side=DiffSide.RIGHT,
            start_line=ln,
            end_line=ln,
            category=Category.CONVENTION,
            severity=Severity.LOW,
            title="A stub",
            raw_message="a issue",
            code_evidence="",
            rule_code="AST98",
        )
        ordered = [c1, c2] if self.calls % 2 == 1 else [c2, c1]
        return StaticToolOutput(candidates=ordered, errors=[])


def _first_changed_target() -> tuple[str, int, str]:
    from evaluation import load_dataset_sample_ingest
    from evaluation.validate_dataset import DatasetManifest

    manifest = DatasetManifest.model_validate_json(
        (DATASET_DIR / "manifest.json").read_text(encoding="utf-8")
    )
    dev_ids = sorted(e.sample_id for e in manifest.samples if e.split == "dev")
    ing, _ = load_dataset_sample_ingest(DATASET_DIR, dev_ids[0])
    pf = next(p for p in ing.parsed_files if p.hunks and p.all_changed_right_lines)
    ln = min(pf.all_changed_right_lines)
    code_ev = ing.head_contents[pf.display_path].splitlines()[ln - 1].strip()
    return pf.display_path, ln, code_ev


def test_repeat_isolation_ablation_latency_resume_and_deterministic_static(tmp_path: Path) -> None:
    ckpt_db = tmp_path / "eval_ckpt.db"
    real_static = run_experiment(
        dataset_dir=DATASET_DIR,
        checkpoint_db=ckpt_db,
        experiment_id="exp_static",
        mode=ExecutionMode.A_STATIC,
        split="dev",
        limit=1,
    )
    assert len(real_static) == 1
    cached_static = run_experiment(
        dataset_dir=DATASET_DIR,
        checkpoint_db=ckpt_db,
        experiment_id="exp_static",
        mode=ExecutionMode.A_STATIC,
        split="dev",
        limit=1,
    )
    assert cached_static == real_static

    target_file, target_ln, code_ev = _first_changed_target()
    fake = _CountingFakeProvider(target_file, target_ln, code_ev, review_latency_ms=1900)
    ablation_db = tmp_path / "ablation.db"

    from evaluation.runner import DeterministicStaticEngine

    class _AlternatingStatic(DeterministicStaticEngine):
        def __init__(self) -> None:
            super().__init__()
            self._inner = _UnsortedStubStaticEngine()

        def analyze(
            self,
            parsed_files: list[ParsedFileDiff],
            base_contents: dict[str, str],
            head_contents: dict[str, str],
        ) -> StaticToolOutput:
            out = self._inner.analyze(parsed_files, base_contents, head_contents)
            sorted_cands = sorted(
                out.candidates,
                key=lambda c: (
                    c.file_path,
                    c.start_line,
                    c.end_line,
                    c.source_type.value,
                    c.rule_code or "",
                    c.title,
                    c.raw_message,
                ),
            )
            return StaticToolOutput(candidates=sorted_cands, errors=out.errors)

    det_static = _AlternatingStatic()
    v1, nv1, up1 = run_zero_call_verify_ablation(
        dataset_dir=DATASET_DIR,
        checkpoint_db=ablation_db,
        experiment_id="exp_d_hybrid",
        mode=ExecutionMode.D_HYBRID,
        context_policy=ContextPolicy.DIFF_AST_INTENT,
        provider=fake,
        model_name="fake-model",
        split="dev",
        policy=ReviewPolicy(max_files_limit=20, max_diff_lines=1000, allow_external_llm=True),
        limit=1,
        repeat_idx=1,
        static_engine=det_static,
    )
    assert up1 == 0
    assert fake.calls == 2
    assert len(v1) == 1 and len(nv1) == 1
    assert nv1[0].repeat_idx == 1
    assert nv1[0].input_tokens == 120 and nv1[0].output_tokens == 40
    assert nv1[0].usage_source == UsageSource.ACTUAL
    assert nv1[0].latency_ms >= 1850.0

    v2, nv2, up2 = run_zero_call_verify_ablation(
        dataset_dir=DATASET_DIR,
        checkpoint_db=ablation_db,
        experiment_id="exp_d_hybrid",
        mode=ExecutionMode.D_HYBRID,
        context_policy=ContextPolicy.DIFF_AST_INTENT,
        provider=fake,
        model_name="fake-model",
        split="dev",
        policy=ReviewPolicy(max_files_limit=20, max_diff_lines=1000, allow_external_llm=True),
        limit=1,
        repeat_idx=2,
        static_engine=det_static,
    )
    assert up2 == 0
    assert fake.calls == 4
    assert v2[0].repeat_idx == 2 and nv2[0].repeat_idx == 2

    cache_r1 = CachingReplayProvider(ablation_db, inner=fake, read_only=False, repeat_idx=1)
    try:
        r_temp = cache_r1.generate_structured(
            "sys", "usr", LLMReviewOutput, "fake-model", temperature=0.5, max_output_tokens=2048
        )
        assert r_temp.call_status == CallStatus.SUCCESS
        assert cache_r1.upstream_calls == 1
    finally:
        cache_r1.close()

    retry_db = tmp_path / "retry.db"
    failing_fake = _CountingFakeProvider(target_file, target_ln, code_ev)
    failing_fake.fail_review = True
    failed_recs = run_experiment(
        dataset_dir=DATASET_DIR,
        checkpoint_db=retry_db,
        experiment_id="exp_retry",
        mode=ExecutionMode.B_LLM,
        provider=failing_fake,
        model_name="fake-model",
        split="dev",
        policy=ReviewPolicy(max_files_limit=20, max_diff_lines=1000, allow_external_llm=True),
        limit=1,
        max_retries=0,
    )
    assert failed_recs[0].run_status == RunStatus.FAILED and failing_fake.calls == 1

    keep_failed = run_experiment(
        dataset_dir=DATASET_DIR,
        checkpoint_db=retry_db,
        experiment_id="exp_retry",
        mode=ExecutionMode.B_LLM,
        provider=failing_fake,
        model_name="fake-model",
        split="dev",
        policy=ReviewPolicy(max_files_limit=20, max_diff_lines=1000, allow_external_llm=True),
        limit=1,
        max_retries=0,
        retry_failed=False,
    )
    assert keep_failed[0].run_status == RunStatus.FAILED and failing_fake.calls == 1

    failing_fake.fail_review = False
    recovered = run_experiment(
        dataset_dir=DATASET_DIR,
        checkpoint_db=retry_db,
        experiment_id="exp_retry",
        mode=ExecutionMode.B_LLM,
        provider=failing_fake,
        model_name="fake-model",
        split="dev",
        policy=ReviewPolicy(max_files_limit=20, max_diff_lines=1000, allow_external_llm=True),
        limit=1,
        max_retries=0,
        retry_failed=True,
    )
    assert recovered[0].run_status == RunStatus.COMPLETED and failing_fake.calls == 3

    ckpt = CheckpointStore(retry_db)
    try:
        row_cnt = ckpt.conn.execute("SELECT COUNT(*) AS n FROM eval_checkpoints").fetchone()
        assert row_cnt is not None and int(row_cnt["n"]) == 1
    finally:
        ckpt.close()

    partial_db = tmp_path / "partial_resume.db"
    partial_fake = _CountingFakeProvider(target_file, target_ln, code_ev)
    partial_fake.fail_review = True
    p_llm_err = run_experiment(
        dataset_dir=DATASET_DIR,
        checkpoint_db=partial_db,
        experiment_id="exp_partial",
        mode=ExecutionMode.D_HYBRID,
        provider=partial_fake,
        model_name="fake-model",
        split="dev",
        policy=ReviewPolicy(max_files_limit=20, max_diff_lines=1000, allow_external_llm=True),
        limit=1,
        max_retries=0,
        static_engine=det_static,
    )
    assert p_llm_err[0].run_status == RunStatus.PARTIAL and partial_fake.calls == 1
    partial_fake.fail_review = False
    p_llm_recovered = run_experiment(
        dataset_dir=DATASET_DIR,
        checkpoint_db=partial_db,
        experiment_id="exp_partial",
        mode=ExecutionMode.D_HYBRID,
        provider=partial_fake,
        model_name="fake-model",
        split="dev",
        policy=ReviewPolicy(max_files_limit=20, max_diff_lines=1000, allow_external_llm=True),
        limit=1,
        max_retries=0,
        retry_failed=True,
        static_engine=det_static,
    )
    assert p_llm_recovered[0].run_status == RunStatus.COMPLETED and partial_fake.calls == 3

    budget_db = tmp_path / "budget_partial.db"
    budget_fake = _CountingFakeProvider(target_file, target_ln, code_ev)
    p_budget = run_experiment(
        dataset_dir=DATASET_DIR,
        checkpoint_db=budget_db,
        experiment_id="exp_budget",
        mode=ExecutionMode.D_HYBRID,
        provider=budget_fake,
        model_name="fake-model",
        split="dev",
        policy=ReviewPolicy(
            max_files_limit=20, max_diff_lines=10, allow_external_llm=True, max_input_tokens=1
        ),
        limit=1,
        static_engine=det_static,
    )
    assert p_budget[0].run_status == RunStatus.PARTIAL and budget_fake.calls == 0
    p_budget_reused = run_experiment(
        dataset_dir=DATASET_DIR,
        checkpoint_db=budget_db,
        experiment_id="exp_budget",
        mode=ExecutionMode.D_HYBRID,
        provider=budget_fake,
        model_name="fake-model",
        split="dev",
        policy=ReviewPolicy(
            max_files_limit=20, max_diff_lines=10, allow_external_llm=True, max_input_tokens=1
        ),
        limit=1,
        retry_failed=True,
        retry_partial=False,
        static_engine=det_static,
    )
    assert p_budget_reused[0].run_status == RunStatus.PARTIAL and budget_fake.calls == 0
    p_budget_rerun = run_experiment(
        dataset_dir=DATASET_DIR,
        checkpoint_db=budget_db,
        experiment_id="exp_budget",
        mode=ExecutionMode.D_HYBRID,
        provider=budget_fake,
        model_name="fake-model",
        split="dev",
        policy=ReviewPolicy(max_files_limit=20, max_diff_lines=1000, allow_external_llm=True),
        limit=1,
        retry_partial=True,
        static_engine=det_static,
    )
    assert p_budget_rerun[0].run_status == RunStatus.COMPLETED and budget_fake.calls == 2


def test_report_bundle_na_and_validate_dataset_no_runtime_warning(tmp_path: Path) -> None:
    recs_a = [_rec("pos_only", gold=(_gold("g1", "a.py", 1, 1),), latency_ms=25.0)]
    recs_na = [_rec("neg_only", is_neg=True, latency_ms=10.0)]
    sum_a = evaluate_records(recs_a)
    sum_na = evaluate_records(recs_na)

    row_a = ExperimentComparisonRow(label="A | Static", summary=sum_a, f1_ci_low=0.0, f1_ci_high=0.2)
    row_na = ExperimentComparisonRow(label="NegOnly", summary=sum_na)
    boot = paired_cluster_bootstrap(recs_a, recs_a, n_resamples=40, seed=7)
    bundle = write_evaluation_bundle(
        output_dir=tmp_path / "bundle",
        rows=[row_a, row_na],
        comparisons=[("A | Static vs A | Static", boot, None)],
    )
    assert bundle["summary"].is_file()
    md_text = bundle["markdown"].read_text(encoding="utf-8")
    assert "End-to-End" in md_text and "Completed-Only" in md_text
    assert "A \\| Static" in md_text
    assert "N/A" in md_text
    assert bundle["ablation_chart"].read_bytes().startswith(b"\x89PNG\r\n\x1a\n")
    assert bundle["pareto_chart"].read_bytes().startswith(b"\x89PNG\r\n\x1a\n")

    proc = subprocess.run(
        [sys.executable, "-m", "evaluation.validate_dataset"],
        cwd=str(REPO_ROOT),
        capture_output=True,
        text=True,
    )
    assert proc.returncode == 0
    assert "RuntimeWarning" not in proc.stderr
    assert "ok=True total=120" in proc.stdout


def test_zero_call_verify_ablation_caches_schema_error_without_miss(tmp_path: Path) -> None:
    from evaluation.runner import run_zero_call_verify_ablation

    from code_review_llm.domain import CallStatus
    from code_review_llm.llm import ProviderResponse

    class _SchemaFailOnce:
        provider_name = "fake"

        def __init__(self) -> None:
            self.calls = 0

        def generate_structured(
            self,
            system_prompt: str,
            user_prompt: str,
            schema_cls,
            model_name: str,
            temperature: float = 0.1,
            max_output_tokens: int = 4096,
            timeout_seconds: int = 60,
        ) -> ProviderResponse:
            self.calls += 1
            return ProviderResponse(
                call_status=CallStatus.SCHEMA_ERROR,
                resolved_model_name=model_name,
                raw_text="",
                error_detail="Empty model completion content",
                retryable=False,
            )

    db_path = tmp_path / "ablation_err.db"
    prov = _SchemaFailOnce()
    with_v, no_v, up_calls = run_zero_call_verify_ablation(
        dataset_dir=DATASET_DIR,
        checkpoint_db=db_path,
        experiment_id="exp_schema_cache",
        mode=ExecutionMode.B_LLM,
        provider=prov,
        model_name="fake-model",
        split="dev",
        policy=ReviewPolicy(max_files_limit=20, max_diff_lines=1000, allow_external_llm=True),
        limit=1,
        max_retries=0,
    )
    assert len(with_v) == 1 and len(no_v) == 1
    assert up_calls == 0
    assert with_v[0].run_status == RunStatus.FAILED
    assert no_v[0].run_status == RunStatus.FAILED
    assert prov.calls == 1
