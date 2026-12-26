from __future__ import annotations

import argparse
import json
import math
import statistics
import tempfile
import time
from datetime import UTC, datetime
from pathlib import Path

from fastapi.testclient import TestClient

from code_review_llm.db import ReviewStore, init_schema, open_connection
from code_review_llm.domain import (
    AssessmentStatus,
    Category,
    ChangedFile,
    ChangeType,
    CodeSnapshot,
    ContextPolicy,
    DiffHunk,
    DiffSide,
    EvidenceStatus,
    ExecutionMode,
    FindingKind,
    InputSource,
    QualityAssessment,
    ReviewFinding,
    ReviewReport,
    ReviewRequest,
    RunStatus,
    Severity,
    SourceType,
)
from code_review_llm.web import create_app


def _percentile(sorted_vals: list[float], pct: float) -> float:
    if not sorted_vals:
        return 0.0
    k = (len(sorted_vals) - 1) * (pct / 100.0)
    f = math.floor(k)
    c = math.ceil(k)
    if f == c:
        return sorted_vals[int(k)]
    return sorted_vals[f] * (c - k) + sorted_vals[c] * (k - f)


def _seed_benchmark_db(db_path: Path, finding_count: int = 100) -> int:
    conn = open_connection(db_path)
    try:
        init_schema(conn)
        store = ReviewStore(conn)
        uid = store.ensure_user("bench_user", "Benchmark Operator")
        rid = store.ensure_repo("org/nfr05-bench", platform="GITHUB")
        pid = store.upsert_pull_request(
            rid,
            1,
            "NFR-05 detail rendering benchmark",
            "bench/head",
            "main",
            "a" * 40,
            author_id=uid,
        )
        now = datetime.now(UTC)
        hunks = [
            DiffHunk(
                hunk_index=1,
                old_start_line=1,
                old_line_span=10,
                new_start_line=1,
                new_line_span=finding_count + 5,
                patch_content="@@ -1,10 +1,105 @@\n+x = 1",
                ast_context_snippet="def sample():\n    return 1",
            )
        ]
        snap = CodeSnapshot(
            repo_full_name="org/nfr05-bench",
            input_source=InputSource.GITHUB_PR,
            base_commit_sha="0" * 40,
            head_commit_sha="a" * 40,
            merge_base_sha="0" * 40,
            diff_hash="f" * 64,
            total_files=1,
            total_additions=finding_count,
            total_deletions=0,
            pr_number=1,
            pr_title="NFR-05 detail rendering benchmark",
            files=[
                ChangedFile(
                    old_path="src/module.py",
                    new_path="src/module.py",
                    change_type=ChangeType.MODIFIED,
                    hunks=hunks,
                )
            ],
        )
        cats = list(Category)
        sevs = [Severity.HIGH, Severity.MEDIUM, Severity.LOW]
        findings = [
            ReviewFinding(
                issue_fingerprint=f"nfr05-fp-{idx:04d}",
                file_path="src/module.py",
                diff_side=DiffSide.RIGHT,
                start_line=idx + 1,
                end_line=idx + 1,
                hunk_index=1,
                category=cats[idx % len(cats)],
                finding_kind=FindingKind.DEFECT if idx % 2 == 0 else FindingKind.SUGGESTION,
                severity=sevs[idx % len(sevs)],
                evidence_status=EvidenceStatus.GROUNDED,
                title=f"Synthetic benchmark finding #{idx + 1}",
                explanation="Generated solely to measure SSR HTML rendering latency at 100 findings.",
                code_evidence=f"value_{idx} = compute({idx})",
                suggested_fix=f"value_{idx} = safe_compute({idx})" if idx % 3 == 0 else None,
                sources=[SourceType.RUFF if idx % 2 == 0 else SourceType.LLM],
            )
            for idx in range(finding_count)
        ]
        qas = [
            QualityAssessment(
                dimension_name=cat,
                rubric_version="rubric-v1",
                assessment_status=AssessmentStatus.ISSUES_FOUND,
                is_scope_complete=True,
                summary_rationale="Benchmark assessment row.",
            )
            for cat in cats
        ]
        req = ReviewRequest(repo_full_name="org/nfr05-bench", execution_mode=ExecutionMode.A_STATIC)
        rep = ReviewReport(
            idempotency_key="nfr05-bench-idem-key",
            snapshot=snap,
            execution_mode=ExecutionMode.A_STATIC,
            context_policy=ContextPolicy.NOT_APPLICABLE,
            run_status=RunStatus.COMPLETED,
            is_full_coverage=True,
            findings=findings,
            quality_assessments=qas,
            created_at=now,
            started_at=now,
            finished_at=now,
        )
        cfg_id = store.ensure_review_config(rid, req, None)
        sid, f_map, h_map = store.save_snapshot(rid, snap, pr_id=pid)
        run_id, _ = store.create_run(sid, cfg_id, req, rep.idempotency_key, requested_by=uid)
        store.persist_report(run_id, sid, f_map, h_map, rep)
        return run_id
    finally:
        conn.close()


def _summarize(latencies_ms: list[float], elapsed_s: float) -> dict[str, float | int]:
    ordered = sorted(latencies_ms)
    return {
        "count": len(ordered),
        "min_ms": round(ordered[0], 3),
        "mean_ms": round(statistics.fmean(ordered), 3),
        "p50_ms": round(_percentile(ordered, 50.0), 3),
        "p95_ms": round(_percentile(ordered, 95.0), 3),
        "p99_ms": round(_percentile(ordered, 99.0), 3),
        "max_ms": round(ordered[-1], 3),
        "req_per_s": round(len(ordered) / elapsed_s, 2) if elapsed_s > 0 else 0.0,
    }


def run_benchmark(
    batches: int = 3,
    requests_per_batch: int = 200,
    finding_count: int = 100,
    sla_p95_ms: float = 3000.0,
) -> dict[str, object]:
    with tempfile.TemporaryDirectory(prefix="crllm_nfr05_") as tmp_dir:
        db_path = Path(tmp_dir) / "nfr05_bench.db"
        run_id = _seed_benchmark_db(db_path, finding_count=finding_count)
        app = create_app(db_path=db_path, enable_webhook_worker=False)
        all_latencies: list[float] = []
        batch_reports: list[dict[str, float | int]] = []
        errors = 0
        payload_bytes = 0
        total_start = time.perf_counter()

        with TestClient(app) as client:
            # Warmup request excluded from latency distribution.
            warm = client.get(f"/runs/{run_id}")
            if warm.status_code != 200:
                raise RuntimeError(f"Warmup failed with HTTP {warm.status_code}")
            payload_bytes = len(warm.content)

            for batch_idx in range(1, batches + 1):
                b_lat: list[float] = []
                b_start = time.perf_counter()
                for _ in range(requests_per_batch):
                    t0 = time.perf_counter()
                    resp = client.get(f"/runs/{run_id}")
                    dt_ms = (time.perf_counter() - t0) * 1000.0
                    b_lat.append(dt_ms)
                    if resp.status_code != 200:
                        errors += 1
                b_elapsed = time.perf_counter() - b_start
                all_latencies.extend(b_lat)
                summary = _summarize(b_lat, b_elapsed)
                summary["batch"] = batch_idx
                batch_reports.append(summary)

        total_elapsed = time.perf_counter() - total_start
        overall = _summarize(all_latencies, total_elapsed)
        p95_val = float(overall["p95_ms"])
        return {
            "findings": finding_count,
            "payload_bytes": payload_bytes,
            "batches": batch_reports,
            "overall": overall,
            "errors": errors,
            "sla_p95_ms": sla_p95_ms,
            "passed": errors == 0 and p95_val <= sla_p95_ms,
        }


def main() -> int:
    parser = argparse.ArgumentParser(description="Reproducible NFR-05 Web Console latency benchmark.")
    parser.add_argument("--batches", type=int, default=3)
    parser.add_argument("--requests", type=int, default=200)
    parser.add_argument("--findings", type=int, default=100)
    parser.add_argument("--sla-p95-ms", type=float, default=3000.0)
    args = parser.parse_args()
    result = run_benchmark(
        batches=args.batches,
        requests_per_batch=args.requests,
        finding_count=args.findings,
        sla_p95_ms=args.sla_p95_ms,
    )
    print(json.dumps(result, indent=2))
    return 0 if bool(result["passed"]) else 1


if __name__ == "__main__":
    raise SystemExit(main())
