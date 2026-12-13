import json
import subprocess
from datetime import UTC, datetime
from pathlib import Path

from typer.testing import CliRunner

from code_review_llm.cli.main import app
from code_review_llm.db import open_connection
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
    QualityAssessment,
    ReviewFinding,
    ReviewReport,
    RunStatus,
    Severity,
    SourceType,
)
from code_review_llm.reporters import (
    build_sarif_dict,
    render_inline_comment,
    render_json_report,
    render_markdown_report,
)


def _sample_report() -> ReviewReport:
    now = datetime(2026, 11, 22, 10, 0, tzinfo=UTC)
    snap = CodeSnapshot(
        repo_full_name="org/demo",
        input_source=InputSource.LOCAL_CLI,
        base_commit_sha="a" * 40,
        head_commit_sha="b" * 40,
        merge_base_sha="a" * 40,
        diff_hash="c" * 64,
        total_files=1,
        total_additions=4,
        total_deletions=1,
        files=[
            ChangedFile(
                old_path="z_mod.py",
                new_path="z_mod.py",
                change_type=ChangeType.MODIFIED,
                patch_status=PatchStatus.HAS_PATCH,
            )
        ],
    )
    findings = [
        ReviewFinding(
            issue_fingerprint="fp-z-20",
            file_path="z_mod.py",
            diff_side=DiffSide.RIGHT,
            start_line=20,
            end_line=20,
            hunk_index=1,
            category=Category.FUNCTIONAL,
            finding_kind=FindingKind.DEFECT,
            severity=Severity.LOW,
            evidence_status=EvidenceStatus.GROUNDED,
            title="[F841] Unused variable",
            explanation="Local variable assigned but never used.",
            code_evidence="tmp = 123",
            fix_verification_status=FixVerificationStatus.NOT_APPLICABLE,
            sources=[SourceType.RUFF],
        ),
        ReviewFinding(
            issue_fingerprint="fp-a-10",
            file_path="a_sec.py",
            diff_side=DiffSide.RIGHT,
            start_line=10,
            end_line=12,
            hunk_index=1,
            category=Category.SECURITY,
            finding_kind=FindingKind.DEFECT,
            severity=Severity.HIGH,
            evidence_status=EvidenceStatus.GROUNDED,
            title="[AST04] SQL injection via string formatting",
            explanation="User parameter formatted directly into execute().",
            code_evidence='cur.execute(f"SELECT * FROM t WHERE id={uid}")',
            suggested_fix='cur.execute("SELECT * FROM t WHERE id = ?", (uid,))',
            fix_verification_status=FixVerificationStatus.VERIFIED,
            sources=[SourceType.AST_CUSTOM, SourceType.BANDIT, SourceType.LLM],
        ),
    ]
    qas = [
        QualityAssessment(
            dimension_name=cat,
            rubric_version="rubric-v1",
            assessment_status=(
                AssessmentStatus.ISSUES_FOUND
                if cat in (Category.SECURITY, Category.FUNCTIONAL)
                else AssessmentStatus.NO_ISSUES_OBSERVED
            ),
            is_scope_complete=True,
            summary_rationale="Verified diff slice",
        )
        for cat in Category
    ]
    return ReviewReport(
        run_id=7,
        idempotency_key="idem-rep-1",
        snapshot=snap,
        execution_mode=ExecutionMode.D_HYBRID,
        context_policy=ContextPolicy.DIFF_AST_INTENT,
        run_status=RunStatus.COMPLETED,
        is_full_coverage=True,
        findings=findings,
        quality_assessments=qas,
        created_at=now,
        started_at=now,
        finished_at=now,
    )


def test_json_markdown_and_sarif_reporters_determinism_and_schema() -> None:
    report = _sample_report()

    j1 = render_json_report(report)
    j2 = render_json_report(report)
    assert j1 == j2
    j_data = json.loads(j1)
    assert [f["file_path"] for f in j_data["findings"]] == ["a_sec.py", "z_mod.py"]

    md = render_markdown_report(report, marker_key="code-review-llm:summary:org/demo#1")
    assert "<!-- code-review-llm:marker:code-review-llm:summary:org/demo#1 -->" in md
    assert "Quality Rubric (5 Dimensions)" in md
    assert "| `SECURITY` | `ISSUES_FOUND` | `True` |" in md
    assert md.index("a_sec.py") < md.index("z_mod.py")

    inline = render_inline_comment(
        report.findings[1],
        marker_key="code-review-llm:inline:fp-a-10",
    )
    assert "<!-- code-review-llm:marker:code-review-llm:inline:fp-a-10 -->" in inline
    assert "Suggested fix:" in inline
    assert "VERIFIED" in inline

    sarif = build_sarif_dict(report)
    assert sarif["version"] == "2.1.0"
    run = sarif["runs"][0]
    assert run["tool"]["driver"]["name"] == "code-review-llm"
    assert run["originalUriBaseIds"]["%SRCROOT%"]["uri"] == "file:///"
    driver_rules = {r["id"]: r for r in run["tool"]["driver"]["rules"]}
    assert set(driver_rules) == {"AST04", "F841"}
    assert "external/cwe/cwe-89" in driver_rules["AST04"]["properties"]["tags"]
    assert run["invocations"][0]["executionSuccessful"] is True
    assert len(run["results"]) == 2
    first = run["results"][0]
    assert first["ruleId"] == "AST04"
    assert first["level"] == "error"
    loc = first["locations"][0]["physicalLocation"]
    assert loc["artifactLocation"] == {"uri": "a_sec.py", "uriBaseId": "%SRCROOT%"}
    assert loc["region"]["startLine"] == 10
    assert loc["region"]["endLine"] == 12
    assert "primaryLocationLineHash" in first["partialFingerprints"]
    assert first["partialFingerprints"]["codeReviewLlmFingerprint/v1"] == "fp-a-10"


def test_cli_review_formats_md_and_sarif_register_artifacts(tmp_path: Path) -> None:
    repo = tmp_path / "r"
    repo.mkdir()
    subprocess.run(["git", "init"], cwd=repo, check=True, capture_output=True)
    subprocess.run(["git", "config", "user.name", "T"], cwd=repo, check=True, capture_output=True)
    subprocess.run(
        ["git", "config", "user.email", "t@example.com"], cwd=repo, check=True, capture_output=True
    )
    (repo / "app.py").write_text("def ok():\n    return 1\n", encoding="utf-8")
    subprocess.run(["git", "add", "."], cwd=repo, check=True, capture_output=True)
    subprocess.run(["git", "commit", "-m", "init"], cwd=repo, check=True, capture_output=True)
    (repo / "app.py").write_text("def bad(x=[]):\n    return x\n", encoding="utf-8")
    subprocess.run(["git", "add", "."], cwd=repo, check=True, capture_output=True)
    subprocess.run(["git", "commit", "-m", "bug"], cwd=repo, check=True, capture_output=True)

    db_path = tmp_path / "cli.db"
    md_out = tmp_path / "out" / "review.md"
    sarif_out = tmp_path / "out" / "review.sarif"
    runner = CliRunner()

    r_md = runner.invoke(
        app,
        [
            "review",
            str(repo),
            "--mode",
            "A_STATIC",
            "--db",
            str(db_path),
            "--format",
            "md",
            "--output",
            str(md_out),
        ],
    )
    assert r_md.exit_code == 0
    assert md_out.exists()
    assert "Quality Rubric (5 Dimensions)" in md_out.read_text(encoding="utf-8")

    r_sarif = runner.invoke(
        app,
        [
            "review",
            str(repo),
            "--mode",
            "A_STATIC",
            "--db",
            str(db_path),
            "--format",
            "sarif",
            "--output",
            str(sarif_out),
        ],
    )
    assert r_sarif.exit_code == 0
    sarif_doc = json.loads(sarif_out.read_text(encoding="utf-8"))
    assert sarif_doc["version"] == "2.1.0"
    assert len(sarif_doc["runs"][0]["results"]) >= 1

    conn = open_connection(db_path)
    rows = conn.execute("SELECT artifact_type FROM StorageArtifact ORDER BY artifact_id").fetchall()
    conn.close()
    assert [r["artifact_type"] for r in rows] == ["REPORT_MD", "REPORT_SARIF"]


def test_sarif_generic_rule_description_and_deleted_left_safety() -> None:
    now = datetime(2026, 12, 1, 10, 0, tzinfo=UTC)
    snap = CodeSnapshot(
        repo_full_name="org/sarif",
        input_source=InputSource.LOCAL_CLI,
        base_commit_sha="a" * 40,
        head_commit_sha="b" * 40,
        merge_base_sha="a" * 40,
        diff_hash="c" * 64,
        total_files=1,
        total_additions=0,
        total_deletions=3,
        files=[
            ChangedFile(
                old_path="removed.py",
                new_path=None,
                change_type=ChangeType.DELETED,
                patch_status=PatchStatus.HAS_PATCH,
            )
        ],
    )
    fnd = ReviewFinding(
        issue_fingerprint="fp-del-1",
        file_path="removed.py",
        diff_side=DiffSide.LEFT,
        start_line=2,
        end_line=4,
        hunk_index=1,
        category=Category.FUNCTIONAL,
        finding_kind=FindingKind.DEFECT,
        severity=Severity.MEDIUM,
        evidence_status=EvidenceStatus.GROUNDED,
        title="Specific finding title should not leak into rule shortDescription",
        explanation="Deleted logic left caller broken",
        code_evidence="def gone(): pass",
        sources=[SourceType.LLM],
    )
    rep = ReviewReport(
        idempotency_key="idem-sarif-del",
        snapshot=snap,
        execution_mode=ExecutionMode.B_LLM,
        context_policy=ContextPolicy.DIFF_ONLY,
        run_status=RunStatus.COMPLETED,
        is_full_coverage=True,
        findings=[fnd],
        created_at=now,
    )
    sarif = build_sarif_dict(rep)
    rule = sarif["runs"][0]["tool"]["driver"]["rules"][0]
    assert rule["id"] == "CRL-FUNCTIONAL-DEFECT"
    assert "Specific finding title" not in rule["shortDescription"]["text"]
    res_obj = sarif["runs"][0]["results"][0]
    assert "region" not in res_obj["locations"][0]["physicalLocation"]
    assert "deleted base lines L2-L4" in res_obj["message"]["text"]
