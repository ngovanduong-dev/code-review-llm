from __future__ import annotations

import re

from code_review_llm.domain import DiffSide, FixVerificationStatus, ReviewFinding, ReviewReport
from code_review_llm.reporters.json_reporter import sort_findings
from code_review_llm.reporters.redactor import redact_report, redact_text

_HTML_OPEN_COMMENT_RE = re.compile(r"<!--")
_HTML_CLOSE_COMMENT_RE = re.compile(r"-->")
_HTML_TAG_RE = re.compile(r"<(/?[a-zA-Z][a-zA-Z0-9:-]*(?:\s[^<>]*)?/?)>")
_UNSAFE_LINK_RE = re.compile(r"\]\(\s*(?:javascript|vbscript|data)\s*:([^)]*)\)", re.IGNORECASE)
_MARKER_SPOOF_RE = re.compile(r"<!--\s*code-review-llm:", re.IGNORECASE)
_BACKTICK_RUN_RE = re.compile(r"`+")


def escape_markdown_text(text: str) -> str:
    cleaned = _HTML_OPEN_COMMENT_RE.sub("&lt;!--", text)
    cleaned = _HTML_CLOSE_COMMENT_RE.sub("--&gt;", cleaned)
    cleaned = _HTML_TAG_RE.sub(r"&lt;\1&gt;", cleaned)
    return _UNSAFE_LINK_RE.sub(r"](blocked:\1)", cleaned)


def safe_code_fence(code: str, lang: str = "python") -> str:
    sanitized = _MARKER_SPOOF_RE.sub("&lt;!-- code-review-llm:", code)
    max_run = max((len(m.group(0)) for m in _BACKTICK_RUN_RE.finditer(sanitized)), default=0)
    fence = "`" * max(3, max_run + 1)
    body = sanitized.rstrip("\n")
    return f"{fence}{lang}\n{body}\n{fence}"


def _format_marker(marker_key: str) -> str:
    clean_key = marker_key.replace("\n", " ").replace("\r", " ").replace("-->", "")
    return f"<!-- code-review-llm:marker:{clean_key} -->"


def _is_github_suggestion_eligible(finding: ReviewFinding) -> bool:
    return (
        finding.fix_verification_status == FixVerificationStatus.VERIFIED
        and finding.diff_side == DiffSide.RIGHT
        and finding.hunk_index is not None
        and bool(finding.suggested_fix and finding.suggested_fix.strip())
    )


def render_inline_comment(
    finding: ReviewFinding,
    marker_key: str,
    redact: bool = True,
) -> str:
    title = redact_text(finding.title) if redact else finding.title
    explanation = redact_text(finding.explanation) if redact else finding.explanation
    fix_text = (
        redact_text(finding.suggested_fix)
        if (redact and finding.suggested_fix is not None)
        else finding.suggested_fix
    )
    sources = ", ".join(s.value for s in finding.sources)
    lines = [
        _format_marker(marker_key),
        f"**[{finding.severity.value}] [{finding.category.value}]** {escape_markdown_text(title)}",
        "",
        (
            f"- Kind: `{finding.finding_kind.value}` | Evidence: `{finding.evidence_status.value}` "
            f"| Fix check: `{finding.fix_verification_status.value}` | Sources: `{sources}`"
        ),
        "",
        escape_markdown_text(explanation),
    ]
    if fix_text and fix_text.strip():
        fence_lang = "suggestion" if _is_github_suggestion_eligible(finding) else "python"
        lines.extend(["", "Suggested fix:", safe_code_fence(fix_text, lang=fence_lang)])
    return "\n".join(lines)


def render_markdown_report(
    report: ReviewReport,
    redact: bool = True,
    marker_key: str | None = None,
) -> str:
    target = redact_report(report) if redact else report
    findings = sort_findings(target.findings)
    lines: list[str] = []
    if marker_key:
        lines.append(_format_marker(marker_key))

    base_short = target.snapshot.base_commit_sha[:12]
    head_short = target.snapshot.head_commit_sha[:12]
    lines.extend(
        [
            "## code-review-llm Review Report",
            "",
            "| Field | Value |",
            "| --- | --- |",
            f"| Repository | `{escape_markdown_text(target.snapshot.repo_full_name)}` |",
            f"| Commit Range | `{base_short}..{head_short}` |",
            f"| Execution Mode | `{target.execution_mode.value}` (`{target.context_policy.value}`) |",
            f"| Run Status | `{target.run_status.value}` (full coverage: `{target.is_full_coverage}`) |",
            f"| Findings | `{len(findings)}` |",
            "",
            "### Quality Rubric (5 Dimensions)",
            "",
            "| Dimension | Status | Scope Complete | Rationale |",
            "| --- | --- | --- | --- |",
        ]
    )

    for qa in target.quality_assessments:
        rat = escape_markdown_text(qa.summary_rationale).replace("\n", " ").replace("|", "\\|")
        lines.append(
            f"| `{qa.dimension_name.value}` | `{qa.assessment_status.value}` "
            f"| `{qa.is_scope_complete}` | {rat} |"
        )

    lines.extend(["", "### Findings", ""])
    if not findings:
        lines.append("No findings reported.")
    else:
        for idx, fnd in enumerate(findings, start=1):
            sources = ", ".join(s.value for s in fnd.sources)
            safe_path = escape_markdown_text(fnd.file_path)
            loc = f"`{safe_path}` (`{fnd.diff_side.value}` L{fnd.start_line}-L{fnd.end_line})"
            lines.extend(
                [
                    f"#### {idx}. [{fnd.severity.value}] {escape_markdown_text(fnd.title)}",
                    "",
                    (
                        f"- Location: {loc}\n"
                        f"- Classification: `{fnd.category.value}` / `{fnd.finding_kind.value}` "
                        f"| Evidence: `{fnd.evidence_status.value}` "
                        f"| Fix verification: `{fnd.fix_verification_status.value}` "
                        f"| Sources: `{sources}`"
                    ),
                    "",
                    escape_markdown_text(fnd.explanation),
                    "",
                    safe_code_fence(fnd.code_evidence, lang="python"),
                ]
            )
            if fnd.suggested_fix and fnd.suggested_fix.strip():
                lines.extend(["", "Suggested fix:", "", safe_code_fence(fnd.suggested_fix, lang="python")])
            lines.append("")

    if target.omitted_files or target.warnings:
        lines.extend(["### Coverage Notes & Warnings", ""])
        for path in target.omitted_files:
            lines.append(f"- Omitted file: `{escape_markdown_text(path)}`")
        for warn in target.warnings:
            lines.append(f"- {escape_markdown_text(warn)}")

    return "\n".join(lines).rstrip() + "\n"
