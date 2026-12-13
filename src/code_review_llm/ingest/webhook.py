from __future__ import annotations

import hashlib
import hmac
import json
from collections.abc import Mapping
from dataclasses import dataclass
from typing import TYPE_CHECKING

from code_review_llm.domain import WebhookProcessStatus

if TYPE_CHECKING:
    from code_review_llm.db import ReviewStore


class WebhookAuthError(ValueError):
    pass


@dataclass(frozen=True)
class WebhookDecision:
    accepted: bool
    is_duplicate: bool
    process_status: WebhookProcessStatus
    event_id: int | None
    repo_full_name: str
    pr_number: int | None
    head_sha: str | None
    delivery_uuid: str
    reason: str


def verify_github_signature(
    payload_body: bytes,
    signature_header: str | None,
    secret: str,
) -> bool:
    if not secret or not signature_header:
        return False
    sig = signature_header.strip()
    if not sig.startswith("sha256="):
        return False
    expected = "sha256=" + hmac.new(secret.encode("utf-8"), payload_body, hashlib.sha256).hexdigest()
    return hmac.compare_digest(expected, sig)


def _header(headers: Mapping[str, str], name: str) -> str | None:
    target = name.lower()
    for k, v in headers.items():
        if k.lower() == target:
            return v
    return None


def process_github_webhook(
    store: ReviewStore,
    headers: Mapping[str, str],
    payload_body: bytes,
    webhook_secret: str,
    allow_fork_prs: bool = False,
) -> WebhookDecision:
    sig = _header(headers, "X-Hub-Signature-256")
    if not verify_github_signature(payload_body, sig, webhook_secret):
        raise WebhookAuthError("Invalid X-Hub-Signature-256 webhook signature")

    delivery_uuid = _header(headers, "X-GitHub-Delivery") or hashlib.sha256(payload_body).hexdigest()
    event_type = _header(headers, "X-GitHub-Event") or "unknown"

    try:
        payload = json.loads(payload_body.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise ValueError(f"Invalid webhook JSON payload: {exc}") from exc

    if not isinstance(payload, dict):
        raise ValueError("Webhook payload must be a JSON object")

    repo_obj = payload.get("repository") or {}
    if not isinstance(repo_obj, dict) or not repo_obj.get("full_name"):
        raise ValueError("Webhook payload missing repository.full_name")

    repo_full_name = str(repo_obj["full_name"]).strip()
    pr_obj = payload.get("pull_request")
    pr_number: int | None = None
    head_sha: str | None = None
    if isinstance(pr_obj, dict) and pr_obj.get("number") is not None:
        pr_number = int(pr_obj["number"])
        head_obj = pr_obj.get("head") or {}
        if isinstance(head_obj, dict) and head_obj.get("sha"):
            head_sha = str(head_obj["sha"])

    existing_row = store.conn.execute(
        "SELECT event_id, process_status, status_note FROM WebhookEvent WHERE delivery_uuid = ?",
        (delivery_uuid,),
    ).fetchone()
    if existing_row is not None:
        return WebhookDecision(
            accepted=False,
            is_duplicate=True,
            process_status=WebhookProcessStatus(str(existing_row["process_status"])),
            event_id=int(existing_row["event_id"]),
            repo_full_name=repo_full_name,
            pr_number=pr_number,
            head_sha=head_sha,
            delivery_uuid=delivery_uuid,
            reason="Duplicate webhook delivery ignored",
        )

    repo_url = str(repo_obj["html_url"]) if repo_obj.get("html_url") else None
    repo_id = store.ensure_repo(repo_full_name, platform="GITHUB", repo_url=repo_url)

    pr_id: int | None = None
    is_fork = False
    if isinstance(pr_obj, dict) and pr_number is not None:
        head_obj = pr_obj.get("head") or {}
        base_obj = pr_obj.get("base") or {}
        head_repo = head_obj.get("repo") if isinstance(head_obj.get("repo"), dict) else None
        head_repo_full = str(head_repo.get("full_name")) if head_repo and head_repo.get("full_name") else None
        is_fork = head_repo_full is None or head_repo_full.lower() != repo_full_name.lower()

        state_raw = str(pr_obj.get("state") or "open").upper()
        pr_status = "MERGED" if pr_obj.get("merged") else ("CLOSED" if state_raw == "CLOSED" else "OPEN")
        pr_id = store.upsert_pull_request(
            repo_id=repo_id,
            pr_number=pr_number,
            title=str(pr_obj.get("title") or f"PR #{pr_number}"),
            source_branch=str(head_obj.get("ref") or "head"),
            target_branch=str(base_obj.get("ref") or "main"),
            current_head_sha=head_sha or "",
            pr_status=pr_status,
            description=str(pr_obj["body"]) if pr_obj.get("body") is not None else None,
        )

    action = str(payload.get("action") or "")
    if event_type != "pull_request":
        proc_status = WebhookProcessStatus.IGNORED
        accepted = False
        reason = f"Ignored unsupported event type: {event_type}"
    elif action not in {"opened", "synchronize", "reopened"}:
        proc_status = WebhookProcessStatus.IGNORED
        accepted = False
        reason = f"Ignored pull_request action: {action or 'none'}"
    elif is_fork and not allow_fork_prs:
        proc_status = WebhookProcessStatus.IGNORED
        accepted = False
        reason = "Ignored fork pull_request by policy"
    else:
        proc_status = WebhookProcessStatus.RUN_CREATED
        accepted = True
        reason = f"Accepted pull_request {action}"

    event_id, _created = store.record_webhook_event(
        repo_id=repo_id,
        pr_id=pr_id,
        delivery_uuid=delivery_uuid,
        event_type=event_type,
        process_status=proc_status.value,
        status_note=reason[:500],
    )
    return WebhookDecision(
        accepted=accepted,
        is_duplicate=False,
        process_status=proc_status,
        event_id=event_id,
        repo_full_name=repo_full_name,
        pr_number=pr_number,
        head_sha=head_sha,
        delivery_uuid=delivery_uuid,
        reason=reason,
    )
