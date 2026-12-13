from __future__ import annotations

import hashlib
import json
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import TYPE_CHECKING

from code_review_llm.domain import ArtifactType, ReviewFinding, ReviewReport
from code_review_llm.reporters.redactor import redact_report

if TYPE_CHECKING:
    from code_review_llm.db import ReviewStore


def sort_findings(findings: list[ReviewFinding]) -> list[ReviewFinding]:
    return sorted(
        findings,
        key=lambda f: (f.file_path, f.start_line, f.end_line, f.issue_fingerprint),
    )


def render_json_report(
    report: ReviewReport,
    redact: bool = True,
    indent: int | None = 2,
) -> str:
    target = redact_report(report) if redact else report
    sorted_rep = target.model_copy(update={"findings": sort_findings(target.findings)})
    payload = sorted_rep.model_dump(mode="json")
    return json.dumps(payload, indent=indent, sort_keys=True, ensure_ascii=False)


def write_report_file(
    content: str,
    out_path: Path,
    artifact_type: ArtifactType,
    store: ReviewStore | None = None,
    run_id: int | None = None,
    snapshot_id: int | None = None,
    retention_days: int = 30,
) -> tuple[Path, str]:
    out_path.parent.mkdir(parents=True, exist_ok=True)
    raw = content.encode("utf-8")
    out_path.write_bytes(raw)
    sha = hashlib.sha256(raw).hexdigest()
    if store is not None and (run_id is not None or snapshot_id is not None):
        store.register_artifact(
            artifact_type=artifact_type.value,
            storage_uri=str(out_path.resolve()),
            content_sha256=sha,
            size_bytes=len(raw),
            expires_at=datetime.now(UTC) + timedelta(days=retention_days),
            snapshot_id=snapshot_id,
            run_id=run_id,
        )
    return out_path, sha
