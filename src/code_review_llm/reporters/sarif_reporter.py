from __future__ import annotations

import hashlib
import json
import re
from typing import Any

from code_review_llm.domain import (
    Category,
    ChangeType,
    DiffSide,
    ReviewFinding,
    ReviewReport,
    RunStatus,
    Severity,
)
from code_review_llm.reporters.json_reporter import sort_findings
from code_review_llm.reporters.redactor import redact_report

SARIF_SCHEMA = "https://json.schemastore.org/sarif-2.1.0.json"
_BRACKET_RULE_RE = re.compile(r"^\[([A-Za-z0-9_-]+)\]")
_SEVERITY_TO_LEVEL = {
    Severity.HIGH: "error",
    Severity.MEDIUM: "warning",
    Severity.LOW: "note",
}
_RULE_CWE_TAGS: dict[str, str] = {
    "AST01": "external/cwe/cwe-665",
    "AST02": "external/cwe/cwe-390",
    "AST03": "external/cwe/cwe-404",
    "AST04": "external/cwe/cwe-89",
    "AST05": "external/cwe/cwe-617",
    "AST06": "external/cwe/cwe-407",
    "B006": "external/cwe/cwe-665",
    "B102": "external/cwe/cwe-94",
    "B105": "external/cwe/cwe-798",
    "B106": "external/cwe/cwe-798",
    "B107": "external/cwe/cwe-798",
    "B110": "external/cwe/cwe-390",
    "B112": "external/cwe/cwe-390",
    "B301": "external/cwe/cwe-502",
    "B303": "external/cwe/cwe-327",
    "B304": "external/cwe/cwe-327",
    "B307": "external/cwe/cwe-94",
    "B310": "external/cwe/cwe-918",
    "B501": "external/cwe/cwe-295",
    "B506": "external/cwe/cwe-502",
    "B602": "external/cwe/cwe-78",
    "B605": "external/cwe/cwe-78",
    "B608": "external/cwe/cwe-89",
    "E722": "external/cwe/cwe-390",
    "S102": "external/cwe/cwe-94",
    "S105": "external/cwe/cwe-798",
    "S110": "external/cwe/cwe-390",
    "S301": "external/cwe/cwe-502",
    "S307": "external/cwe/cwe-94",
    "S310": "external/cwe/cwe-918",
    "S501": "external/cwe/cwe-295",
    "S506": "external/cwe/cwe-502",
    "S602": "external/cwe/cwe-78",
    "S608": "external/cwe/cwe-89",
    "SIM115": "external/cwe/cwe-404",
}


def _extract_rule_id(finding: ReviewFinding) -> str:
    match = _BRACKET_RULE_RE.match(finding.title.strip())
    if match:
        return match.group(1)
    return f"CRL-{finding.category.value}-{finding.finding_kind.value}"


def _norm_uri(file_path: str) -> str:
    uri = file_path.replace("\\", "/")
    if uri.startswith("./"):
        uri = uri[2:]
    return uri.lstrip("/")


def build_sarif_dict(
    report: ReviewReport,
    redact: bool = True,
    tool_version: str = "0.1.0",
) -> dict[str, Any]:
    target = redact_report(report) if redact else report
    findings = sort_findings(target.findings)

    rule_map: dict[str, dict[str, Any]] = {}
    rule_indices: dict[str, int] = {}
    rules_list: list[dict[str, Any]] = []
    results: list[dict[str, Any]] = []
    deleted_paths = {
        _norm_uri(cf.old_path)
        for cf in target.snapshot.files
        if cf.change_type == ChangeType.DELETED and cf.old_path
    }

    for fnd in findings:
        rule_id = _extract_rule_id(fnd)
        level = _SEVERITY_TO_LEVEL[fnd.severity]
        if rule_id not in rule_map:
            tags = [fnd.category.value.lower(), fnd.finding_kind.value.lower()]
            if fnd.category == Category.SECURITY:
                tags.append("security")
            cwe_tag = _RULE_CWE_TAGS.get(rule_id)
            if cwe_tag:
                tags.append(cwe_tag)
            short_desc = (
                f"Code Review LLM {fnd.category.value.title()} {fnd.finding_kind.value.title()}"
                if rule_id.startswith("CRL-")
                else fnd.title[:240]
            )
            rule_obj: dict[str, Any] = {
                "id": rule_id,
                "name": rule_id,
                "shortDescription": {"text": short_desc},
                "defaultConfiguration": {"level": level},
                "properties": {"tags": sorted(set(tags))},
            }
            rule_indices[rule_id] = len(rules_list)
            rule_map[rule_id] = rule_obj
            rules_list.append(rule_obj)

        uri = _norm_uri(fnd.file_path)
        line_seed = f"{uri}:{fnd.diff_side.value}:{fnd.start_line}:{fnd.code_evidence}"
        line_hash = hashlib.sha256(line_seed.encode("utf-8")).hexdigest()[:32]
        is_deleted_left = fnd.diff_side == DiffSide.LEFT and uri in deleted_paths
        phys_loc: dict[str, Any] = {
            "artifactLocation": {
                "uri": uri,
                "uriBaseId": "%SRCROOT%",
            }
        }
        if not is_deleted_left:
            phys_loc["region"] = {
                "startLine": fnd.start_line,
                "endLine": fnd.end_line,
                "snippet": {"text": fnd.code_evidence},
            }
        msg_text = f"{fnd.title}\n\n{fnd.explanation}"
        if is_deleted_left:
            msg_text += f"\n\n(deleted base lines L{fnd.start_line}-L{fnd.end_line})"
        results.append(
            {
                "ruleId": rule_id,
                "ruleIndex": rule_indices[rule_id],
                "level": level,
                "message": {"text": msg_text},
                "locations": [{"physicalLocation": phys_loc}],
                "partialFingerprints": {
                    "primaryLocationLineHash": line_hash,
                    "codeReviewLlmFingerprint/v1": fnd.issue_fingerprint,
                },
                "properties": {
                    "category": fnd.category.value,
                    "finding_kind": fnd.finding_kind.value,
                    "severity": fnd.severity.value,
                    "evidence_status": fnd.evidence_status.value,
                    "fix_verification_status": fnd.fix_verification_status.value,
                    "diff_side": fnd.diff_side.value,
                    "sources": [s.value for s in fnd.sources],
                },
            }
        )

    return {
        "$schema": SARIF_SCHEMA,
        "version": "2.1.0",
        "runs": [
            {
                "tool": {
                    "driver": {
                        "name": "code-review-llm",
                        "version": tool_version,
                        "informationUri": "https://github.com/ngovanduong-dev/code-review-llm",
                        "rules": rules_list,
                    }
                },
                "originalUriBaseIds": {"%SRCROOT%": {"uri": "file:///"}},
                "invocations": [
                    {
                        "executionSuccessful": target.run_status != RunStatus.FAILED,
                        "properties": {
                            "runStatus": target.run_status.value,
                            "executionMode": target.execution_mode.value,
                            "contextPolicy": target.context_policy.value,
                            "isFullCoverage": target.is_full_coverage,
                        },
                    }
                ],
                "results": results,
            }
        ],
    }


def render_sarif_report(
    report: ReviewReport,
    redact: bool = True,
    tool_version: str = "0.1.0",
    indent: int | None = 2,
) -> str:
    doc = build_sarif_dict(report, redact=redact, tool_version=tool_version)
    return json.dumps(doc, indent=indent, ensure_ascii=False)
