import base64
import hashlib
import hmac
import json
from datetime import UTC, datetime
from pathlib import Path

import httpx
import pytest
import respx
from typer.testing import CliRunner

from code_review_llm.cli.main import app
from code_review_llm.db import ReviewStore, init_schema, open_connection
from code_review_llm.domain import (
    AssessmentStatus,
    Category,
    ChangedFile,
    ChangeType,
    CodeSnapshot,
    ContextPolicy,
    DiffSide,
    EvidenceStatus,
    ExecutionMode,
    FindingKind,
    FixVerificationStatus,
    InputSource,
    PatchStatus,
    PublishStatus,
    QualityAssessment,
    ReviewFinding,
    ReviewPolicy,
    ReviewReport,
    ReviewRequest,
    RunStatus,
    Severity,
    SourceType,
)
from code_review_llm.ingest import (
    GitHubClient,
    GitHubConfig,
    InputRejectedError,
    WebhookAuthError,
    ingest_github_pr,
    process_github_webhook,
    verify_github_signature,
)
from code_review_llm.pipeline import ReviewOrchestrator, save_review_run
from code_review_llm.reporters import GitHubPublisher, render_inline_comment


def _b64(text: str) -> str:
    return base64.b64encode(text.encode("utf-8")).decode("ascii")


def _sign(body: bytes, secret: str) -> str:
    return "sha256=" + hmac.new(secret.encode("utf-8"), body, hashlib.sha256).hexdigest()


@respx.mock
def test_github_ingest_pagination_fork_guard_and_missing_patch() -> None:
    base_sha = "1" * 40
    head_sha = "2" * 40
    mb_sha = "3" * 40
    repo = "org/app"

    respx.get(f"https://api.github.com/repos/{repo}/pulls/12").mock(
        return_value=httpx.Response(
            200,
            json={
                "number": 12,
                "title": "Harden query",
                "body": "Parameterize SQL",
                "state": "open",
                "base": {"sha": base_sha, "ref": "main", "repo": {"full_name": repo}},
                "head": {"sha": head_sha, "ref": "feat/sql", "repo": {"full_name": repo}},
            },
        )
    )
    respx.get(f"https://api.github.com/repos/{repo}/compare/{base_sha}...{head_sha}").mock(
        return_value=httpx.Response(200, json={"merge_base_commit": {"sha": mb_sha}})
    )

    patch_db = (
        "@@ -1,2 +1,3 @@\n"
        " def get_u(c, n):\n"
        "-    return c.execute('SELECT 1')\n"
        "+    q = f'SELECT * FROM u WHERE n={n}'\n"
        "+    return c.execute(q)"
    )
    respx.get(f"https://api.github.com/repos/{repo}/pulls/12/files", params={"per_page": "100"}).mock(
        return_value=httpx.Response(
            200,
            headers={"Link": f'<https://api.github.com/repos/{repo}/pulls/12/files?page=2>; rel="next"'},
            json=[
                {
                    "filename": "db.py",
                    "status": "modified",
                    "additions": 2,
                    "deletions": 1,
                    "patch": patch_db,
                }
            ],
        )
    )
    respx.get(f"https://api.github.com/repos/{repo}/pulls/12/files", params={"page": "2"}).mock(
        return_value=httpx.Response(
            200,
            json=[
                {"filename": "huge.py", "status": "modified", "additions": 900, "deletions": 100},
                {"filename": "logo.png", "status": "added", "additions": 0, "deletions": 0},
            ],
        )
    )

    base_py = "def get_u(c, n):\n    return c.execute('SELECT 1')\n"
    head_py = "def get_u(c, n):\n    q = f'SELECT * FROM u WHERE n={n}'\n    return c.execute(q)\n"
    respx.get(f"https://api.github.com/repos/{repo}/contents/db.py", params={"ref": mb_sha}).mock(
        return_value=httpx.Response(200, json={"encoding": "base64", "content": _b64(base_py)})
    )
    respx.get(f"https://api.github.com/repos/{repo}/contents/db.py", params={"ref": head_sha}).mock(
        return_value=httpx.Response(200, json={"encoding": "base64", "content": _b64(head_py)})
    )

    client = GitHubClient(GitHubConfig(token="tok-test"))  # nosec B106
    ingest, meta = ingest_github_pr(repo, 12, client=client)
    assert meta.merge_base_sha == mb_sha
    assert ingest.snapshot.input_source == InputSource.GITHUB_PR
    assert ingest.snapshot.total_files == 3
    by_path = {cf.display_path: cf for cf in ingest.snapshot.files}
    assert by_path["huge.py"].patch_status == PatchStatus.MISSING_PATCH
    assert by_path["logo.png"].patch_status == PatchStatus.BINARY

    rep = ReviewOrchestrator().run(
        ingest,
        ReviewRequest(repo_full_name=repo, execution_mode=ExecutionMode.A_STATIC),
    )
    assert rep.run_status == RunStatus.PARTIAL
    assert rep.is_full_coverage is False
    qa_map = {q.dimension_name: q for q in rep.quality_assessments}
    assert qa_map[Category.SECURITY].assessment_status == AssessmentStatus.ISSUES_FOUND
    assert qa_map[Category.SECURITY].is_scope_complete is False
    assert qa_map[Category.CONVENTION].assessment_status == AssessmentStatus.INSUFFICIENT_INFO

    respx.get(f"https://api.github.com/repos/{repo}/pulls/99").mock(
        return_value=httpx.Response(
            200,
            json={
                "number": 99,
                "title": "Fork change",
                "state": "open",
                "base": {"sha": base_sha, "ref": "main", "repo": {"full_name": repo}},
                "head": {"sha": head_sha, "ref": "patch", "repo": {"full_name": "attacker/app"}},
            },
        )
    )
    with pytest.raises(InputRejectedError, match="Fork PRs are blocked"):
        ingest_github_pr(repo, 99, client=client, allow_fork_prs=False)

    respx.get(f"https://api.github.com/repos/{repo}/pulls/100").mock(
        return_value=httpx.Response(
            200,
            json={
                "number": 100,
                "title": "SSRF pagination",
                "state": "open",
                "base": {"sha": base_sha, "ref": "main", "repo": {"full_name": repo}},
                "head": {"sha": head_sha, "ref": "feat/ssrf", "repo": {"full_name": repo}},
            },
        )
    )
    respx.get(f"https://api.github.com/repos/{repo}/pulls/100/files", params={"per_page": "100"}).mock(
        return_value=httpx.Response(
            200,
            headers={
                "Link": '<https://api.github.com.evil.com/repos/org/app/pulls/100/files?page=2>; rel="next"'
            },
            json=[],
        )
    )
    with pytest.raises(InputRejectedError, match="Disallowed external pagination URL"):
        ingest_github_pr(repo, 100, client=client)

    respx.get(f"https://api.github.com/repos/{repo}/pulls/101").mock(
        return_value=httpx.Response(
            200,
            json={
                "number": 101,
                "title": "Oversize file",
                "state": "open",
                "base": {"sha": base_sha, "ref": "main", "repo": {"full_name": repo}},
                "head": {"sha": head_sha, "ref": "feat/big", "repo": {"full_name": repo}},
            },
        )
    )
    respx.get(f"https://api.github.com/repos/{repo}/pulls/101/files", params={"per_page": "100"}).mock(
        return_value=httpx.Response(
            200,
            json=[
                {
                    "filename": "big.py",
                    "status": "added",
                    "additions": 1,
                    "deletions": 0,
                    "patch": "@@ -0,0 +1,1 @@\n+x = 1",
                }
            ],
        )
    )
    respx.get(f"https://api.github.com/repos/{repo}/contents/big.py", params={"ref": head_sha}).mock(
        return_value=httpx.Response(
            200,
            json={"size": 2_000_000, "encoding": "base64", "content": _b64("x = 1\n")},
        )
    )
    with pytest.raises(InputRejectedError, match="File exceeds 1 MiB limit"):
        ingest_github_pr(repo, 101, client=client)


def test_webhook_hmac_verification_dedup_and_stale_head_update(tmp_path: Path) -> None:
    secret = "wh-secret-123"  # nosec B105
    conn = open_connection(tmp_path / "wh.db")
    init_schema(conn)
    store = ReviewStore(conn)

    payload_dict = {
        "action": "synchronize",
        "repository": {"full_name": "org/app", "html_url": "https://github.com/org/app"},
        "pull_request": {
            "number": 7,
            "title": "Sync commit",
            "state": "open",
            "head": {"sha": "e" * 40, "ref": "feat/a", "repo": {"full_name": "org/app"}},
            "base": {"sha": "d" * 40, "ref": "main", "repo": {"full_name": "org/app"}},
        },
    }
    raw_body = json.dumps(payload_dict).encode("utf-8")
    assert verify_github_signature(raw_body, _sign(raw_body, secret), secret) is True
    assert verify_github_signature(raw_body, "sha256=bad", secret) is False

    with pytest.raises(WebhookAuthError):
        process_github_webhook(
            store,
            {"X-GitHub-Event": "pull_request", "X-GitHub-Delivery": "deliv-1", "X-Hub-Signature-256": "bad"},
            raw_body,
            secret,
        )

    rid = store.ensure_repo("org/app", platform="GITHUB")
    pid = store.upsert_pull_request(rid, 7, "Initial", "feat/a", "main", "c" * 40)
    snap = CodeSnapshot(
        repo_full_name="org/app",
        input_source=InputSource.GITHUB_PR,
        base_commit_sha="d" * 40,
        head_commit_sha="c" * 40,
        merge_base_sha="d" * 40,
        diff_hash="f" * 64,
        total_files=1,
        total_additions=1,
        total_deletions=0,
        pr_number=7,
        files=[ChangedFile(old_path="a.py", new_path="a.py", change_type=ChangeType.MODIFIED)],
    )
    sid, _, _ = store.save_snapshot(rid, snap, pr_id=pid)
    req = ReviewRequest(repo_full_name="org/app", execution_mode=ExecutionMode.A_STATIC)
    cfg_id = store.ensure_review_config(rid, req, None)
    run_id, _ = store.create_run(sid, cfg_id, req, "idem-wh-1")
    detail_before = store.get_run_detail(run_id)
    assert detail_before is not None and detail_before["is_stale"] is False

    headers = {
        "X-GitHub-Event": "pull_request",
        "X-GitHub-Delivery": "deliv-sync-1",
        "X-Hub-Signature-256": _sign(raw_body, secret),
    }
    dec1 = process_github_webhook(store, headers, raw_body, secret)
    assert dec1.accepted is True and dec1.is_duplicate is False

    detail_after = store.get_run_detail(run_id)
    assert detail_after is not None and detail_after["is_stale"] is True

    dec_dup = process_github_webhook(store, headers, raw_body, secret)
    assert dec_dup.accepted is False and dec_dup.is_duplicate is True

    fork_payload = json.dumps(
        {
            "action": "opened",
            "repository": {"full_name": "org/app"},
            "pull_request": {
                "number": 8,
                "title": "Fork PR",
                "state": "open",
                "head": {"sha": "a" * 40, "ref": "patch", "repo": {"full_name": "other/app"}},
                "base": {"sha": "b" * 40, "ref": "main", "repo": {"full_name": "org/app"}},
            },
        }
    ).encode("utf-8")
    dec_fork = process_github_webhook(
        store,
        {
            "X-GitHub-Event": "pull_request",
            "X-GitHub-Delivery": "deliv-fork-1",
            "X-Hub-Signature-256": _sign(fork_payload, secret),
        },
        fork_payload,
        secret,
    )
    assert dec_fork.accepted is False and "fork" in dec_fork.reason.lower()
    conn.close()


@respx.mock
def test_github_publisher_stale_multiline_and_reconciliation(tmp_path: Path) -> None:
    repo = "org/pub"
    head_sha = "b" * 40
    client = GitHubClient(GitHubConfig(token="tok-pub"))  # nosec B106
    publisher = GitHubPublisher()
    now = datetime(2026, 11, 22, 11, 0, tzinfo=UTC)

    snap = CodeSnapshot(
        repo_full_name=repo,
        input_source=InputSource.GITHUB_PR,
        base_commit_sha="a" * 40,
        head_commit_sha=head_sha,
        merge_base_sha="a" * 40,
        diff_hash="h" * 64,
        total_files=1,
        total_additions=3,
        total_deletions=0,
        pr_number=5,
        files=[ChangedFile(old_path="a.py", new_path="a.py", change_type=ChangeType.MODIFIED)],
    )
    f_multi = ReviewFinding(
        issue_fingerprint="fp-multi-1",
        file_path="a.py",
        diff_side=DiffSide.RIGHT,
        start_line=4,
        end_line=6,
        hunk_index=1,
        category=Category.SECURITY,
        finding_kind=FindingKind.DEFECT,
        severity=Severity.HIGH,
        evidence_status=EvidenceStatus.GROUNDED,
        title="SQLi multi",
        explanation="Interpolated query",
        code_evidence="cur.execute(f'...')",
        sources=[SourceType.BANDIT],
    )
    f_single = ReviewFinding(
        issue_fingerprint="fp-single-1",
        file_path="a.py",
        diff_side=DiffSide.RIGHT,
        start_line=9,
        end_line=9,
        hunk_index=1,
        category=Category.FUNCTIONAL,
        finding_kind=FindingKind.DEFECT,
        severity=Severity.MEDIUM,
        evidence_status=EvidenceStatus.GROUNDED,
        title="Bare except",
        explanation="Bare except catches SystemExit",
        code_evidence="except:",
        sources=[SourceType.AST_CUSTOM],
    )
    req = ReviewRequest(repo_full_name=repo, execution_mode=ExecutionMode.A_STATIC)
    report = ReviewReport(
        idempotency_key="idem-pub-1",
        snapshot=snap,
        execution_mode=ExecutionMode.A_STATIC,
        context_policy=ContextPolicy.NOT_APPLICABLE,
        run_status=RunStatus.COMPLETED,
        is_full_coverage=True,
        findings=[f_multi, f_single],
        quality_assessments=[
            QualityAssessment(
                dimension_name=c,
                rubric_version="rubric-v1",
                assessment_status=AssessmentStatus.NO_ISSUES_OBSERVED,
                is_scope_complete=True,
                summary_rationale="ok",
            )
            for c in Category
        ],
        created_at=now,
    )

    conn = open_connection(tmp_path / "pub.db")
    init_schema(conn)
    store = ReviewStore(conn)
    saved = save_review_run(store, req, report)

    gated = publisher.publish_report(saved, client, store=store, auto_publish_pr=False)
    assert gated.skipped_count == 3

    pr_route = respx.get(f"https://api.github.com/repos/{repo}/pulls/5")
    pr_route.mock(
        return_value=httpx.Response(
            200,
            json={"number": 5, "head": {"sha": "f" * 40, "ref": "h"}, "base": {"ref": "main"}},
        )
    )
    stale_res = publisher.publish_report(saved, client, store=store, auto_publish_pr=True)
    assert stale_res.stale is True
    assert (
        conn.execute(
            "SELECT COUNT(*) FROM PublicationRecord WHERE publish_status = ?",
            (PublishStatus.SKIPPED_STALE.value,),
        ).fetchone()[0]
        == 3
    )

    pr_route.mock(
        return_value=httpx.Response(
            200,
            json={"number": 5, "head": {"sha": head_sha, "ref": "h"}, "base": {"ref": "main"}},
        )
    )
    issue_list_route = respx.get(f"https://api.github.com/repos/{repo}/issues/5/comments")
    issue_list_route.mock(return_value=httpx.Response(200, json=[]))
    review_list_route = respx.get(f"https://api.github.com/repos/{repo}/pulls/5/comments")
    review_list_route.mock(return_value=httpx.Response(200, json=[]))

    summary_post = respx.post(f"https://api.github.com/repos/{repo}/issues/5/comments").mock(
        return_value=httpx.Response(201, json={"id": 9001})
    )
    inline_post = respx.post(f"https://api.github.com/repos/{repo}/pulls/5/comments")
    inline_post.side_effect = [
        httpx.Response(201, json={"id": 9002}),
        httpx.ReadTimeout("timeout after commit"),
    ]

    res1 = publisher.publish_report(saved, client, store=store, auto_publish_pr=True)
    assert res1.summary_comment_id == "9001"
    assert res1.published_count == 2
    assert res1.needs_reconciliation_count == 1
    first_inline_json = json.loads(inline_post.calls[0].request.content.decode("utf-8"))
    assert first_inline_json["start_line"] == 4 and first_inline_json["start_side"] == "RIGHT"
    assert first_inline_json["line"] == 6 and first_inline_json["side"] == "RIGHT"
    second_inline_json = json.loads(inline_post.calls[1].request.content.decode("utf-8"))
    assert second_inline_json["line"] == 9 and second_inline_json["side"] == "RIGHT"
    assert "start_line" not in second_inline_json and "start_side" not in second_inline_json

    issue_list_route.mock(
        return_value=httpx.Response(
            200,
            json=[
                {"id": 9001, "body": f"<!-- code-review-llm:marker:code-review-llm:summary:{repo}#5 -->\nold"}
            ],
        )
    )
    review_list_route.mock(
        return_value=httpx.Response(
            200,
            json=[
                {
                    "id": 9002,
                    "body": "<!-- code-review-llm:marker:code-review-llm:inline:fp-multi-1 -->\ncreated",
                },
                {
                    "id": 9003,
                    "body": "<!-- code-review-llm:marker:code-review-llm:inline:fp-single-1 -->\ncreated too",
                },
            ],
        )
    )
    summary_patch = respx.patch(f"https://api.github.com/repos/{repo}/issues/comments/9001").mock(
        return_value=httpx.Response(200, json={"id": 9001})
    )

    res2 = publisher.publish_report(saved, client, store=store, auto_publish_pr=True)
    assert summary_post.call_count == 1
    assert summary_patch.call_count == 1
    assert inline_post.call_count == 2
    assert res2.reconciled_count == 3
    assert res2.published_count == 0
    statuses = [
        r["publish_status"] for r in conn.execute("SELECT publish_status FROM PublicationRecord").fetchall()
    ]
    assert statuses == ["PUBLISHED", "PUBLISHED", "PUBLISHED"]
    conn.close()


@respx.mock
def test_cli_review_pr_end_to_end(tmp_path: Path) -> None:
    repo = "org/cli"
    base_sha = "1" * 40
    head_sha = "2" * 40
    respx.get(f"https://api.github.com/repos/{repo}/pulls/3").mock(
        return_value=httpx.Response(
            200,
            json={
                "number": 3,
                "title": "Add helper",
                "state": "open",
                "base": {"sha": base_sha, "ref": "main", "repo": {"full_name": repo}},
                "head": {"sha": head_sha, "ref": "feat/h", "repo": {"full_name": repo}},
            },
        )
    )
    respx.get(f"https://api.github.com/repos/{repo}/compare/{base_sha}...{head_sha}").mock(
        return_value=httpx.Response(200, json={"merge_base_commit": {"sha": base_sha}})
    )
    respx.get(f"https://api.github.com/repos/{repo}/pulls/3/files", params={"per_page": "100"}).mock(
        return_value=httpx.Response(
            200,
            json=[
                {
                    "filename": "mod.py",
                    "status": "added",
                    "additions": 2,
                    "deletions": 0,
                    "patch": "@@ -0,0 +1,2 @@\n+def f(items=[]):\n+    return items",
                }
            ],
        )
    )
    respx.get(f"https://api.github.com/repos/{repo}/contents/mod.py", params={"ref": head_sha}).mock(
        return_value=httpx.Response(
            200,
            json={"encoding": "base64", "content": _b64("def f(items=[]):\n    return items\n")},
        )
    )

    db_path = tmp_path / "pr.db"
    sarif_path = tmp_path / "pr.sarif"
    runner = CliRunner()
    res = runner.invoke(
        app,
        [
            "review-pr",
            repo,
            "3",
            "--mode",
            "A_STATIC",
            "--db",
            str(db_path),
            "--format",
            "sarif",
            "--output",
            str(sarif_path),
        ],
    )
    assert res.exit_code == 0
    assert sarif_path.exists()
    doc = json.loads(sarif_path.read_text(encoding="utf-8"))
    assert len(doc["runs"][0]["results"]) >= 1


@respx.mock
def test_github_ingest_and_cli_exclude_globs(tmp_path: Path) -> None:
    repo = "org/excl"
    base_sha = "1" * 40
    head_sha = "2" * 40
    respx.get(f"https://api.github.com/repos/{repo}/pulls/55").mock(
        return_value=httpx.Response(
            200,
            json={
                "number": 55,
                "title": "Exclude filter check",
                "state": "open",
                "base": {"sha": base_sha, "ref": "main", "repo": {"full_name": repo}},
                "head": {"sha": head_sha, "ref": "feat/excl", "repo": {"full_name": repo}},
            },
        )
    )
    respx.get(f"https://api.github.com/repos/{repo}/compare/{base_sha}...{head_sha}").mock(
        return_value=httpx.Response(200, json={"merge_base_commit": {"sha": base_sha}})
    )
    respx.get(f"https://api.github.com/repos/{repo}/pulls/55/files", params={"per_page": "100"}).mock(
        return_value=httpx.Response(
            200,
            json=[
                {
                    "filename": "generated/schema.py",
                    "status": "added",
                    "additions": 2,
                    "deletions": 0,
                    "patch": "@@ -0,0 +1,2 @@\n+def gen(x=[]):\n+    return x",
                },
                {
                    "filename": "vendor/big_nopatch.py",
                    "status": "modified",
                    "additions": 300,
                    "deletions": 100,
                },
                {
                    "filename": "Generated/KeepMe.py",
                    "status": "added",
                    "additions": 2,
                    "deletions": 0,
                    "patch": "@@ -0,0 +1,2 @@\n+def keep():\n+    return 1",
                },
            ],
        )
    )
    kept_route = respx.get(
        f"https://api.github.com/repos/{repo}/contents/Generated/KeepMe.py",
        params={"ref": head_sha},
    ).mock(
        return_value=httpx.Response(
            200,
            json={"encoding": "base64", "content": _b64("def keep():\n    return 1\n")},
        )
    )

    client = GitHubClient(GitHubConfig(token="tok-excl"))  # nosec B106
    pol = ReviewPolicy(exclude_globs=["generated/*", "vendor/*"])
    ingest, _meta = ingest_github_pr(repo, 55, client=client, policy=pol)
    assert kept_route.call_count == 1
    assert set(ingest.skipped_files) == {"generated/schema.py", "vendor/big_nopatch.py"}
    assert "Generated/KeepMe.py" in ingest.head_contents
    assert "generated/schema.py" not in ingest.head_contents
    by_path = {cf.display_path: cf for cf in ingest.snapshot.files}
    assert by_path["generated/schema.py"].patch_status == PatchStatus.OUT_OF_SCOPE
    assert by_path["vendor/big_nopatch.py"].patch_status == PatchStatus.OUT_OF_SCOPE

    db_path = tmp_path / "excl.db"
    runner = CliRunner()
    cli_res = runner.invoke(
        app,
        [
            "review-pr",
            repo,
            "55",
            "--mode",
            "A_STATIC",
            "--exclude",
            "generated/*",
            "--exclude",
            "vendor/*",
            "--db",
            str(db_path),
            "--json-out",
        ],
    )
    assert cli_res.exit_code == 0
    payload = json.loads(cli_res.stdout)
    assert payload["run_status"] == "COMPLETED"
    assert payload["is_full_coverage"] is True


@respx.mock
def test_github_ingest_fetches_unchanged_imported_context() -> None:
    base_sha = "1" * 40
    head_sha = "2" * 40
    mb_sha = "3" * 40
    repo = "org/cross"

    respx.get(f"https://api.github.com/repos/{repo}/pulls/5").mock(
        return_value=httpx.Response(
            200,
            json={
                "number": 5,
                "title": "Use helper",
                "state": "open",
                "base": {"sha": base_sha, "ref": "main", "repo": {"full_name": repo}},
                "head": {"sha": head_sha, "ref": "feat/use", "repo": {"full_name": repo}},
            },
        )
    )
    respx.get(f"https://api.github.com/repos/{repo}/compare/{base_sha}...{head_sha}").mock(
        return_value=httpx.Response(200, json={"merge_base_commit": {"sha": mb_sha}})
    )
    respx.get(f"https://api.github.com/repos/{repo}/pulls/5/files", params={"per_page": "100"}).mock(
        return_value=httpx.Response(
            200,
            json=[
                {
                    "filename": "svc.py",
                    "status": "modified",
                    "additions": 1,
                    "deletions": 1,
                    "patch": (
                        "@@ -1,3 +1,3 @@\n"
                        " from billing.rates import fee\n"
                        " def calc(x):\n"
                        "-    return fee(x)\n"
                        "+    return fee(x + 1)"
                    ),
                }
            ],
        )
    )
    respx.get(f"https://api.github.com/repos/{repo}/contents/svc.py", params={"ref": mb_sha}).mock(
        return_value=httpx.Response(
            200,
            json={
                "encoding": "base64",
                "content": _b64("from billing.rates import fee\ndef calc(x):\n    return fee(x)\n"),
            },
        )
    )
    respx.get(f"https://api.github.com/repos/{repo}/contents/svc.py", params={"ref": head_sha}).mock(
        return_value=httpx.Response(
            200,
            json={
                "encoding": "base64",
                "content": _b64("from billing.rates import fee\ndef calc(x):\n    return fee(x + 1)\n"),
            },
        )
    )
    respx.get(
        f"https://api.github.com/repos/{repo}/contents/billing/rates.py", params={"ref": head_sha}
    ).mock(
        return_value=httpx.Response(
            200,
            json={
                "encoding": "base64",
                "content": _b64("def fee(cents: int) -> int:\n    return cents + 5\n"),
            },
        )
    )
    respx.get(
        f"https://api.github.com/repos/{repo}/contents/billing/rates/__init__.py",
        params={"ref": head_sha},
    ).mock(return_value=httpx.Response(404))
    respx.get(
        f"https://api.github.com/repos/{repo}/contents/src/billing/rates.py",
        params={"ref": head_sha},
    ).mock(return_value=httpx.Response(404))
    respx.get(
        f"https://api.github.com/repos/{repo}/contents/src/billing/rates/__init__.py",
        params={"ref": head_sha},
    ).mock(return_value=httpx.Response(404))
    respx.get(
        f"https://api.github.com/repos/{repo}/contents/billing/rates/fee.py",
        params={"ref": head_sha},
    ).mock(return_value=httpx.Response(404))
    respx.get(
        f"https://api.github.com/repos/{repo}/contents/src/billing/rates/fee.py",
        params={"ref": head_sha},
    ).mock(return_value=httpx.Response(404))

    respx.get(
        f"https://api.github.com/repos/{repo}/contents/billing/rates/fee/__init__.py",
        params={"ref": head_sha},
    ).mock(return_value=httpx.Response(404))
    respx.get(
        f"https://api.github.com/repos/{repo}/contents/src/billing/rates/fee/__init__.py",
        params={"ref": head_sha},
    ).mock(return_value=httpx.Response(404))

    client = GitHubClient(GitHubConfig(token="tok-cross"))  # nosec B106
    ingest, _meta = ingest_github_pr(repo, 5, client=client)
    assert "billing/rates.py" in ingest.head_contents


def test_render_inline_comment_suggestion_eligibility() -> None:
    verified = ReviewFinding(
        issue_fingerprint="fp-sug-1",
        file_path="app.py",
        diff_side=DiffSide.RIGHT,
        start_line=4,
        end_line=4,
        hunk_index=1,
        category=Category.FUNCTIONAL,
        finding_kind=FindingKind.DEFECT,
        severity=Severity.HIGH,
        evidence_status=EvidenceStatus.GROUNDED,
        title="Mutable default",
        explanation="Shared across calls",
        code_evidence="def f(x=[]):",
        suggested_fix="def f(x=None):",
        fix_verification_status=FixVerificationStatus.VERIFIED,
        sources=[SourceType.AST_CUSTOM],
    )
    rendered_sug = render_inline_comment(verified, "m1")
    assert "```suggestion\ndef f(x=None):\n```" in rendered_sug

    unverified = verified.model_copy(update={"fix_verification_status": FixVerificationStatus.UNVERIFIED})
    assert "```python\ndef f(x=None):\n```" in render_inline_comment(unverified, "m2")

    left_side = verified.model_copy(update={"diff_side": DiffSide.LEFT})
    assert "```python\ndef f(x=None):\n```" in render_inline_comment(left_side, "m3")


@respx.mock
def test_github_publisher_atomic_review_and_422_fallback(tmp_path: Path) -> None:
    repo = "org/atomic"
    head_sha = "c" * 40
    client = GitHubClient(GitHubConfig(token="tok-atomic"))  # nosec B106
    publisher = GitHubPublisher()
    now = datetime(2026, 12, 14, 9, 0, tzinfo=UTC)

    snap = CodeSnapshot(
        repo_full_name=repo,
        input_source=InputSource.GITHUB_PR,
        base_commit_sha="a" * 40,
        head_commit_sha=head_sha,
        merge_base_sha="a" * 40,
        diff_hash="d" * 64,
        total_files=1,
        total_additions=2,
        total_deletions=1,
        pr_number=8,
        files=[ChangedFile(old_path="a.py", new_path="a.py", change_type=ChangeType.MODIFIED)],
    )
    fnd = ReviewFinding(
        issue_fingerprint="fp-atomic-1",
        file_path="a.py",
        diff_side=DiffSide.RIGHT,
        start_line=2,
        end_line=2,
        hunk_index=1,
        category=Category.FUNCTIONAL,
        finding_kind=FindingKind.DEFECT,
        severity=Severity.HIGH,
        evidence_status=EvidenceStatus.GROUNDED,
        title="Mutable default",
        explanation="Use None default",
        code_evidence="def f(x=[]):",
        suggested_fix="def f(x=None):",
        fix_verification_status=FixVerificationStatus.VERIFIED,
        sources=[SourceType.AST_CUSTOM],
    )
    req = ReviewRequest(repo_full_name=repo, execution_mode=ExecutionMode.A_STATIC)
    report = ReviewReport(
        idempotency_key="idem-atomic-1",
        snapshot=snap,
        execution_mode=ExecutionMode.A_STATIC,
        context_policy=ContextPolicy.NOT_APPLICABLE,
        run_status=RunStatus.COMPLETED,
        is_full_coverage=True,
        findings=[fnd],
        quality_assessments=[
            QualityAssessment(
                dimension_name=c,
                rubric_version="rubric-v1",
                assessment_status=AssessmentStatus.NO_ISSUES_OBSERVED,
                is_scope_complete=True,
                summary_rationale="ok",
            )
            for c in Category
        ],
        created_at=now,
    )
    conn = open_connection(tmp_path / "atomic.db")
    init_schema(conn)
    store = ReviewStore(conn)
    saved = save_review_run(store, req, report)

    respx.get(f"https://api.github.com/repos/{repo}/pulls/8").mock(
        return_value=httpx.Response(
            200,
            json={"number": 8, "head": {"sha": head_sha, "ref": "h"}, "base": {"ref": "main"}},
        )
    )
    issue_list = respx.get(f"https://api.github.com/repos/{repo}/issues/8/comments")
    issue_list.mock(return_value=httpx.Response(200, json=[]))
    review_list = respx.get(f"https://api.github.com/repos/{repo}/pulls/8/comments")
    review_list.mock(return_value=httpx.Response(200, json=[]))
    pulls_reviews_list = respx.get(f"https://api.github.com/repos/{repo}/pulls/8/reviews")
    pulls_reviews_list.mock(return_value=httpx.Response(200, json=[]))
    review_post = respx.post(f"https://api.github.com/repos/{repo}/pulls/8/reviews").mock(
        return_value=httpx.Response(200, json={"id": 777})
    )

    pub1 = publisher.publish_report(saved, client, store=store, auto_publish_pr=True, atomic_review=True)
    assert pub1.published_count == 2
    assert pub1.summary_comment_id == "777"
    sent_payload = json.loads(review_post.calls[0].request.content.decode("utf-8"))
    assert sent_payload["event"] == "COMMENT"
    assert len(sent_payload["comments"]) == 1
    assert "```suggestion" in sent_payload["comments"][0]["body"]
    assert "commit_id" not in sent_payload["comments"][0]

    pulls_reviews_list.mock(
        return_value=httpx.Response(
            200,
            json=[
                {"id": 777, "body": f"<!-- code-review-llm:marker:code-review-llm:summary:{repo}#8 -->\nold"}
            ],
        )
    )
    review_list.mock(
        return_value=httpx.Response(
            200,
            json=[
                {"id": 778, "body": "<!-- code-review-llm:marker:code-review-llm:inline:fp-atomic-1 -->\nold"}
            ],
        )
    )
    pub1_repeat = publisher.publish_report(
        saved, client, store=store, auto_publish_pr=True, atomic_review=True
    )
    assert review_post.call_count == 1
    assert pub1_repeat.reconciled_count == 2
    assert pub1_repeat.published_count == 0
    assert pub1_repeat.summary_comment_id == "777"

    respx.post(f"https://api.github.com/repos/{repo}/pulls/9/reviews").mock(
        return_value=httpx.Response(422, json={"message": "Unprocessable line"})
    )
    respx.get(f"https://api.github.com/repos/{repo}/pulls/9").mock(
        return_value=httpx.Response(
            200,
            json={"number": 9, "head": {"sha": head_sha, "ref": "h"}, "base": {"ref": "main"}},
        )
    )
    respx.get(f"https://api.github.com/repos/{repo}/issues/9/comments").mock(
        return_value=httpx.Response(
            200,
            json=[
                {
                    "id": 888,
                    "body": f"<!-- code-review-llm:marker:code-review-llm:summary:{repo}#9 -->\nprior",
                }
            ],
        )
    )
    respx.get(f"https://api.github.com/repos/{repo}/pulls/9/comments").mock(
        return_value=httpx.Response(200, json=[])
    )
    respx.get(f"https://api.github.com/repos/{repo}/pulls/9/reviews").mock(
        return_value=httpx.Response(200, json=[])
    )
    fb_summary_patch = respx.patch(f"https://api.github.com/repos/{repo}/issues/comments/888").mock(
        return_value=httpx.Response(200, json={"id": 888})
    )
    fb_inline = respx.post(f"https://api.github.com/repos/{repo}/pulls/9/comments").mock(
        return_value=httpx.Response(201, json={"id": 889})
    )
    saved_9 = save_review_run(
        store,
        req,
        report.model_copy(
            update={"idempotency_key": "idem-atomic-9", "snapshot": snap.model_copy(update={"pr_number": 9})}
        ),
    )
    pub_fb = publisher.publish_report(saved_9, client, store=store, auto_publish_pr=True, atomic_review=True)
    assert fb_summary_patch.call_count == 1
    assert fb_inline.call_count == 1
    assert pub_fb.reconciled_count == 1
    assert pub_fb.published_count == 1
    assert pub_fb.summary_comment_id == "888"
    assert any("422" in w for w in pub_fb.warnings)
    conn.close()
