import hashlib
import hmac
import json
from pathlib import Path

from fastapi.testclient import TestClient

from code_review_llm.db import ReviewStore, init_schema, open_connection
from code_review_llm.domain import (
    AssessmentStatus,
    Category,
    ContextPolicy,
    DiffSide,
    EvidenceStatus,
    ExecutionMode,
    FilterStatus,
    FindingCandidate,
    FindingKind,
    FixVerificationStatus,
    QualityAssessment,
    ReviewFinding,
    ReviewPolicy,
    ReviewRequest,
    Severity,
    SourceType,
)
from code_review_llm.ingest import ingest_snapshot_pair
from code_review_llm.pipeline import ReviewOrchestrator, save_review_run
from code_review_llm.web import create_app


def _seed_sample_db(db_path: Path) -> tuple[int, int]:
    conn = open_connection(db_path)
    init_schema(conn)
    store = ReviewStore(conn)

    ing = ingest_snapshot_pair(
        "org/web-demo",
        base_files={"svc.py": "def run_q(cur, uid):\n    return uid\n"},
        head_files={
            "svc.py": (
                "def run_q(cur, uid):\n"
                "    tok = 'ghp_1234567890abcdefghij1234567890'\n"
                "    cur.execute(f'SELECT * FROM u WHERE id={uid}')\n"
                "    return tok\n"
            )
        },
        pr_number=17,
        pr_title="<script>alert(1)</script> SQL check ghp_1234567890abcdefghij1234567890",
    )
    req = ReviewRequest(
        repo_full_name="org/web-demo",
        execution_mode=ExecutionMode.A_STATIC,
        context_policy=ContextPolicy.NOT_APPLICABLE,
        policy=ReviewPolicy(),
    )
    rep = ReviewOrchestrator().run(ing, req)
    saved = save_review_run(store, req, rep)
    assert saved.run_id is not None

    store.conn.execute(
        "UPDATE PullRequest SET current_head_sha = ? WHERE pr_number = 17",
        ("deadbeef" * 5,),
    )
    store.conn.commit()
    row = store.conn.execute(
        "SELECT finding_id FROM ReviewFinding WHERE run_id = ? ORDER BY finding_id ASC LIMIT 1",
        (saved.run_id,),
    ).fetchone()
    assert row is not None
    fid = int(row["finding_id"])
    conn.close()
    return saved.run_id, fid


def test_web_dashboard_routes_redaction_xss_and_feedback(tmp_path: Path) -> None:
    db_path = tmp_path / "web.db"
    run_id, finding_id = _seed_sample_db(db_path)
    app = create_app(db_path=db_path, webhook_secret="test-secret")
    client = TestClient(app)

    health = client.get("/health")
    assert health.status_code == 200
    assert health.json() == {"status": "ok", "db_ready": True}
    assert health.headers["x-content-type-options"] == "nosniff"
    assert health.headers["x-frame-options"] == "DENY"

    home = client.get("/")
    assert home.status_code == 200
    assert "org/web-demo" in home.text
    assert "STALE" in home.text

    detail = client.get(f"/runs/{run_id}")
    assert detail.status_code == 200
    assert "&lt;script&gt;alert(1)&lt;/script&gt;" in detail.text
    assert "<script>alert(1)</script>" not in detail.text
    assert "ghp_1234567890abcdefghij1234567890" not in detail.text
    assert "[REDACTED]" in detail.text
    assert "STALE HEAD" in detail.text

    missing = client.get("/runs/999999")
    assert missing.status_code == 404

    api_runs = client.get("/api/runs", params={"mode": "A_STATIC", "repo": "web-demo"})
    assert api_runs.status_code == 200
    assert api_runs.json()["count"] == 1

    api_detail = client.get(f"/api/runs/{run_id}")
    assert api_detail.status_code == 200
    payload_str = json.dumps(api_detail.json())
    assert "ghp_1234567890abcdefghij1234567890" not in payload_str

    bad_fb = client.post(
        f"/api/findings/{finding_id}/feedback",
        json={"feedback_label": "INVALID", "reason_note": "   "},
    )
    assert bad_fb.status_code == 422

    ok_fb = client.post(
        f"/api/findings/{finding_id}/feedback",
        json={"feedback_label": "VALID", "reason_note": "Confirmed SQLi", "username": "alice"},
    )
    assert ok_fb.status_code == 201
    assert ok_fb.json()["revision_no"] == 1

    rev2_fb = client.post(
        f"/api/findings/{finding_id}/feedback",
        json={"feedback_label": "INVALID", "reason_note": "Test harness only", "username": "alice"},
    )
    assert rev2_fb.status_code == 201
    assert rev2_fb.json()["revision_no"] == 2

    missing_fb = client.post(
        "/api/findings/999999/feedback",
        json={"feedback_label": "VALID"},
    )
    assert missing_fb.status_code == 404

    form_fb = client.post(
        f"/runs/{run_id}/findings/{finding_id}/feedback",
        data={"feedback_label": "NEEDS_VERIFICATION", "reason_note": "Check caller", "username": "bob"},
        follow_redirects=False,
    )
    assert form_fb.status_code == 303

    too_long_note = client.post(
        f"/api/findings/{finding_id}/feedback",
        json={"feedback_label": "VALID", "reason_note": "x" * 2001, "username": "alice"},
    )
    assert too_long_note.status_code == 422

    too_long_user = client.post(
        f"/api/findings/{finding_id}/feedback",
        json={"feedback_label": "VALID", "reason_note": "ok", "username": "u" * 101},
    )
    assert too_long_user.status_code == 422

    too_long_form_note = client.post(
        f"/runs/{run_id}/findings/{finding_id}/feedback",
        data={"feedback_label": "VALID", "reason_note": "x" * 2001, "username": "bob"},
        follow_redirects=False,
    )
    assert too_long_form_note.status_code == 422

    too_long_form_user = client.post(
        f"/runs/{run_id}/findings/{finding_id}/feedback",
        data={"feedback_label": "VALID", "reason_note": "ok", "username": "u" * 101},
        follow_redirects=False,
    )
    assert too_long_form_user.status_code == 422

    xss_fb = client.post(
        f"/api/findings/{finding_id}/feedback",
        json={
            "feedback_label": "VALID",
            "reason_note": "<script>alert(1)</script> check",
            "username": "<script>alert(2)</script>",
        },
    )
    assert xss_fb.status_code == 201
    detail_after = client.get(f"/runs/{run_id}")
    assert detail_after.status_code == 200
    assert "<script>alert(1)</script>" not in detail_after.text
    assert "<script>alert(2)</script>" not in detail_after.text
    assert "&lt;script&gt;alert(1)&lt;/script&gt; check" in detail_after.text
    assert "&lt;script&gt;alert(2)&lt;/script&gt;" in detail_after.text


def test_webhook_endpoint_security_and_dedup(tmp_path: Path) -> None:
    db_path = tmp_path / "wh.db"
    no_secret_client = TestClient(create_app(db_path=db_path, webhook_secret=""))
    resp_503 = no_secret_client.post("/webhooks/github", content=b"{}")
    assert resp_503.status_code == 503

    secret = "wh-secret-123"
    client = TestClient(create_app(db_path=db_path, webhook_secret=secret))
    body = json.dumps(
        {
            "action": "opened",
            "repository": {"full_name": "org/app", "html_url": "https://github.com/org/app"},
            "pull_request": {
                "number": 42,
                "title": "Fix bug",
                "state": "open",
                "head": {"ref": "feat", "sha": "a" * 40, "repo": {"full_name": "org/app"}},
                "base": {"ref": "main"},
            },
        }
    ).encode("utf-8")
    sig = "sha256=" + hmac.new(secret.encode("utf-8"), body, hashlib.sha256).hexdigest()

    bad = client.post(
        "/webhooks/github",
        content=body,
        headers={"X-Hub-Signature-256": "sha256=deadbeef", "X-GitHub-Event": "pull_request"},
    )
    assert bad.status_code == 401

    good = client.post(
        "/webhooks/github",
        content=body,
        headers={
            "X-Hub-Signature-256": sig,
            "X-GitHub-Event": "pull_request",
            "X-GitHub-Delivery": "deliv-100",
        },
    )
    assert good.status_code == 202
    assert good.json()["accepted"] is True

    dup = client.post(
        "/webhooks/github",
        content=body,
        headers={
            "X-Hub-Signature-256": sig,
            "X-GitHub-Event": "pull_request",
            "X-GitHub-Delivery": "deliv-100",
        },
    )
    assert dup.status_code == 200
    assert dup.json()["is_duplicate"] is True

    oversize_resp = client.post(
        "/webhooks/github",
        content=b"x" * (1_048_576 + 1),
        headers={"X-GitHub-Event": "pull_request"},
    )
    assert oversize_resp.status_code == 413

    def _chunk_stream():
        yield b"a" * 600_000
        yield b"b" * 600_000

    stream_resp = client.post(
        "/webhooks/github",
        content=_chunk_stream(),
        headers={"X-GitHub-Event": "pull_request"},
    )
    assert stream_resp.status_code == 413


def test_render_100_findings_report(tmp_path: Path) -> None:
    db_path = tmp_path / "heavy.db"
    conn = open_connection(db_path)
    init_schema(conn)
    store = ReviewStore(conn)

    head_lines = "\n".join(f"def fn_{i}(x=[]):\n    return x" for i in range(1, 105))
    ing = ingest_snapshot_pair(
        "org/heavy",
        base_files={"big.py": "def base_fn():\n    return 1\n"},
        head_files={"big.py": head_lines},
    )
    req = ReviewRequest(
        repo_full_name="org/heavy",
        execution_mode=ExecutionMode.A_STATIC,
        context_policy=ContextPolicy.NOT_APPLICABLE,
    )
    rep = ReviewOrchestrator().run(ing, req)
    findings = [
        ReviewFinding(
            issue_fingerprint=f"fp-{i:04d}",
            file_path="big.py",
            diff_side=DiffSide.RIGHT,
            start_line=1 + (i * 2),
            end_line=1 + (i * 2),
            hunk_index=1,
            category=Category.FUNCTIONAL,
            finding_kind=FindingKind.DEFECT,
            severity=Severity.HIGH,
            evidence_status=EvidenceStatus.GROUNDED,
            title=f"Mutable default in fn_{i}",
            explanation="Mutable default shared across calls",
            code_evidence=f"def fn_{i}(x=[]):",
            suggested_fix=f"def fn_{i}(x=None):",
            fix_verification_status=FixVerificationStatus.VERIFIED,
            sources=[SourceType.AST_CUSTOM],
        )
        for i in range(100)
    ]
    cands = [
        FindingCandidate(
            file_path="big.py",
            source_type=SourceType.AST_CUSTOM,
            diff_side=DiffSide.RIGHT,
            start_line=1 + (i * 2),
            end_line=1 + (i * 2),
            category=Category.FUNCTIONAL,
            severity=Severity.HIGH,
            title=f"Mutable default in fn_{i}",
            raw_message="Mutable default shared across calls",
            code_evidence=f"def fn_{i}(x=[]):",
            rule_code="AST01",
            filter_status=FilterStatus.KEPT,
            merged_fingerprint=f"fp-{i:04d}",
        )
        for i in range(100)
    ]
    heavy_rep = rep.model_copy(
        update={
            "findings": findings,
            "candidates": cands,
            "quality_assessments": [
                QualityAssessment(
                    dimension_name=Category.FUNCTIONAL,
                    rubric_version="rubric-v1",
                    assessment_status=AssessmentStatus.ISSUES_FOUND,
                    is_scope_complete=True,
                    summary_rationale="100 defects",
                )
            ],
        }
    )
    saved = save_review_run(store, req, heavy_rep)
    conn.close()

    client = TestClient(create_app(db_path=db_path))
    resp = client.get(f"/runs/{saved.run_id}")
    assert resp.status_code == 200
    assert "Grounded Findings" in resp.text
    assert "fn_99" in resp.text
