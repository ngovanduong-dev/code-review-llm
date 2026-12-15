from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any

import httpx

from code_review_llm.domain import CommentScope, PublishStatus, ReviewFinding, ReviewReport
from code_review_llm.ingest.github import GitHubAPIError, GitHubClient
from code_review_llm.reporters.json_reporter import sort_findings
from code_review_llm.reporters.markdown_reporter import render_inline_comment, render_markdown_report

if TYPE_CHECKING:
    from code_review_llm.db import ReviewStore

_MARKER_EXTRACT_RE = re.compile(r"^<!-- code-review-llm:marker:([^\s>]+) -->", re.MULTILINE)


@dataclass
class PublishResult:
    summary_comment_id: str | None = None
    published_count: int = 0
    reconciled_count: int = 0
    skipped_count: int = 0
    failed_count: int = 0
    needs_reconciliation_count: int = 0
    stale: bool = False
    warnings: list[str] = field(default_factory=list)


def _index_markers(comments: list[dict[str, Any]]) -> dict[str, str]:
    found: dict[str, str] = {}
    for item in comments:
        body = str(item.get("body") or "")
        cid = item.get("id")
        if cid is None:
            continue
        match = _MARKER_EXTRACT_RE.search(body)
        if match:
            found[match.group(1)] = str(cid)
    return found


def _lookup_finding_ids(store: ReviewStore, run_id: int) -> dict[str, int]:
    rows = store.conn.execute(
        "SELECT finding_id, issue_fingerprint FROM ReviewFinding WHERE run_id = ?",
        (run_id,),
    ).fetchall()
    return {str(r["issue_fingerprint"]): int(r["finding_id"]) for r in rows}


def _existing_retry_count(store: ReviewStore, run_id: int, finding_id: int | None) -> int:
    if finding_id is None:
        row = store.conn.execute(
            "SELECT retry_count FROM PublicationRecord WHERE run_id = ? AND finding_id IS NULL",
            (run_id,),
        ).fetchone()
    else:
        row = store.conn.execute(
            "SELECT retry_count FROM PublicationRecord WHERE run_id = ? AND finding_id = ?",
            (run_id, finding_id),
        ).fetchone()
    return int(row["retry_count"]) if row is not None else 0


def _build_inline_payload(
    fnd: ReviewFinding,
    inline_marker: str,
    commit_id: str | None = None,
) -> dict[str, Any]:
    payload: dict[str, Any] = {
        "body": render_inline_comment(fnd, marker_key=inline_marker, redact=True),
        "path": fnd.file_path,
        "line": fnd.end_line,
        "side": fnd.diff_side.value,
    }
    if commit_id is not None:
        payload["commit_id"] = commit_id
    if fnd.start_line < fnd.end_line:
        payload["start_line"] = fnd.start_line
        payload["start_side"] = fnd.diff_side.value
    return payload


class GitHubPublisher:
    def publish_report(
        self,
        report: ReviewReport,
        client: GitHubClient,
        store: ReviewStore | None = None,
        auto_publish_pr: bool = False,
        dry_run: bool = False,
        atomic_review: bool = False,
    ) -> PublishResult:
        pr_number = report.snapshot.pr_number
        repo_full_name = report.snapshot.repo_full_name
        if pr_number is None:
            return PublishResult(warnings=["Cannot publish report without snapshot.pr_number"])
        if not auto_publish_pr or dry_run:
            return PublishResult(
                skipped_count=1 + len(report.findings),
                warnings=["Publishing skipped because auto_publish_pr=False or dry_run=True"],
            )

        fnd_id_map = (
            _lookup_finding_ids(store, report.run_id)
            if (store is not None and report.run_id is not None)
            else {}
        )

        def record_pub(
            finding_id: int | None,
            scope: CommentScope,
            marker_key: str,
            status: PublishStatus,
            external_id: str | None = None,
            retry_inc: int = 0,
            detail: str | None = None,
        ) -> None:
            if store is None or report.run_id is None:
                return
            if scope == CommentScope.INLINE_COMMENT and finding_id is None:
                return
            retries = _existing_retry_count(store, report.run_id, finding_id) + retry_inc
            store.upsert_publication(
                run_id=report.run_id,
                finding_id=finding_id,
                comment_scope=scope.value,
                marker_key=marker_key,
                target_commit_sha=report.snapshot.head_commit_sha,
                publish_status=status,
                external_comment_id=external_id,
                retry_count=retries,
                status_detail=detail[:500] if detail else None,
            )

        try:
            pr_data = client.get_pull_request(repo_full_name, pr_number)
        except (GitHubAPIError, httpx.HTTPError) as exc:
            return PublishResult(
                failed_count=1,
                warnings=[f"Unable to verify live PR head SHA: {exc}"],
            )

        live_head = str((pr_data.get("head") or {}).get("sha") or "")
        summary_marker = f"code-review-llm:summary:{repo_full_name}#{pr_number}"
        if live_head and live_head != report.snapshot.head_commit_sha:
            if store is not None:
                rid = store.ensure_repo(repo_full_name, platform="GITHUB")
                base_obj = pr_data.get("base") or {}
                head_obj = pr_data.get("head") or {}
                store.upsert_pull_request(
                    repo_id=rid,
                    pr_number=pr_number,
                    title=str(pr_data.get("title") or report.snapshot.pr_title or f"PR #{pr_number}"),
                    source_branch=str(head_obj.get("ref") or "head"),
                    target_branch=str(base_obj.get("ref") or "main"),
                    current_head_sha=live_head,
                )
            stale_msg = (
                f"Skipped stale publish: snapshot head {report.snapshot.head_commit_sha[:12]} "
                f"!= live head {live_head[:12]}"
            )
            record_pub(
                None,
                CommentScope.PR_SUMMARY,
                summary_marker,
                PublishStatus.SKIPPED_STALE,
                detail=stale_msg,
            )
            skipped = 1
            for fnd in report.findings:
                skipped += 1
                record_pub(
                    fnd_id_map.get(fnd.issue_fingerprint),
                    CommentScope.INLINE_COMMENT,
                    f"code-review-llm:inline:{fnd.issue_fingerprint}",
                    PublishStatus.SKIPPED_STALE,
                    detail=stale_msg,
                )
            return PublishResult(stale=True, skipped_count=skipped, warnings=[stale_msg])

        try:
            summary_markers = _index_markers(client.list_issue_comments(repo_full_name, pr_number))
            inline_markers = _index_markers(client.list_review_comments(repo_full_name, pr_number))
            pull_review_markers = (
                _index_markers(client.list_pull_reviews(repo_full_name, pr_number)) if atomic_review else {}
            )
        except (GitHubAPIError, httpx.HTTPError) as exc:
            return PublishResult(
                needs_reconciliation_count=1,
                warnings=[f"Failed to list existing PR comments for reconciliation: {exc}"],
            )

        result = PublishResult()
        summary_body = render_markdown_report(report, redact=True, marker_key=summary_marker)
        summary_handled = False

        if atomic_review:
            pending_inline: list[tuple[ReviewFinding, int | None, str, dict[str, Any]]] = []
            for fnd in sort_findings(report.findings):
                fid = fnd_id_map.get(fnd.issue_fingerprint)
                inline_marker = f"code-review-llm:inline:{fnd.issue_fingerprint}"
                if fnd.hunk_index is None:
                    result.skipped_count += 1
                    continue
                if inline_marker in inline_markers:
                    ext_id = inline_markers[inline_marker]
                    record_pub(
                        fid,
                        CommentScope.INLINE_COMMENT,
                        inline_marker,
                        PublishStatus.PUBLISHED,
                        ext_id,
                        detail="Reconciled from existing GitHub review comment",
                    )
                    result.reconciled_count += 1
                    continue
                pending_inline.append((fnd, fid, inline_marker, _build_inline_payload(fnd, inline_marker)))

            has_issue_summary = summary_marker in summary_markers
            has_review_summary = summary_marker in pull_review_markers
            has_summary = has_issue_summary or has_review_summary
            if has_issue_summary:
                try:
                    cid = summary_markers[summary_marker]
                    upd = client.update_issue_comment(repo_full_name, cid, summary_body)
                    ext_id = str(upd.get("id") or cid)
                    record_pub(None, CommentScope.PR_SUMMARY, summary_marker, PublishStatus.PUBLISHED, ext_id)
                    result.summary_comment_id = ext_id
                    result.reconciled_count += 1
                    summary_handled = True
                except (httpx.TimeoutException, httpx.HTTPError) as exc:
                    result.needs_reconciliation_count += 1
                    result.warnings.append(f"Summary comment update error: {exc}")
                    record_pub(
                        None,
                        CommentScope.PR_SUMMARY,
                        summary_marker,
                        PublishStatus.NEEDS_RECONCILIATION,
                        retry_inc=1,
                        detail=str(exc),
                    )
                except GitHubAPIError as exc:
                    st = PublishStatus.NEEDS_RECONCILIATION if exc.retryable else PublishStatus.FAILED
                    if exc.retryable:
                        result.needs_reconciliation_count += 1
                    else:
                        result.failed_count += 1
                    result.warnings.append(f"Summary comment update failed: {exc}")
                    record_pub(
                        None,
                        CommentScope.PR_SUMMARY,
                        summary_marker,
                        st,
                        retry_inc=1 if exc.retryable else 0,
                        detail=str(exc),
                    )
            elif has_review_summary:
                ext_id = pull_review_markers[summary_marker]
                record_pub(
                    None,
                    CommentScope.PR_SUMMARY,
                    summary_marker,
                    PublishStatus.PUBLISHED,
                    ext_id,
                    detail="Reconciled from existing GitHub pull review",
                )
                result.summary_comment_id = ext_id
                result.reconciled_count += 1
                summary_handled = True

            if not has_summary or pending_inline:
                review_payload: dict[str, Any] = {
                    "commit_id": report.snapshot.head_commit_sha,
                    "event": "COMMENT",
                    "body": "" if has_summary else summary_body,
                }
                if pending_inline:
                    review_payload["comments"] = [item[3] for item in pending_inline]
                fallback_to_individual = False
                try:
                    rev = client.create_pull_review(repo_full_name, pr_number, review_payload)
                    rev_id = str(rev.get("id") or "")
                    if not has_summary:
                        record_pub(
                            None, CommentScope.PR_SUMMARY, summary_marker, PublishStatus.PUBLISHED, rev_id
                        )
                        result.summary_comment_id = rev_id
                        result.published_count += 1
                    for _fnd, fid, imarker, _pl in pending_inline:
                        record_pub(fid, CommentScope.INLINE_COMMENT, imarker, PublishStatus.PUBLISHED, rev_id)
                        result.published_count += 1
                    return result
                except (httpx.TimeoutException, httpx.HTTPError) as exc:
                    if not has_summary:
                        result.needs_reconciliation_count += 1
                        record_pub(
                            None,
                            CommentScope.PR_SUMMARY,
                            summary_marker,
                            PublishStatus.NEEDS_RECONCILIATION,
                            retry_inc=1,
                            detail=str(exc),
                        )
                    for _fnd, fid, imarker, _pl in pending_inline:
                        result.needs_reconciliation_count += 1
                        record_pub(
                            fid,
                            CommentScope.INLINE_COMMENT,
                            imarker,
                            PublishStatus.NEEDS_RECONCILIATION,
                            retry_inc=1,
                            detail=str(exc),
                        )
                    result.warnings.append(f"Atomic PR review network error: {exc}")
                    return result
                except GitHubAPIError as exc:
                    if exc.status_code == 422 and pending_inline:
                        result.warnings.append(f"Atomic PR review rejected (422), falling back: {exc}")
                        fallback_to_individual = True
                    else:
                        st = PublishStatus.NEEDS_RECONCILIATION if exc.retryable else PublishStatus.FAILED
                        if not has_summary:
                            if exc.retryable:
                                result.needs_reconciliation_count += 1
                            else:
                                result.failed_count += 1
                            record_pub(
                                None,
                                CommentScope.PR_SUMMARY,
                                summary_marker,
                                st,
                                retry_inc=1 if exc.retryable else 0,
                                detail=str(exc),
                            )
                        for _fnd, fid, imarker, _pl in pending_inline:
                            if exc.retryable:
                                result.needs_reconciliation_count += 1
                            else:
                                result.failed_count += 1
                            record_pub(
                                fid,
                                CommentScope.INLINE_COMMENT,
                                imarker,
                                st,
                                retry_inc=1 if exc.retryable else 0,
                                detail=str(exc),
                            )
                        result.warnings.append(f"Atomic PR review failed: {exc}")
                        return result
                if fallback_to_individual:
                    result = PublishResult(
                        summary_comment_id=result.summary_comment_id if summary_handled else None,
                        reconciled_count=1 if summary_handled else 0,
                        warnings=list(result.warnings),
                    )
            else:
                return result

        if not summary_handled:
            try:
                if summary_marker in summary_markers:
                    cid = summary_markers[summary_marker]
                    upd = client.update_issue_comment(repo_full_name, cid, summary_body)
                    ext_id = str(upd.get("id") or cid)
                    record_pub(None, CommentScope.PR_SUMMARY, summary_marker, PublishStatus.PUBLISHED, ext_id)
                    result.summary_comment_id = ext_id
                    result.reconciled_count += 1
                else:
                    created = client.create_issue_comment(repo_full_name, pr_number, summary_body)
                    ext_id = str(created.get("id") or "")
                    record_pub(None, CommentScope.PR_SUMMARY, summary_marker, PublishStatus.PUBLISHED, ext_id)
                    result.summary_comment_id = ext_id
                    result.published_count += 1
            except httpx.TimeoutException as exc:
                result.needs_reconciliation_count += 1
                result.warnings.append(f"Summary comment timeout: {exc}")
                record_pub(
                    None,
                    CommentScope.PR_SUMMARY,
                    summary_marker,
                    PublishStatus.NEEDS_RECONCILIATION,
                    retry_inc=1,
                    detail=str(exc),
                )
            except httpx.HTTPError as exc:
                result.needs_reconciliation_count += 1
                result.warnings.append(f"Summary comment network error: {exc}")
                record_pub(
                    None,
                    CommentScope.PR_SUMMARY,
                    summary_marker,
                    PublishStatus.NEEDS_RECONCILIATION,
                    retry_inc=1,
                    detail=str(exc),
                )
            except GitHubAPIError as exc:
                if exc.retryable:
                    result.needs_reconciliation_count += 1
                    status = PublishStatus.NEEDS_RECONCILIATION
                else:
                    result.failed_count += 1
                    status = PublishStatus.FAILED
                result.warnings.append(f"Summary comment failed: {exc}")
                record_pub(
                    None,
                    CommentScope.PR_SUMMARY,
                    summary_marker,
                    status,
                    retry_inc=1 if exc.retryable else 0,
                    detail=str(exc),
                )

        for fnd in sort_findings(report.findings):
            fid = fnd_id_map.get(fnd.issue_fingerprint)
            inline_marker = f"code-review-llm:inline:{fnd.issue_fingerprint}"
            if fnd.hunk_index is None:
                result.skipped_count += 1
                continue
            if inline_marker in inline_markers:
                ext_id = inline_markers[inline_marker]
                record_pub(
                    fid,
                    CommentScope.INLINE_COMMENT,
                    inline_marker,
                    PublishStatus.PUBLISHED,
                    ext_id,
                    detail="Reconciled from existing GitHub review comment",
                )
                result.reconciled_count += 1
                continue

            payload = _build_inline_payload(fnd, inline_marker, commit_id=report.snapshot.head_commit_sha)

            try:
                resp_c = client.create_review_comment(repo_full_name, pr_number, payload)
                ext_id = str(resp_c.get("id") or "")
                record_pub(fid, CommentScope.INLINE_COMMENT, inline_marker, PublishStatus.PUBLISHED, ext_id)
                result.published_count += 1
            except (httpx.TimeoutException, httpx.HTTPError) as exc:
                result.needs_reconciliation_count += 1
                result.warnings.append(f"Inline comment timeout/network error on {fnd.file_path}: {exc}")
                record_pub(
                    fid,
                    CommentScope.INLINE_COMMENT,
                    inline_marker,
                    PublishStatus.NEEDS_RECONCILIATION,
                    retry_inc=1,
                    detail=str(exc),
                )
            except GitHubAPIError as exc:
                if exc.retryable:
                    result.needs_reconciliation_count += 1
                    st = PublishStatus.NEEDS_RECONCILIATION
                else:
                    result.failed_count += 1
                    st = PublishStatus.FAILED
                result.warnings.append(f"Inline comment failed on {fnd.file_path}: {exc}")
                record_pub(
                    fid,
                    CommentScope.INLINE_COMMENT,
                    inline_marker,
                    st,
                    retry_inc=1 if exc.retryable else 0,
                    detail=str(exc),
                )

        return result
