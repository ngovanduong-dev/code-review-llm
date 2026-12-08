from __future__ import annotations

import math
import random
from collections import defaultdict
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field

from code_review_llm.domain import Category, ReviewFinding, RunStatus, UsageSource
from evaluation.validate_dataset import GoldDefect

_TOLERANCE_LEVELS = (0, 2, 3, 5)


@dataclass(frozen=True)
class MetricTriple:
    tp: int
    fp: int
    fn: int
    precision: float | None
    recall: float | None
    f1: float | None

    @classmethod
    def from_counts(cls, tp: int, fp: int, fn: int) -> MetricTriple:
        precision = (tp / (tp + fp)) if (tp + fp) > 0 else None
        recall = (tp / (tp + fn)) if (tp + fn) > 0 else None
        if (tp + fp + fn) == 0 or (tp + fn) == 0:
            f1: float | None = None
        elif tp == 0:
            f1 = 0.0
        else:
            f1 = (2.0 * tp) / (2.0 * tp + fp + fn)
        return cls(tp=tp, fp=fp, fn=fn, precision=precision, recall=recall, f1=f1)


@dataclass(frozen=True)
class MacroMetrics:
    precision: float | None
    recall: float | None
    f1: float | None
    defined_precision_count: int
    defined_recall_count: int
    defined_f1_count: int


@dataclass(frozen=True)
class MatchedPair:
    pred_index: int
    gold_index: int
    line_distance: int


@dataclass(frozen=True)
class MatchOutcome:
    tp: int
    fp: int
    fn: int
    matched_pairs: tuple[MatchedPair, ...]
    unmatched_pred_indices: tuple[int, ...]
    unmatched_gold_indices: tuple[int, ...]


@dataclass(frozen=True)
class SampleEvalRecord:
    sample_id: str
    split: str
    origin: str
    diff_size_stratum: str
    is_negative: bool
    run_status: RunStatus
    is_full_coverage: bool
    latency_ms: float
    llm_calls: int
    input_tokens: int
    output_tokens: int
    usage_source: UsageSource
    predictions: tuple[ReviewFinding, ...]
    gold_defects: tuple[GoldDefect, ...]
    candidate_counts: dict[str, int] = field(default_factory=dict)
    cluster_id: str | None = None
    repeat_idx: int = 1


@dataclass(frozen=True)
class EvaluationView:
    name: str
    sample_count: int
    completed_samples: int
    partial_samples: int
    failed_samples: int
    positive_samples: int
    negative_samples: int
    valid_negative_samples: int
    failed_negative_samples: int
    micro: MetricTriple
    macro_category: MacroMetrics
    macro_sample: MacroMetrics
    per_category: dict[str, MetricTriple]
    far: float | None
    fp_per_pr: float | None
    neg_fp_per_pr: float | None
    by_stratum: dict[str, MetricTriple]
    by_origin: dict[str, MetricTriple]
    tolerance_curve: dict[int, MetricTriple]
    latency_p50_ms: float | None
    latency_p95_ms: float | None
    total_llm_calls: int
    mean_llm_calls: float | None
    tokens_by_usage_source: dict[str, dict[str, int]]
    status_counts: dict[str, int]
    full_coverage_rate: float | None
    candidate_funnel: dict[str, int]


@dataclass(frozen=True)
class EvaluationSummary:
    end_to_end: EvaluationView
    completed_only: EvaluationView


@dataclass(frozen=True)
class BootstrapCI:
    point_a: float | None
    point_b: float | None
    delta: float | None
    ci_a_low: float | None
    ci_a_high: float | None
    ci_b_low: float | None
    ci_b_high: float | None
    delta_ci_low: float | None
    delta_ci_high: float | None
    p_value: float | None
    valid_resamples: int


@dataclass(frozen=True)
class PairedBootstrapReport:
    n_clusters: int
    n_samples: int
    n_resamples: int
    micro_f1: BootstrapCI
    micro_precision: BootstrapCI
    micro_recall: BootstrapCI
    far: BootstrapCI


@dataclass(frozen=True)
class McNemarResult:
    n_total: int
    n00: int
    n01: int
    n10: int
    n11: int
    method: str
    chi2_stat: float | None
    p_value: float
    risk_difference: float
    odds_ratio: float | None


def _norm_path(path: str) -> str:
    cleaned = path.strip().replace("\\", "/")
    while cleaned.startswith("./"):
        cleaned = cleaned[2:]
    return cleaned.lstrip("/")


def _interval_distance(a_start: int, a_end: int, b_start: int, b_end: int) -> int:
    if a_end < b_start:
        return b_start - a_end
    if b_end < a_start:
        return a_start - b_end
    return 0


def hungarian_min_cost(cost_matrix: Sequence[Sequence[float]]) -> dict[int, int]:
    n_rows = len(cost_matrix)
    if n_rows == 0:
        return {}
    n_cols = len(cost_matrix[0])
    if any(len(row) != n_cols for row in cost_matrix):
        raise ValueError("cost_matrix must be rectangular")
    if n_cols == 0:
        return {}

    n = max(n_rows, n_cols)
    mat: list[list[float]] = []
    for r in range(n):
        if r < n_rows:
            row = [float(cost_matrix[r][c]) if c < n_cols else 0.0 for c in range(n)]
        else:
            row = [0.0] * n
        mat.append(row)

    u = [0.0] * (n + 1)
    v = [0.0] * (n + 1)
    p = [0] * (n + 1)
    way = [0] * (n + 1)
    inf = float("inf")

    for i in range(1, n + 1):
        p[0] = i
        j0 = 0
        minv = [inf] * (n + 1)
        used = [False] * (n + 1)
        while True:
            used[j0] = True
            i0 = p[j0]
            delta = inf
            j1 = 0
            row_i0 = mat[i0 - 1]
            for j in range(1, n + 1):
                if not used[j]:
                    cur = row_i0[j - 1] - u[i0] - v[j]
                    if cur < minv[j]:
                        minv[j] = cur
                        way[j] = j0
                    if minv[j] < delta:
                        delta = minv[j]
                        j1 = j
            for j in range(n + 1):
                if used[j]:
                    u[p[j]] += delta
                    v[j] -= delta
                else:
                    minv[j] -= delta
            j0 = j1
            if p[j0] == 0:
                break
        while True:
            j1 = way[j0]
            p[j0] = p[j1]
            j0 = j1
            if j0 == 0:
                break

    assignment: dict[int, int] = {}
    for j in range(1, n + 1):
        r = p[j] - 1
        c = j - 1
        if 0 <= r < n_rows and 0 <= c < n_cols:
            assignment[r] = c
    return assignment


def match_predictions_to_gold(
    predictions: Sequence[ReviewFinding],
    gold_defects: Sequence[GoldDefect],
    line_tolerance: int = 3,
    require_category: bool = True,
) -> MatchOutcome:
    n_pred = len(predictions)
    n_gold = len(gold_defects)
    if n_pred == 0 or n_gold == 0:
        return MatchOutcome(
            tp=0,
            fp=n_pred,
            fn=n_gold,
            matched_pairs=(),
            unmatched_pred_indices=tuple(range(n_pred)),
            unmatched_gold_indices=tuple(range(n_gold)),
        )

    tol = max(0, line_tolerance)
    eligible: list[list[bool]] = [[False] * n_gold for _ in range(n_pred)]
    distances: list[list[int]] = [[0] * n_gold for _ in range(n_pred)]
    cost_matrix: list[list[float]] = [[0.0] * n_gold for _ in range(n_pred)]

    for i, pred in enumerate(predictions):
        p_path = _norm_path(pred.file_path)
        p_mid = (pred.start_line + pred.end_line) / 2.0
        for j, gold in enumerate(gold_defects):
            if p_path != _norm_path(gold.file_path):
                continue
            if pred.diff_side != gold.diff_side:
                continue
            if require_category and pred.category != gold.category:
                continue
            dist = _interval_distance(pred.start_line, pred.end_line, gold.start_line, gold.end_line)
            if dist > tol:
                continue
            eligible[i][j] = True
            distances[i][j] = dist
            eff_dist = min(dist, 1000)
            g_mid = (gold.start_line + gold.end_line) / 2.0
            cat_pen = 50.0 if pred.category != gold.category else 0.0
            cost_matrix[i][j] = (
                -1_000_000.0 + 100.0 * eff_dist + cat_pen + 0.01 * min(abs(p_mid - g_mid), 1000.0)
            )

    raw_assign = hungarian_min_cost(cost_matrix)
    matched: list[MatchedPair] = []
    matched_p: set[int] = set()
    matched_g: set[int] = set()

    for i in sorted(raw_assign):
        j = raw_assign[i]
        if eligible[i][j] and cost_matrix[i][j] < 0.0:
            matched.append(MatchedPair(pred_index=i, gold_index=j, line_distance=distances[i][j]))
            matched_p.add(i)
            matched_g.add(j)

    unmatched_p = tuple(i for i in range(n_pred) if i not in matched_p)
    unmatched_g = tuple(j for j in range(n_gold) if j not in matched_g)
    return MatchOutcome(
        tp=len(matched),
        fp=len(unmatched_p),
        fn=len(unmatched_g),
        matched_pairs=tuple(matched),
        unmatched_pred_indices=unmatched_p,
        unmatched_gold_indices=unmatched_g,
    )


def _percentile(sorted_vals: Sequence[float], pct: float) -> float | None:
    if not sorted_vals:
        return None
    if len(sorted_vals) == 1:
        return float(sorted_vals[0])
    idx = (pct / 100.0) * (len(sorted_vals) - 1)
    lo = math.floor(idx)
    hi = math.ceil(idx)
    if lo == hi:
        return float(sorted_vals[lo])
    return float(sorted_vals[lo] + (sorted_vals[hi] - sorted_vals[lo]) * (idx - lo))


def _mean_defined(values: Sequence[float | None]) -> tuple[float | None, int]:
    defined = [v for v in values if v is not None]
    if not defined:
        return None, 0
    return sum(defined) / len(defined), len(defined)


def _evaluate_view(
    records: Sequence[SampleEvalRecord],
    name: str,
    include_failed: bool,
    line_tolerance: int,
    require_category: bool,
    compute_curves: bool = True,
) -> EvaluationView:
    active = list(records) if include_failed else [r for r in records if r.run_status == RunStatus.COMPLETED]

    total_tp = 0
    total_fp = 0
    total_fn = 0
    cat_counts: dict[str, list[int]] = {c.value: [0, 0, 0] for c in Category}
    sample_triples: list[MetricTriple] = []

    stratum_counts: dict[str, list[int]] = defaultdict(lambda: [0, 0, 0])
    origin_counts: dict[str, list[int]] = defaultdict(lambda: [0, 0, 0])

    pos_samples = 0
    neg_samples = 0
    valid_neg_samples = 0
    failed_neg_samples = 0
    non_failed_samples = 0
    neg_with_fp = 0
    neg_fp_total = 0

    latencies: list[float] = []
    total_calls = 0
    full_cov_count = 0
    status_counts = {s.value: 0 for s in RunStatus}
    tokens_by_src: dict[str, dict[str, int]] = {
        u.value: {"samples": 0, "input_tokens": 0, "output_tokens": 0} for u in UsageSource
    }
    funnel_sums: dict[str, int] = defaultdict(int)

    tol_levels = _TOLERANCE_LEVELS if compute_curves else ()
    tol_counts: dict[int, list[int]] = {t: [0, 0, 0] for t in tol_levels}

    for rec in active:
        status_counts[rec.run_status.value] = status_counts.get(rec.run_status.value, 0) + 1
        if rec.is_full_coverage:
            full_cov_count += 1
        latencies.append(float(rec.latency_ms))
        total_calls += rec.llm_calls
        u_bucket = tokens_by_src[rec.usage_source.value]
        u_bucket["samples"] += 1
        u_bucket["input_tokens"] += rec.input_tokens
        u_bucket["output_tokens"] += rec.output_tokens

        for fk, fv in rec.candidate_counts.items():
            funnel_sums[fk] += int(fv)

        is_failed = rec.run_status == RunStatus.FAILED
        if not is_failed:
            non_failed_samples += 1

        eff_preds: Sequence[ReviewFinding] = () if is_failed else rec.predictions
        outcome = match_predictions_to_gold(
            eff_preds,
            rec.gold_defects,
            line_tolerance=line_tolerance,
            require_category=require_category,
        )

        total_tp += outcome.tp
        total_fp += outcome.fp
        total_fn += outcome.fn
        sample_triples.append(MetricTriple.from_counts(outcome.tp, outcome.fp, outcome.fn))

        st_bucket = stratum_counts[rec.diff_size_stratum]
        st_bucket[0] += outcome.tp
        st_bucket[1] += outcome.fp
        st_bucket[2] += outcome.fn

        or_bucket = origin_counts[rec.origin]
        or_bucket[0] += outcome.tp
        or_bucket[1] += outcome.fp
        or_bucket[2] += outcome.fn

        for mp in outcome.matched_pairs:
            g_cat = rec.gold_defects[mp.gold_index].category.value
            cat_counts[g_cat][0] += 1
        for pi in outcome.unmatched_pred_indices:
            p_cat = eff_preds[pi].category.value
            cat_counts[p_cat][1] += 1
        for gi in outcome.unmatched_gold_indices:
            g_cat = rec.gold_defects[gi].category.value
            cat_counts[g_cat][2] += 1

        if rec.is_negative:
            neg_samples += 1
            if is_failed:
                failed_neg_samples += 1
            else:
                valid_neg_samples += 1
                neg_fp_total += outcome.fp
                if outcome.fp >= 1:
                    neg_with_fp += 1
        else:
            pos_samples += 1

        for t_lvl in tol_levels:
            t_out = match_predictions_to_gold(
                eff_preds,
                rec.gold_defects,
                line_tolerance=t_lvl,
                require_category=require_category,
            )
            tol_counts[t_lvl][0] += t_out.tp
            tol_counts[t_lvl][1] += t_out.fp
            tol_counts[t_lvl][2] += t_out.fn

    micro = MetricTriple.from_counts(total_tp, total_fp, total_fn)
    per_cat = {cat: MetricTriple.from_counts(c[0], c[1], c[2]) for cat, c in cat_counts.items()}

    cat_p, cat_p_n = _mean_defined([m.precision for m in per_cat.values()])
    cat_r, cat_r_n = _mean_defined([m.recall for m in per_cat.values()])
    cat_f1, cat_f1_n = _mean_defined([m.f1 for m in per_cat.values()])
    macro_category = MacroMetrics(
        precision=cat_p,
        recall=cat_r,
        f1=cat_f1,
        defined_precision_count=cat_p_n,
        defined_recall_count=cat_r_n,
        defined_f1_count=cat_f1_n,
    )

    samp_p, samp_p_n = _mean_defined([m.precision for m in sample_triples])
    samp_r, samp_r_n = _mean_defined([m.recall for m in sample_triples])
    samp_f1, samp_f1_n = _mean_defined([m.f1 for m in sample_triples])
    macro_sample = MacroMetrics(
        precision=samp_p,
        recall=samp_r,
        f1=samp_f1,
        defined_precision_count=samp_p_n,
        defined_recall_count=samp_r_n,
        defined_f1_count=samp_f1_n,
    )

    far = (neg_with_fp / valid_neg_samples) if valid_neg_samples > 0 else None
    fp_per_pr = (total_fp / non_failed_samples) if non_failed_samples > 0 else None
    neg_fp_per_pr = (neg_fp_total / valid_neg_samples) if valid_neg_samples > 0 else None

    lat_sorted = sorted(latencies)
    return EvaluationView(
        name=name,
        sample_count=len(active),
        completed_samples=status_counts.get(RunStatus.COMPLETED.value, 0),
        partial_samples=status_counts.get(RunStatus.PARTIAL.value, 0),
        failed_samples=status_counts.get(RunStatus.FAILED.value, 0),
        positive_samples=pos_samples,
        negative_samples=neg_samples,
        valid_negative_samples=valid_neg_samples,
        failed_negative_samples=failed_neg_samples,
        micro=micro,
        macro_category=macro_category,
        macro_sample=macro_sample,
        per_category=per_cat,
        far=far,
        fp_per_pr=fp_per_pr,
        neg_fp_per_pr=neg_fp_per_pr,
        by_stratum={k: MetricTriple.from_counts(v[0], v[1], v[2]) for k, v in sorted(stratum_counts.items())},
        by_origin={k: MetricTriple.from_counts(v[0], v[1], v[2]) for k, v in sorted(origin_counts.items())},
        tolerance_curve={
            t: MetricTriple.from_counts(v[0], v[1], v[2]) for t, v in sorted(tol_counts.items())
        },
        latency_p50_ms=_percentile(lat_sorted, 50.0),
        latency_p95_ms=_percentile(lat_sorted, 95.0),
        total_llm_calls=total_calls,
        mean_llm_calls=(total_calls / len(active)) if active else None,
        tokens_by_usage_source=tokens_by_src,
        status_counts=status_counts,
        full_coverage_rate=(full_cov_count / len(active)) if active else None,
        candidate_funnel=dict(sorted(funnel_sums.items())),
    )


def evaluate_records(
    records: Sequence[SampleEvalRecord],
    line_tolerance: int = 3,
    require_category: bool = True,
) -> EvaluationSummary:
    e2e = _evaluate_view(
        records,
        name="end_to_end",
        include_failed=True,
        line_tolerance=line_tolerance,
        require_category=require_category,
        compute_curves=True,
    )
    comp = _evaluate_view(
        records,
        name="completed_only",
        include_failed=False,
        line_tolerance=line_tolerance,
        require_category=require_category,
        compute_curves=True,
    )
    return EvaluationSummary(end_to_end=e2e, completed_only=comp)


def _index_paired_records(
    records_a: Sequence[SampleEvalRecord],
    records_b: Sequence[SampleEvalRecord],
) -> tuple[dict[tuple[str, int], SampleEvalRecord], dict[tuple[str, int], SampleEvalRecord]]:
    map_a: dict[tuple[str, int], SampleEvalRecord] = {}
    for rec in records_a:
        key = (rec.sample_id, rec.repeat_idx)
        if key in map_a:
            raise ValueError(f"Duplicate (sample_id, repeat_idx) in records_a: {key}")
        map_a[key] = rec

    map_b: dict[tuple[str, int], SampleEvalRecord] = {}
    for rec in records_b:
        key = (rec.sample_id, rec.repeat_idx)
        if key in map_b:
            raise ValueError(f"Duplicate (sample_id, repeat_idx) in records_b: {key}")
        map_b[key] = rec

    if set(map_a.keys()) != set(map_b.keys()):
        raise ValueError("Paired statistical tests require identical (sample_id, repeat_idx) sets")
    if not map_a:
        raise ValueError("Cannot run statistical test on empty record lists")
    return map_a, map_b


def _summarize_bootstrap_metric(
    point_a: float | None,
    point_b: float | None,
    vals_a: Sequence[float | None],
    vals_b: Sequence[float | None],
) -> BootstrapCI:
    clean_a = sorted(v for v in vals_a if v is not None)
    clean_b = sorted(v for v in vals_b if v is not None)
    deltas = sorted(
        (vb - va) for va, vb in zip(vals_a, vals_b, strict=True) if va is not None and vb is not None
    )

    delta_pt = (point_b - point_a) if (point_a is not None and point_b is not None) else None
    p_val: float | None = None
    if deltas and delta_pt is not None:
        if delta_pt == 0.0 and all(d == 0.0 for d in deltas):
            p_val = 1.0
        else:
            count_le = sum(1 for d in deltas if d <= 0.0)
            count_ge = sum(1 for d in deltas if d >= 0.0)
            p_val = min(1.0, 2.0 * (min(count_le, count_ge) + 1) / (len(deltas) + 1))

    return BootstrapCI(
        point_a=point_a,
        point_b=point_b,
        delta=delta_pt,
        ci_a_low=_percentile(clean_a, 2.5),
        ci_a_high=_percentile(clean_a, 97.5),
        ci_b_low=_percentile(clean_b, 2.5),
        ci_b_high=_percentile(clean_b, 97.5),
        delta_ci_low=_percentile(deltas, 2.5),
        delta_ci_high=_percentile(deltas, 97.5),
        p_value=p_val,
        valid_resamples=len(deltas),
    )


def paired_cluster_bootstrap(
    records_a: Sequence[SampleEvalRecord],
    records_b: Sequence[SampleEvalRecord],
    n_resamples: int = 2000,
    seed: int = 42,
    line_tolerance: int = 3,
    require_category: bool = True,
    cluster_key_fn: Callable[[SampleEvalRecord], str] | None = None,
) -> PairedBootstrapReport:
    if n_resamples < 1:
        raise ValueError("n_resamples must be >= 1")
    map_a, map_b = _index_paired_records(records_a, records_b)

    ordered_keys = sorted(map_a.keys())
    clusters_dict: dict[str, list[tuple[str, int]]] = defaultdict(list)
    for key in ordered_keys:
        rec_a = map_a[key]
        cid = cluster_key_fn(rec_a) if cluster_key_fn is not None else (rec_a.cluster_id or rec_a.sample_id)
        clusters_dict[cid].append(key)

    cluster_lists = [clusters_dict[k] for k in sorted(clusters_dict.keys())]
    n_clusters = len(cluster_lists)

    aligned_a = [map_a[k] for k in ordered_keys]
    aligned_b = [map_b[k] for k in ordered_keys]
    point_view_a = _evaluate_view(
        aligned_a, "end_to_end", True, line_tolerance, require_category, compute_curves=False
    )
    point_view_b = _evaluate_view(
        aligned_b, "end_to_end", True, line_tolerance, require_category, compute_curves=False
    )

    f1_a_list: list[float | None] = []
    f1_b_list: list[float | None] = []
    p_a_list: list[float | None] = []
    p_b_list: list[float | None] = []
    r_a_list: list[float | None] = []
    r_b_list: list[float | None] = []
    far_a_list: list[float | None] = []
    far_b_list: list[float | None] = []

    rng = random.Random(seed)
    for _ in range(n_resamples):
        drawn_indices = [rng.randrange(n_clusters) for _ in range(n_clusters)]
        boot_a: list[SampleEvalRecord] = []
        boot_b: list[SampleEvalRecord] = []
        for c_idx in drawn_indices:
            for key in cluster_lists[c_idx]:
                boot_a.append(map_a[key])
                boot_b.append(map_b[key])
        va = _evaluate_view(
            boot_a, "end_to_end", True, line_tolerance, require_category, compute_curves=False
        )
        vb = _evaluate_view(
            boot_b, "end_to_end", True, line_tolerance, require_category, compute_curves=False
        )
        f1_a_list.append(va.micro.f1)
        f1_b_list.append(vb.micro.f1)
        p_a_list.append(va.micro.precision)
        p_b_list.append(vb.micro.precision)
        r_a_list.append(va.micro.recall)
        r_b_list.append(vb.micro.recall)
        far_a_list.append(va.far)
        far_b_list.append(vb.far)

    return PairedBootstrapReport(
        n_clusters=n_clusters,
        n_samples=len(ordered_keys),
        n_resamples=n_resamples,
        micro_f1=_summarize_bootstrap_metric(
            point_view_a.micro.f1, point_view_b.micro.f1, f1_a_list, f1_b_list
        ),
        micro_precision=_summarize_bootstrap_metric(
            point_view_a.micro.precision, point_view_b.micro.precision, p_a_list, p_b_list
        ),
        micro_recall=_summarize_bootstrap_metric(
            point_view_a.micro.recall, point_view_b.micro.recall, r_a_list, r_b_list
        ),
        far=_summarize_bootstrap_metric(point_view_a.far, point_view_b.far, far_a_list, far_b_list),
    )


def _sample_success(
    rec: SampleEvalRecord,
    line_tolerance: int,
    require_category: bool,
) -> bool:
    if rec.run_status == RunStatus.FAILED:
        return False
    out = match_predictions_to_gold(
        rec.predictions,
        rec.gold_defects,
        line_tolerance=line_tolerance,
        require_category=require_category,
    )
    if rec.is_negative:
        return out.fp == 0
    return out.fn == 0 and out.fp == 0


def build_sample_mcnemar_outcomes(
    records_a: Sequence[SampleEvalRecord],
    records_b: Sequence[SampleEvalRecord],
    line_tolerance: int = 3,
    require_category: bool = True,
) -> tuple[list[bool], list[bool]]:
    map_a, map_b = _index_paired_records(records_a, records_b)
    ordered_keys = sorted(map_a.keys())
    outcomes_a = [_sample_success(map_a[k], line_tolerance, require_category) for k in ordered_keys]
    outcomes_b = [_sample_success(map_b[k], line_tolerance, require_category) for k in ordered_keys]
    return outcomes_a, outcomes_b


def mcnemar_test(outcomes_a: Sequence[bool], outcomes_b: Sequence[bool]) -> McNemarResult:
    if len(outcomes_a) != len(outcomes_b):
        raise ValueError("Outcome sequences must have equal length")
    n = len(outcomes_a)
    if n == 0:
        raise ValueError("Outcome sequences cannot be empty")

    n00 = n01 = n10 = n11 = 0
    for a, b in zip(outcomes_a, outcomes_b, strict=True):
        if a and b:
            n11 += 1
        elif not a and b:
            n01 += 1
        elif a and not b:
            n10 += 1
        else:
            n00 += 1

    k = n01 + n10
    chi2_stat: float | None = None
    if k == 0:
        method = "exact_binomial"
        p_val = 1.0
    elif k <= 25:
        method = "exact_binomial"
        m = min(n01, n10)
        tail = math.ldexp(sum(math.comb(k, i) for i in range(m + 1)), -k)
        p_val = min(1.0, 2.0 * tail)
    else:
        method = "chi2_continuity_corrected"
        diff = abs(n01 - n10)
        chi2_stat = ((diff - 1.0) ** 2) / k if diff > 1 else 0.0
        p_val = math.erfc(math.sqrt(chi2_stat / 2.0))

    risk_diff = (n01 - n10) / n
    odds_ratio = (n01 / n10) if n10 > 0 else None
    return McNemarResult(
        n_total=n,
        n00=n00,
        n01=n01,
        n10=n10,
        n11=n11,
        method=method,
        chi2_stat=chi2_stat,
        p_value=p_val,
        risk_difference=risk_diff,
        odds_ratio=odds_ratio,
    )
