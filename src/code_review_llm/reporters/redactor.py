from __future__ import annotations

import re
from typing import Any

from code_review_llm.domain import (
    ChangedFile,
    DiffHunk,
    FindingCandidate,
    ReviewFinding,
    ReviewReport,
)

_PEM_RE = re.compile(r"-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----[\s\S]*?-----END [A-Z0-9 ]*PRIVATE KEY-----")
_KNOWN_TOKEN_RE = re.compile(
    r"\b(?:"
    r"gh[pousr]_[A-Za-z0-9_]{20,}"
    r"|github_pat_[A-Za-z0-9_]{20,}"
    r"|AKIA[0-9A-Z]{16}"
    r"|AIza[0-9A-Za-z_-]{20,}"
    r"|gsk_[A-Za-z0-9_]{20,}"
    r"|xox[baprs]-[A-Za-z0-9-]{10,}"
    r"|sk-(?:or-v1-|proj-)?[A-Za-z0-9_-]{16,}"
    r"|AQ\.[0-9A-Za-z_-]{20,}"
    r"|glpat-[A-Za-z0-9_-]{20,}"
    r")\b"
)
_JWT_RE = re.compile(
    r"(?<![A-Za-z0-9_.-])eyJ[A-Za-z0-9_-]{10,}\.eyJ[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,}(?![A-Za-z0-9_.-])"
)
_AUTH_HEADER_RE = re.compile(
    r"(Authorization\s*:\s*(?:Bearer|Basic|Token)\s+)(?!\[REDACTED\])([^\s\"'`<>]+)",
    re.IGNORECASE,
)
_BEARER_RE = re.compile(
    r"\b(Bearer\s+)(?!\[REDACTED\])([A-Za-z0-9._~+/=-]{12,})",
    re.IGNORECASE,
)
_ASSIGN_SECRET_RE = re.compile(
    r"(?i)((?:password|passwd|api_key|apikey|secret_key|access_token|private_key|client_secret|"
    r"auth_token|webhook_secret)\s*[:=]\s*['\"]?)(?!\[REDACTED\])([^\s'\",;}{]{6,})(['\"]?)"
)


def redact_text(text: str) -> str:
    if not text:
        return text
    cleaned = _PEM_RE.sub("[REDACTED_PRIVATE_KEY]", text)
    cleaned = _KNOWN_TOKEN_RE.sub("[REDACTED]", cleaned)
    cleaned = _JWT_RE.sub("[REDACTED]", cleaned)
    cleaned = _AUTH_HEADER_RE.sub(r"\1[REDACTED]", cleaned)
    cleaned = _BEARER_RE.sub(r"\1[REDACTED]", cleaned)
    return _ASSIGN_SECRET_RE.sub(r"\1[REDACTED]\3", cleaned)


def _redact_finding(finding: ReviewFinding) -> ReviewFinding:
    return finding.model_copy(
        update={
            "title": redact_text(finding.title),
            "explanation": redact_text(finding.explanation),
            "code_evidence": redact_text(finding.code_evidence),
            "suggested_fix": redact_text(finding.suggested_fix)
            if finding.suggested_fix is not None
            else None,
        }
    )


def _redact_candidate(cand: FindingCandidate) -> FindingCandidate:
    return cand.model_copy(
        update={
            "title": redact_text(cand.title),
            "raw_message": redact_text(cand.raw_message),
            "code_evidence": redact_text(cand.code_evidence),
            "filter_reason": redact_text(cand.filter_reason) if cand.filter_reason is not None else None,
            "suggested_fix": redact_text(cand.suggested_fix) if cand.suggested_fix is not None else None,
        }
    )


def _redact_hunk(hunk: DiffHunk) -> DiffHunk:
    return hunk.model_copy(
        update={
            "patch_content": redact_text(hunk.patch_content) if hunk.patch_content is not None else None,
            "ast_context_snippet": (
                redact_text(hunk.ast_context_snippet) if hunk.ast_context_snippet is not None else None
            ),
        }
    )


def _redact_changed_file(cf: ChangedFile) -> ChangedFile:
    return cf.model_copy(update={"hunks": [_redact_hunk(h) for h in cf.hunks]})


def redact_report(report: ReviewReport) -> ReviewReport:
    snap = report.snapshot.model_copy(
        update={
            "pr_title": redact_text(report.snapshot.pr_title)
            if report.snapshot.pr_title is not None
            else None,
            "pr_description": (
                redact_text(report.snapshot.pr_description)
                if report.snapshot.pr_description is not None
                else None
            ),
            "files": [_redact_changed_file(cf) for cf in report.snapshot.files],
        }
    )
    return report.model_copy(
        update={
            "snapshot": snap,
            "findings": [_redact_finding(f) for f in report.findings],
            "candidates": [_redact_candidate(c) for c in report.candidates],
            "warnings": [redact_text(w) for w in report.warnings],
            "termination_reason": (
                redact_text(report.termination_reason) if report.termination_reason is not None else None
            ),
        }
    )


def redact_run_detail_dict(detail: dict[str, Any]) -> dict[str, Any]:
    out = dict(detail)
    for key in ("termination_reason", "pr_title", "pr_description"):
        if out.get(key) is not None:
            out[key] = redact_text(str(out[key]))

    clean_findings: list[dict[str, Any]] = []
    for f in out.get("findings", []):
        fc = dict(f)
        for fkey in ("title", "explanation", "code_evidence", "suggested_fix"):
            if fc.get(fkey) is not None:
                fc[fkey] = redact_text(str(fc[fkey]))
        if fc.get("feedbacks"):
            clean_fbs: list[dict[str, Any]] = []
            for fb in fc["feedbacks"]:
                fbc = dict(fb)
                if fbc.get("reason_note") is not None:
                    fbc["reason_note"] = redact_text(str(fbc["reason_note"]))
                clean_fbs.append(fbc)
            fc["feedbacks"] = clean_fbs
        clean_findings.append(fc)
    out["findings"] = clean_findings

    clean_candidates: list[dict[str, Any]] = []
    for c in out.get("candidates", []):
        cc = dict(c)
        if cc.get("raw_message") is not None:
            cc["raw_message"] = redact_text(str(cc["raw_message"]))
        if cc.get("filter_reason") is not None:
            cc["filter_reason"] = redact_text(str(cc["filter_reason"]))
        clean_candidates.append(cc)
    out["candidates"] = clean_candidates
    return out
