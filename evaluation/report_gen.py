from __future__ import annotations

import json
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any

import matplotlib

matplotlib.use("Agg")
import matplotlib.pyplot as plt

from code_review_llm.domain import UsageSource
from evaluation.metrics import EvaluationSummary, McNemarResult, PairedBootstrapReport


@dataclass(frozen=True)
class ExperimentComparisonRow:
    label: str
    summary: EvaluationSummary
    f1_ci_low: float | None = None
    f1_ci_high: float | None = None


@dataclass(frozen=True)
class ParetoPoint:
    label: str
    cost_x: float
    f1_y: float
    f1_ci_low: float | None = None
    f1_ci_high: float | None = None


def _fmt_metric(val: float | None, digits: int = 3) -> str:
    if val is None:
        return "N/A"
    return f"{val:.{digits}f}"


def _esc_md(text: str) -> str:
    return text.replace("|", "\\|").replace("\r", " ").replace("\n", " ")


def render_evaluation_markdown(
    rows: list[ExperimentComparisonRow],
    comparisons: list[tuple[str, PairedBootstrapReport, McNemarResult | None]] | None = None,
) -> str:
    lines: list[str] = [
        "# Evaluation Summary",
        "",
        "## End-to-End vs Completed-Only Metrics",
        "",
        (
            "| Experiment | View | Samples | OK/Part/Fail | P | R | F1 | "
            "Macro-Cat F1 | FAR | FP/PR | Actual Tok (In/Out) | p95 ms |"
        ),
        "| --- | --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |",
    ]
    for row in rows:
        lbl = _esc_md(row.label)
        for view_name, view in (
            ("End-to-End", row.summary.end_to_end),
            ("Completed-Only", row.summary.completed_only),
        ):
            status_summary = f"{view.completed_samples}/{view.partial_samples}/{view.failed_samples}"
            actual_bucket = view.tokens_by_usage_source.get(
                UsageSource.ACTUAL.value,
                {"input_tokens": 0, "output_tokens": 0},
            )
            tok_summary = f"{actual_bucket['input_tokens']}/{actual_bucket['output_tokens']}"
            lines.append(
                f"| {lbl} | {view_name} | {view.sample_count} | {status_summary} | "
                f"{_fmt_metric(view.micro.precision)} | {_fmt_metric(view.micro.recall)} | "
                f"{_fmt_metric(view.micro.f1)} | {_fmt_metric(view.macro_category.f1)} | "
                f"{_fmt_metric(view.far)} | {_fmt_metric(view.fp_per_pr)} | "
                f"{tok_summary} | {_fmt_metric(view.latency_p95_ms, 1)} |"
            )

    if rows:
        lines.extend(["", "## Diff-Size Strata (End-to-End Micro F1)", ""])
        lines.append("| Experiment | SMALL | MEDIUM | LARGE |")
        lines.append("| --- | ---: | ---: | ---: |")
        for row in rows:
            strata = row.summary.end_to_end.by_stratum
            s_f1 = _fmt_metric(strata["SMALL"].f1) if "SMALL" in strata else "N/A"
            m_f1 = _fmt_metric(strata["MEDIUM"].f1) if "MEDIUM" in strata else "N/A"
            l_f1 = _fmt_metric(strata["LARGE"].f1) if "LARGE" in strata else "N/A"
            lines.append(f"| {_esc_md(row.label)} | {s_f1} | {m_f1} | {l_f1} |")

        lines.extend(["", "## Localization Tolerance Curve (End-to-End Micro F1)", ""])
        lines.append("| Experiment | tol=0 | tol=2 | tol=3 | tol=5 |")
        lines.append("| --- | ---: | ---: | ---: | ---: |")
        for row in rows:
            tc = row.summary.end_to_end.tolerance_curve
            vals = [_fmt_metric(tc[t].f1) if t in tc else "N/A" for t in (0, 2, 3, 5)]
            lines.append(f"| {_esc_md(row.label)} | {' | '.join(vals)} |")

    if comparisons:
        lines.extend(["", "## Paired Statistical Tests (PR-Clustered Bootstrap 95% CI & McNemar)", ""])
        lines.append(
            "| Comparison | Delta F1 | Delta F1 95% CI | Bootstrap p | McNemar p | Risk Diff | Odds Ratio |"
        )
        lines.append("| --- | ---: | --- | ---: | ---: | ---: | ---: |")
        for title, boot, mcn in comparisons:
            f1_ci = boot.micro_f1
            ci_str = (
                f"[{_fmt_metric(f1_ci.delta_ci_low)}, {_fmt_metric(f1_ci.delta_ci_high)}]"
                if f1_ci.delta_ci_low is not None and f1_ci.delta_ci_high is not None
                else "N/A"
            )
            m_p = _fmt_metric(mcn.p_value, 4) if mcn else "N/A"
            m_rd = _fmt_metric(mcn.risk_difference, 3) if mcn else "N/A"
            m_or = _fmt_metric(mcn.odds_ratio, 3) if mcn else "N/A"
            lines.append(
                f"| {_esc_md(title)} | {_fmt_metric(f1_ci.delta)} | {ci_str} | "
                f"{_fmt_metric(f1_ci.p_value, 4)} | {m_p} | {m_rd} | {m_or} |"
            )

    return "\n".join(lines) + "\n"


def generate_ablation_chart(
    rows: list[ExperimentComparisonRow],
    output_path: Path,
    title: str = "Ablation: End-to-End Micro F1 vs False Alarm Rate",
    dpi: int = 300,
) -> Path:
    output_path.parent.mkdir(parents=True, exist_ok=True)
    fig, ax = plt.subplots(figsize=(9.5, 5.2), dpi=dpi)
    try:
        if rows:
            labels = [r.label for r in rows]
            f1_raw = [r.summary.end_to_end.micro.f1 for r in rows]
            far_raw = [r.summary.end_to_end.far for r in rows]
            f1_vals = [v if v is not None else 0.0 for v in f1_raw]
            far_vals = [v if v is not None else 0.0 for v in far_raw]

            err_low = [
                max(0.0, (f1_val - r.f1_ci_low)) if (f1_val is not None and r.f1_ci_low is not None) else 0.0
                for r, f1_val in zip(rows, f1_raw, strict=True)
            ]
            err_high = [
                max(0.0, (r.f1_ci_high - f1_val))
                if (f1_val is not None and r.f1_ci_high is not None)
                else 0.0
                for r, f1_val in zip(rows, f1_raw, strict=True)
            ]
            has_ci = any(
                f1_val is not None and r.f1_ci_low is not None and r.f1_ci_high is not None
                for r, f1_val in zip(rows, f1_raw, strict=True)
            )

            x = list(range(len(labels)))
            width = 0.36
            f1_label = "Micro F1 (E2E, 95% CI)" if has_ci else "Micro F1 (E2E)"
            bars_f1 = ax.bar(
                [i - width / 2 for i in x],
                f1_vals,
                width=width,
                label=f1_label,
                color="#1e3a8a",
                yerr=[err_low, err_high] if has_ci else None,
                capsize=4 if has_ci else 0,
            )
            bars_far = ax.bar(
                [i + width / 2 for i in x],
                far_vals,
                width=width,
                label="FAR (Valid Negative Samples)",
                color="#b45309",
            )
            for idx, (rect, raw_val) in enumerate(zip(bars_f1, f1_raw, strict=True)):
                y_pos = rect.get_height() + (err_high[idx] if has_ci else 0.0) + 0.02
                txt = "N/A" if raw_val is None else f"{raw_val:.2f}"
                ax.text(
                    rect.get_x() + rect.get_width() / 2.0, y_pos, txt, ha="center", va="bottom", fontsize=7.5
                )
            for rect, raw_val in zip(bars_far, far_raw, strict=True):
                y_pos = rect.get_height() + 0.02
                txt = "N/A" if raw_val is None else f"{raw_val:.2f}"
                ax.text(
                    rect.get_x() + rect.get_width() / 2.0, y_pos, txt, ha="center", va="bottom", fontsize=7.5
                )

            ax.set_xticks(x)
            ax.set_xticklabels(labels, rotation=15, ha="right")
            ax.legend(frameon=False, loc="upper right")
        else:
            ax.text(
                0.5, 0.5, "No evaluation records available", ha="center", va="center", transform=ax.transAxes
            )

        ax.set_xlabel("Experiment Configuration")
        ax.set_ylabel("Score / Rate (0-1)")
        ax.set_ylim(0.0, 1.18)
        ax.set_title(title)
        ax.grid(axis="y", linestyle="--", alpha=0.35)
        fig.tight_layout()
        fig.savefig(output_path, dpi=dpi)
    finally:
        plt.close(fig)
    return output_path


def generate_pareto_chart(
    points: list[ParetoPoint],
    output_path: Path,
    x_label: str = "Latency p95 (ms)",
    title: str = "Cost-Quality Pareto Frontier",
    dpi: int = 300,
    label_offsets: dict[str, tuple[int, int]] | None = None,
) -> Path:
    output_path.parent.mkdir(parents=True, exist_ok=True)
    fig, ax = plt.subplots(figsize=(9.0, 5.4), dpi=dpi)
    try:
        if points:
            xs = [p.cost_x for p in points]
            ys = [p.f1_y for p in points]
            ax.scatter(xs, ys, color="#1e3a8a", s=65, zorder=3, label="Configurations")

            ci_points = [p for p in points if p.f1_ci_low is not None and p.f1_ci_high is not None]
            if ci_points:
                ci_x = [p.cost_x for p in ci_points]
                ci_y = [p.f1_y for p in ci_points]
                ci_low = [
                    max(0.0, p.f1_y - (p.f1_ci_low if p.f1_ci_low is not None else p.f1_y)) for p in ci_points
                ]
                ci_high = [
                    max(0.0, (p.f1_ci_high if p.f1_ci_high is not None else p.f1_y) - p.f1_y)
                    for p in ci_points
                ]
                ax.errorbar(
                    ci_x,
                    ci_y,
                    yerr=[ci_low, ci_high],
                    fmt="none",
                    ecolor="#64748b",
                    elinewidth=1.2,
                    capsize=3,
                    zorder=2,
                    label="95% CI",
                )

            offsets = ((7, 6), (7, -11), (-8, 8), (-8, -12))
            for idx, p in enumerate(points):
                ox, oy = (
                    label_offsets[p.label]
                    if (label_offsets is not None and p.label in label_offsets)
                    else offsets[idx % len(offsets)]
                )
                ha = "left" if ox >= 0 else "right"
                ax.annotate(
                    p.label,
                    (p.cost_x, p.f1_y),
                    xytext=(ox, oy),
                    textcoords="offset points",
                    ha=ha,
                    fontsize=8,
                    bbox={
                        "boxstyle": "round,pad=0.15",
                        "facecolor": "white",
                        "edgecolor": "none",
                        "alpha": 0.85,
                    },
                )

            frontier: list[ParetoPoint] = []
            best_y = -1.0
            for p in sorted(points, key=lambda pt: (pt.cost_x, -pt.f1_y)):
                if p.f1_y > best_y:
                    frontier.append(p)
                    best_y = p.f1_y
            if len(frontier) >= 2:
                ax.plot(
                    [p.cost_x for p in frontier],
                    [p.f1_y for p in frontier],
                    color="#166534",
                    linestyle="--",
                    linewidth=1.5,
                    label="Pareto frontier",
                )
            max_x = max(xs)
            if max_x >= 0.0:
                ax.set_xlim(-max(1.0, max_x * 0.04), max(1.0, max_x * 1.25))
            ax.legend(frameon=False, loc="lower right")
        else:
            ax.text(
                0.5, 0.5, "No valid configurations to plot", ha="center", va="center", transform=ax.transAxes
            )

        ax.set_xlabel(x_label)
        ax.set_ylabel("End-to-End Micro F1 (0-1)")
        ax.set_ylim(0.0, 1.12)
        ax.set_title(title)
        ax.grid(True, linestyle="--", alpha=0.35)
        fig.tight_layout()
        fig.savefig(output_path, dpi=dpi)
    finally:
        plt.close(fig)
    return output_path


def write_evaluation_bundle(
    output_dir: Path,
    rows: list[ExperimentComparisonRow],
    comparisons: list[tuple[str, PairedBootstrapReport, McNemarResult | None]] | None = None,
) -> dict[str, Path]:
    output_dir.mkdir(parents=True, exist_ok=True)
    summary_payload: dict[str, Any] = {
        "experiments": [
            {
                "label": r.label,
                "f1_ci_low": r.f1_ci_low,
                "f1_ci_high": r.f1_ci_high,
                "summary": asdict(r.summary),
            }
            for r in rows
        ],
        "comparisons": [
            {
                "title": title,
                "bootstrap": asdict(boot),
                "mcnemar": asdict(mcn) if mcn else None,
            }
            for title, boot, mcn in (comparisons or [])
        ],
    }
    summary_path = output_dir / "summary.json"
    summary_path.write_text(json.dumps(summary_payload, indent=2), encoding="utf-8")

    md_path = output_dir / "report.md"
    md_path.write_text(render_evaluation_markdown(rows, comparisons=comparisons), encoding="utf-8")

    ablation_path = generate_ablation_chart(rows, output_dir / "ablation.png")
    pareto_pts = [
        ParetoPoint(
            label=r.label,
            cost_x=r.summary.end_to_end.latency_p95_ms or 0.0,
            f1_y=r.summary.end_to_end.micro.f1 if r.summary.end_to_end.micro.f1 is not None else 0.0,
            f1_ci_low=r.f1_ci_low,
            f1_ci_high=r.f1_ci_high,
        )
        for r in rows
    ]
    pareto_path = generate_pareto_chart(pareto_pts, output_dir / "pareto.png")
    return {
        "summary": summary_path,
        "markdown": md_path,
        "ablation_chart": ablation_path,
        "pareto_chart": pareto_path,
    }
