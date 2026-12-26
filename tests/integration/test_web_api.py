import base64
import hashlib
import hmac
import json
from pathlib import Path

import httpx
import respx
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
from code_review_llm.ingest import GitHubClient, GitHubConfig, ingest_snapshot_pair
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
    app = create_app(db_path=db_path, webhook_secret="test-secret")  # nosec B106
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
    no_secret_client = TestClient(create_app(db_path=db_path, webhook_secret=""))  # nosec B106
    resp_503 = no_secret_client.post("/webhooks/github", content=b"{}")
    assert resp_503.status_code == 503

    secret = "wh-secret-123"  # nosec B105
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


def test_csp_headers_and_no_inline_script_or_style(tmp_path: Path) -> None:
    db_path = tmp_path / "csp.db"
    run_id, _fid = _seed_sample_db(db_path)
    app = create_app(db_path=db_path)
    client = TestClient(app)

    home = client.get("/")
    assert home.status_code == 200
    csp = home.headers.get("content-security-policy", "")
    assert "script-src 'self'" in csp
    assert "style-src 'self'" in csp
    assert "unsafe-inline" not in csp
    assert "style=" not in home.text

    detail = client.get(f"/runs/{run_id}")
    assert detail.status_code == 200
    assert "<script>" not in detail.text
    assert "style=" not in detail.text
    assert "<progress" in detail.text

    assert client.get("/static/app.js").status_code == 200
    assert client.get("/static/styles.css").status_code == 200


@respx.mock
def test_live_pr_review_worker_and_webhook_autorun(tmp_path: Path) -> None:
    repo = "org/live"
    base_sha = "1" * 40
    head_sha = "2" * 40
    b64_head = base64.b64encode(b"def f(x=[]):\n    return x\n").decode("ascii")
    respx.get(f"https://api.github.com/repos/{repo}/pulls/11").mock(
        return_value=httpx.Response(
            200,
            json={
                "number": 11,
                "title": "Live check",
                "state": "open",
                "base": {"sha": base_sha, "ref": "main", "repo": {"full_name": repo}},
                "head": {"sha": head_sha, "ref": "feat", "repo": {"full_name": repo}},
            },
        )
    )
    respx.get(f"https://api.github.com/repos/{repo}/compare/{base_sha}...{head_sha}").mock(
        return_value=httpx.Response(200, json={"merge_base_commit": {"sha": base_sha}})
    )
    respx.get(f"https://api.github.com/repos/{repo}/pulls/11/files", params={"per_page": "100"}).mock(
        return_value=httpx.Response(
            200,
            json=[
                {
                    "filename": "mod.py",
                    "status": "added",
                    "additions": 2,
                    "deletions": 0,
                    "patch": "@@ -0,0 +1,2 @@\n+def f(x=[]):\n+    return x",
                }
            ],
        )
    )
    respx.get(f"https://api.github.com/repos/{repo}/contents/mod.py", params={"ref": head_sha}).mock(
        return_value=httpx.Response(200, json={"encoding": "base64", "content": b64_head})
    )
    respx.get(
        f"https://api.github.com/repos/{repo}/contents/.code-review-llm.yaml",
        params={"ref": base_sha},
    ).mock(return_value=httpx.Response(404))
    respx.get(
        f"https://api.github.com/repos/{repo}/contents/.code-review-llm.yml",
        params={"ref": base_sha},
    ).mock(return_value=httpx.Response(404))

    db_path = tmp_path / "live.db"
    secret = "wh-live-secret"  # nosec B105
    app = create_app(
        db_path=db_path,
        webhook_secret=secret,
        api_token="",  # nosec B106
        enable_webhook_worker=True,
        github_client_factory=lambda: GitHubClient(GitHubConfig(token="tok-live")),  # nosec B106
    )
    with TestClient(app) as client:
        trig = client.post(
            "/api/reviews/github",
            json={
                "pr_url": f"https://github.com/{repo}/pull/11",
                "mode": "A_STATIC",
                "allow_external_llm": False,
            },
        )
        assert trig.status_code == 202
        job_id = trig.json()["job_id"]
        assert app.state.worker.wait_all(timeout=25.0)

        job_resp = client.get(f"/api/jobs/{job_id}")
        assert job_resp.status_code == 200
        job_data = job_resp.json()
        assert job_data["status"] == "COMPLETED"
        assert job_data["run_id"] is not None
        assert job_data["findings_count"] >= 1
        assert client.get(f"/runs/{job_data['run_id']}").status_code == 200

        wh_body = json.dumps(
            {
                "action": "opened",
                "repository": {"full_name": repo, "html_url": f"https://github.com/{repo}"},
                "pull_request": {
                    "number": 11,
                    "title": "Live webhook check",
                    "state": "open",
                    "head": {"ref": "feat", "sha": head_sha, "repo": {"full_name": repo}},
                    "base": {"ref": "main"},
                },
            }
        ).encode("utf-8")
        wh_sig = "sha256=" + hmac.new(secret.encode("utf-8"), wh_body, hashlib.sha256).hexdigest()
        wh_resp = client.post(
            "/webhooks/github",
            content=wh_body,
            headers={
                "X-Hub-Signature-256": wh_sig,
                "X-GitHub-Event": "pull_request",
                "X-GitHub-Delivery": "deliv-live-11",
            },
        )
        assert wh_resp.status_code == 202
        wh_job_id = wh_resp.json().get("job_id")
        assert wh_job_id is not None
        assert app.state.worker.wait_all(timeout=25.0)
        assert client.get(f"/api/jobs/{wh_job_id}").json()["status"] == "COMPLETED"


@respx.mock
def test_api_token_auth_csrf_origin_and_rate_limit(tmp_path: Path) -> None:
    respx.get("https://api.github.com/repos/org/r1/pulls/1").mock(return_value=httpx.Response(404))
    respx.get("https://api.github.com/repos/org/r2/pulls/2").mock(return_value=httpx.Response(404))
    db_path = tmp_path / "auth.db"
    run_id, fid = _seed_sample_db(db_path)
    app = create_app(
        db_path=db_path,
        api_token="op-secret-42",  # nosec B106
        review_rate_limit=2,
        auth_rate_limit=5,
        trusted_proxies=["testclient"],
    )
    with TestClient(app) as client:
        assert client.get("/health").status_code == 200
        assert client.get("/api/status").status_code == 401
        assert client.get("/api/runs").status_code == 401
        assert client.get(f"/api/runs/{run_id}").status_code == 401
        assert client.get("/api/jobs").status_code == 401
        assert client.get("/api/jobs/missing").status_code == 401

        detail_unauth = client.get(f"/runs/{run_id}", follow_redirects=False)
        assert detail_unauth.status_code == 303
        assert detail_unauth.headers["location"] == "/"

        home_unauth = client.get("/")
        assert home_unauth.status_code == 200
        assert 'action="/auth/login-form"' in home_unauth.text
        assert "org/web-demo" not in home_unauth.text
        assert 'id="live-review-form"' not in home_unauth.text

        unauth_fb = client.post(
            f"/api/findings/{fid}/feedback",
            json={"feedback_label": "VALID"},
        )
        assert unauth_fb.status_code == 401

        unauth_rev = client.post(
            "/api/reviews/github",
            json={
                "repo_full_name": "org/demo",
                "pr_number": 1,
                "mode": "A_STATIC",
                "allow_external_llm": False,
            },
        )
        assert unauth_rev.status_code == 401

        bad_origin = client.post(
            f"/api/findings/{fid}/feedback",
            headers={"Authorization": "Bearer op-secret-42", "Origin": "https://evil.example"},
            json={"feedback_label": "VALID"},
        )
        assert bad_origin.status_code == 403

        null_cross = client.post(
            "/auth/login-form",
            headers={"Origin": "null", "Sec-Fetch-Site": "cross-site"},
            data={"token": "op-secret-42"},  # nosec B105
        )
        assert null_cross.status_code == 403

        null_same = client.post(
            "/auth/login-form",
            headers={"Origin": "null", "Sec-Fetch-Site": "same-origin"},
            data={"token": "op-secret-42"},  # nosec B105
            follow_redirects=False,
        )
        assert null_same.status_code == 303
        client.cookies.clear()

        https_login = client.post(
            "/auth/login",
            json={"token": "op-secret-42"},  # nosec B105
            headers={"X-Forwarded-Proto": "https", "X-Forwarded-For": "203.0.113.10"},
        )
        assert https_login.status_code == 200
        set_cookie = https_login.headers.get("set-cookie", "")
        assert "Secure" in set_cookie
        assert "Max-Age=28800" in set_cookie

        login = client.post(
            "/auth/login",
            json={"token": "op-secret-42"},  # nosec B105
            headers={"X-Forwarded-For": "203.0.113.11"},
        )
        assert login.status_code == 200
        assert "Max-Age=28800" in login.headers.get("set-cookie", "")

        st = client.get("/api/status").json()
        assert st["auth_required"] is True
        assert st["authorized"] is True
        assert client.get("/api/runs").status_code == 200
        assert client.get(f"/api/runs/{run_id}").status_code == 200
        assert client.get("/api/jobs").status_code == 200
        assert client.get(f"/runs/{run_id}").status_code == 200
        assert "org/web-demo" in client.get("/").text

        ok_fb = client.post(
            f"/api/findings/{fid}/feedback",
            json={"feedback_label": "VALID", "reason_note": "Cookie auth works"},
        )
        assert ok_fb.status_code == 201

        r1 = client.post(
            "/api/reviews/github",
            headers={"X-Forwarded-For": "198.51.100.1"},
            json={
                "repo_full_name": "org/r1",
                "pr_number": 1,
                "mode": "A_STATIC",
                "allow_external_llm": False,
            },
        )
        r2 = client.post(
            "/api/reviews/github",
            headers={"X-Forwarded-For": "198.51.100.1"},
            json={
                "repo_full_name": "org/r2",
                "pr_number": 2,
                "mode": "A_STATIC",
                "allow_external_llm": False,
            },
        )
        r3 = client.post(
            "/api/reviews/github",
            headers={"X-Forwarded-For": "198.51.100.1"},
            json={
                "repo_full_name": "org/r3",
                "pr_number": 3,
                "mode": "A_STATIC",
                "allow_external_llm": False,
            },
        )
        assert r1.status_code == 202
        assert r2.status_code == 202
        assert r3.status_code == 429

        other_ip = client.post(
            "/api/reviews/github",
            headers={"X-Forwarded-For": "198.51.100.2"},
            json={
                "repo_full_name": "org/r1",
                "pr_number": 1,
                "mode": "A_STATIC",
                "allow_external_llm": False,
            },
        )
        assert other_ip.status_code == 202
        app.state.worker.wait_all(timeout=5.0)


@respx.mock
def test_fork_clamp_allowed_repos_rate_limits_and_single_ingest(tmp_path: Path) -> None:
    repo = "org/allowed"
    fork_repo = "stranger/allowed"
    base_sha = "1" * 40
    head_sha = "2" * 40
    b64_cfg = base64.b64encode(b"exclude_globs:\n  - 'generated/*'\n").decode("ascii")
    b64_head = base64.b64encode(b"def ok(x=None):\n    return x\n").decode("ascii")

    respx.get(f"https://api.github.com/repos/{repo}/pulls/7").mock(
        return_value=httpx.Response(
            200,
            json={
                "number": 7,
                "title": "Single ingest check",
                "state": "open",
                "base": {"sha": base_sha, "ref": "main", "repo": {"full_name": repo}},
                "head": {"sha": head_sha, "ref": "feat", "repo": {"full_name": repo}},
            },
        )
    )
    respx.get(
        f"https://api.github.com/repos/{repo}/contents/.code-review-llm.yaml",
        params={"ref": base_sha},
    ).mock(return_value=httpx.Response(200, json={"encoding": "base64", "content": b64_cfg}))
    respx.get(f"https://api.github.com/repos/{repo}/compare/{base_sha}...{head_sha}").mock(
        return_value=httpx.Response(200, json={"merge_base_commit": {"sha": base_sha}})
    )
    files_route = respx.get(f"https://api.github.com/repos/{repo}/pulls/7/files", params={"per_page": "100"})
    files_route.mock(
        return_value=httpx.Response(
            200,
            json=[
                {
                    "filename": "generated/auto.py",
                    "status": "added",
                    "additions": 2,
                    "deletions": 0,
                    "patch": "@@ -0,0 +1,2 @@\n+def bad(x=[]):\n+    return x",
                },
                {
                    "filename": "app.py",
                    "status": "added",
                    "additions": 2,
                    "deletions": 0,
                    "patch": "@@ -0,0 +1,2 @@\n+def ok(x=None):\n+    return x",
                },
            ],
        )
    )
    respx.get(f"https://api.github.com/repos/{repo}/contents/app.py", params={"ref": head_sha}).mock(
        return_value=httpx.Response(200, json={"encoding": "base64", "content": b64_head})
    )

    respx.get(f"https://api.github.com/repos/{repo}/pulls/8").mock(
        return_value=httpx.Response(
            200,
            json={
                "number": 8,
                "title": "Fork PR",
                "state": "open",
                "base": {"sha": "3" * 40, "ref": "main", "repo": {"full_name": repo}},
                "head": {"sha": head_sha, "ref": "feat", "repo": {"full_name": fork_repo}},
            },
        )
    )
    respx.get(
        f"https://api.github.com/repos/{repo}/contents/.code-review-llm.yaml",
        params={"ref": "3" * 40},
    ).mock(return_value=httpx.Response(404))
    respx.get(
        f"https://api.github.com/repos/{repo}/contents/.code-review-llm.yml",
        params={"ref": "3" * 40},
    ).mock(return_value=httpx.Response(404))

    db_path = tmp_path / "hardening.db"
    secret = "wh-secret-99"  # nosec B105
    app = create_app(
        db_path=db_path,
        webhook_secret=secret,
        allow_fork_prs=False,
        api_token="tok-hard-99",  # nosec B106
        auth_rate_limit=2,
        webhook_rate_limit=2,
        allowed_repos=[repo],
        trusted_proxies=["testclient"],
        github_client_factory=lambda: GitHubClient(GitHubConfig(token="tok-gh")),  # nosec B106
    )
    with TestClient(app) as client:
        for idx in range(3):
            bad_login = client.post(
                "/auth/login",
                headers={"X-Forwarded-For": "203.0.113.50"},
                json={"token": "wrong"},  # nosec B105
            )
            assert bad_login.status_code == (401 if idx < 2 else 429)

        auth_hdr = {"Authorization": "Bearer tok-hard-99"}
        denied_repo = client.post(
            "/api/reviews/github",
            headers=auth_hdr,
            json={
                "repo_full_name": "org/forbidden",
                "pr_number": 1,
                "mode": "A_STATIC",
                "allow_external_llm": False,
            },
        )
        assert denied_repo.status_code == 403

        single_ingest = client.post(
            "/api/reviews/github",
            headers=auth_hdr,
            json={
                "repo_full_name": repo,
                "pr_number": 7,
                "mode": "A_STATIC",
                "allow_external_llm": False,
            },
        )
        assert single_ingest.status_code == 202
        assert app.state.worker.wait_all(timeout=15.0)
        assert files_route.call_count == 1
        j_single = client.get(f"/api/jobs/{single_ingest.json()['job_id']}", headers=auth_hdr).json()
        assert j_single["status"] == "COMPLETED"
        assert j_single["findings_count"] == 0

        fork_attempt = client.post(
            "/api/reviews/github",
            headers=auth_hdr,
            json={
                "repo_full_name": repo,
                "pr_number": 8,
                "mode": "A_STATIC",
                "allow_external_llm": False,
                "allow_fork_prs": True,
            },
        )
        assert fork_attempt.status_code == 202
        assert app.state.worker.wait_all(timeout=5.0)
        j_fork = client.get(f"/api/jobs/{fork_attempt.json()['job_id']}", headers=auth_hdr).json()
        assert j_fork["status"] == "FAILED"
        assert "Fork PR" in (j_fork["error_detail"] or "")

        wh_bad_repo = json.dumps(
            {
                "action": "opened",
                "repository": {"full_name": "org/forbidden", "html_url": "https://github.com/org/forbidden"},
                "pull_request": {
                    "number": 1,
                    "title": "Blocked repo",
                    "state": "open",
                    "head": {"ref": "f", "sha": head_sha, "repo": {"full_name": "org/forbidden"}},
                    "base": {"ref": "main"},
                },
            }
        ).encode("utf-8")
        wh_sig = "sha256=" + hmac.new(secret.encode("utf-8"), wh_bad_repo, hashlib.sha256).hexdigest()
        wh1 = client.post(
            "/webhooks/github",
            content=wh_bad_repo,
            headers={
                "X-Forwarded-For": "198.51.100.77",
                "X-Hub-Signature-256": wh_sig,
                "X-GitHub-Event": "pull_request",
                "X-GitHub-Delivery": "deliv-blocked-1",
            },
        )
        assert wh1.status_code == 403
        wh2 = client.post(
            "/webhooks/github",
            content=wh_bad_repo,
            headers={
                "X-Forwarded-For": "198.51.100.77",
                "X-Hub-Signature-256": wh_sig,
                "X-GitHub-Event": "pull_request",
                "X-GitHub-Delivery": "deliv-blocked-2",
            },
        )
        assert wh2.status_code == 403
        wh3 = client.post(
            "/webhooks/github",
            content=wh_bad_repo,
            headers={
                "X-Forwarded-For": "198.51.100.77",
                "X-Hub-Signature-256": wh_sig,
                "X-GitHub-Event": "pull_request",
                "X-GitHub-Delivery": "deliv-blocked-3",
            },
        )
        assert wh3.status_code == 429


def test_untrusted_proxy_ignores_spoofed_xff_and_multihop_resolution(tmp_path: Path) -> None:
    untrusted_app = create_app(
        db_path=tmp_path / "untrusted.db",
        api_token="tok-proxy-check",  # nosec B106
        auth_rate_limit=2,
    )
    with TestClient(untrusted_app) as client:
        codes = [
            client.post(
                "/auth/login",
                headers={"X-Forwarded-For": f"198.51.100.{i}", "X-Real-IP": f"192.0.2.{i}"},
                json={"token": "wrong"},  # nosec B105
            ).status_code
            for i in (1, 2, 3)
        ]
        assert codes == [401, 401, 429]

    trusted_app = create_app(
        db_path=tmp_path / "trusted.db",
        api_token="tok-proxy-check",  # nosec B106
        auth_rate_limit=2,
        trusted_proxies=["testclient", "10.0.0.0/8"],
    )
    with TestClient(trusted_app) as client:
        for idx in range(2):
            r = client.post(
                "/auth/login",
                headers={"X-Forwarded-For": "198.51.100.9, 10.0.0.2"},
                json={"token": "wrong"},  # nosec B105
            )
            assert r.status_code == 401, f"Attempt {idx} should not hit rate limit yet"
        r_limited = client.post(
            "/auth/login",
            headers={"X-Forwarded-For": "198.51.100.9, 10.0.0.3"},
            json={"token": "wrong"},  # nosec B105
        )
        assert r_limited.status_code == 429
        r_other = client.post(
            "/auth/login",
            headers={"X-Forwarded-For": "203.0.113.5, 10.0.0.3"},
            json={"token": "wrong"},  # nosec B105
        )
        assert r_other.status_code == 401


def test_forwarded_proto_requires_trusted_proxy_for_secure_cookie(tmp_path: Path) -> None:
    untrusted_app = create_app(
        db_path=tmp_path / "untrusted_proto.db",
        api_token="tok-proto-check",  # nosec B106
    )
    with TestClient(untrusted_app) as client:
        r_api = client.post(
            "/auth/login",
            headers={"X-Forwarded-Proto": "https"},
            json={"token": "tok-proto-check"},  # nosec B105
        )
        assert r_api.status_code == 200
        cookie_api = r_api.headers.get("set-cookie", "")
        assert "crl_auth=" in cookie_api
        assert "Secure" not in cookie_api

        r_form = client.post(
            "/auth/login-form",
            headers={"X-Forwarded-Proto": "https"},
            data={"token": "tok-proto-check"},  # nosec B105
            follow_redirects=False,
        )
        assert r_form.status_code == 303
        cookie_form = r_form.headers.get("set-cookie", "")
        assert "crl_auth=" in cookie_form
        assert "Secure" not in cookie_form

    trusted_app = create_app(
        db_path=tmp_path / "trusted_proto.db",
        api_token="tok-proto-check",  # nosec B106
        trusted_proxies=["testclient"],
    )
    with TestClient(trusted_app) as client:
        r_api = client.post(
            "/auth/login",
            headers={"X-Forwarded-Proto": "https"},
            json={"token": "tok-proto-check"},  # nosec B105
        )
        assert r_api.status_code == 200
        assert "Secure" in r_api.headers.get("set-cookie", "")

        r_form = client.post(
            "/auth/login-form",
            headers={"X-Forwarded-Proto": "https"},
            data={"token": "tok-proto-check"},  # nosec B105
            follow_redirects=False,
        )
        assert r_form.status_code == 303
        assert "Secure" in r_form.headers.get("set-cookie", "")

        r_http = client.post(
            "/auth/login",
            headers={"X-Forwarded-Proto": "http"},
            json={"token": "tok-proto-check"},  # nosec B105
        )
        assert r_http.status_code == 200
        assert "Secure" not in r_http.headers.get("set-cookie", "")
