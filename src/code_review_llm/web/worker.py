from __future__ import annotations

import threading
import time
import uuid
from collections.abc import Callable
from concurrent.futures import Future, ThreadPoolExecutor, wait
from contextlib import AbstractContextManager
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any, Literal

from code_review_llm.db import ReviewStore
from code_review_llm.domain import (
    ContextPolicy,
    ExecutionMode,
    ReviewPolicy,
    ReviewRequest,
    Severity,
    WebhookProcessStatus,
)
from code_review_llm.ingest.github import GitHubClient, ingest_github_pr
from code_review_llm.llm import LLMProvider, build_provider_from_spec
from code_review_llm.pipeline import OrchestratorConfig, ReviewOrchestrator, save_review_run
from code_review_llm.repo_config import apply_repo_config, load_github_repo_config
from code_review_llm.reporters import GitHubPublisher
from code_review_llm.reporters.redactor import redact_text

JobStatus = Literal["QUEUED", "RUNNING", "COMPLETED", "FAILED"]


class WorkerQueueFullError(RuntimeError):
    pass


@dataclass(frozen=True)
class ReviewJobSpec:
    repo_full_name: str
    pr_number: int
    source: Literal["webhook", "manual"]
    mode: ExecutionMode = ExecutionMode.D_HYBRID
    context_policy: ContextPolicy = ContextPolicy.DIFF_AST_INTENT
    provider_spec: str = "auto"
    model_name: str | None = None
    allow_external_llm: bool = False
    publish: bool = False
    atomic_review: bool = True
    allow_fork_prs: bool = False
    load_repo_config: bool = True
    event_id: int | None = None
    head_sha: str | None = None
    requested_by: str = "web-console"


@dataclass
class ReviewJobRecord:
    job_id: str
    repo_full_name: str
    pr_number: int
    source: str
    mode: str
    status: JobStatus
    created_at: str
    head_sha: str | None = None
    event_id: int | None = None
    started_at: str | None = None
    finished_at: str | None = None
    run_id: int | None = None
    run_status: str | None = None
    findings_count: int | None = None
    published_count: int | None = None
    error_detail: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "job_id": self.job_id,
            "repo_full_name": self.repo_full_name,
            "pr_number": self.pr_number,
            "source": self.source,
            "mode": self.mode,
            "status": self.status,
            "created_at": self.created_at,
            "head_sha": self.head_sha,
            "event_id": self.event_id,
            "started_at": self.started_at,
            "finished_at": self.finished_at,
            "run_id": self.run_id,
            "run_status": self.run_status,
            "findings_count": self.findings_count,
            "published_count": self.published_count,
            "error_detail": redact_text(self.error_detail) if self.error_detail else None,
        }


def _now_iso() -> str:
    return datetime.now(UTC).isoformat().replace("+00:00", "Z")


class ReviewWorker:
    def __init__(
        self,
        store_factory: Callable[[], AbstractContextManager[ReviewStore]],
        max_workers: int = 2,
        max_queued: int = 32,
        max_history: int = 200,
        github_client_factory: Callable[[], GitHubClient] | None = None,
        provider_factory: Callable[[str], LLMProvider | None] | None = None,
    ) -> None:
        self._store_factory = store_factory
        self._max_queued = max(1, int(max_queued))
        self._max_history = max(10, int(max_history))
        self._github_client_factory = github_client_factory or GitHubClient
        self._provider_factory = provider_factory or build_provider_from_spec
        self._executor = ThreadPoolExecutor(
            max_workers=max(1, int(max_workers)),
            thread_name_prefix="crl-worker",
        )
        self._lock = threading.Lock()
        self._jobs: dict[str, ReviewJobRecord] = {}
        self._job_order: list[str] = []
        self._futures: set[Future[None]] = set()
        self._closed = False

    def enqueue(self, spec: ReviewJobSpec) -> ReviewJobRecord:
        with self._lock:
            if self._closed:
                raise RuntimeError("Worker has been shut down")
            if spec.head_sha:
                for existing in self._jobs.values():
                    if (
                        existing.status in ("QUEUED", "RUNNING")
                        and existing.repo_full_name == spec.repo_full_name
                        and existing.pr_number == spec.pr_number
                        and existing.head_sha == spec.head_sha
                    ):
                        return ReviewJobRecord(**existing.__dict__)
            active_count = sum(1 for j in self._jobs.values() if j.status in ("QUEUED", "RUNNING"))
            if active_count >= self._max_queued:
                raise WorkerQueueFullError(f"Worker queue limit reached ({self._max_queued})")

            job_id = uuid.uuid4().hex[:12]
            record = ReviewJobRecord(
                job_id=job_id,
                repo_full_name=spec.repo_full_name,
                pr_number=spec.pr_number,
                source=spec.source,
                mode=spec.mode.value,
                status="QUEUED",
                created_at=_now_iso(),
                head_sha=spec.head_sha,
                event_id=spec.event_id,
            )
            self._jobs[job_id] = record
            self._job_order.append(job_id)
            while len(self._job_order) > self._max_history:
                evict_id = self._job_order[0]
                if self._jobs.get(evict_id) and self._jobs[evict_id].status in ("QUEUED", "RUNNING"):
                    break
                self._job_order.pop(0)
                self._jobs.pop(evict_id, None)

            fut = self._executor.submit(self._run_job, job_id, spec)
            self._futures.add(fut)
            fut.add_done_callback(self._on_future_done)
            return ReviewJobRecord(**record.__dict__)

    def _on_future_done(self, fut: Future[None]) -> None:
        with self._lock:
            self._futures.discard(fut)

    def _update_job(self, job_id: str, **updates: Any) -> None:
        with self._lock:
            rec = self._jobs.get(job_id)
            if rec is None:
                return
            for k, v in updates.items():
                setattr(rec, k, v)

    def _run_job(self, job_id: str, spec: ReviewJobSpec) -> None:
        self._update_job(job_id, status="RUNNING", started_at=_now_iso())
        try:
            gh_client = self._github_client_factory()
            base_policy = ReviewPolicy(
                allow_external_llm=spec.allow_external_llm,
                auto_publish_pr=spec.publish,
            )
            disabled_rules: set[str] = set()
            severity_overrides: dict[str, Severity] = {}
            eff_verify = True
            eff_atomic = spec.atomic_review
            eff_policy = base_policy
            if spec.load_repo_config:
                repo_cfg = None
                try:
                    pr_meta_raw = gh_client.get_pull_request(spec.repo_full_name, spec.pr_number)
                    base_ref_sha = str(((pr_meta_raw.get("base") or {}).get("sha")) or "HEAD")
                    repo_cfg, _cfg_warn = load_github_repo_config(
                        gh_client, spec.repo_full_name, base_ref_sha
                    )
                except Exception:
                    repo_cfg = None
                eff_policy, disabled_rules, severity_overrides = apply_repo_config(base_policy, repo_cfg)
                if repo_cfg is not None:
                    if repo_cfg.enable_verification is not None:
                        eff_verify = repo_cfg.enable_verification
                    if repo_cfg.atomic_review is not None:
                        eff_atomic = repo_cfg.atomic_review

            ingest, meta = ingest_github_pr(
                spec.repo_full_name,
                spec.pr_number,
                client=gh_client,
                policy=eff_policy,
                allow_fork_prs=spec.allow_fork_prs,
            )

            llm_provider = (
                None if spec.mode == ExecutionMode.A_STATIC else self._provider_factory(spec.provider_spec)
            )
            orchestrator = ReviewOrchestrator(
                provider=llm_provider,
                config=OrchestratorConfig(
                    enable_verification=eff_verify,
                    disabled_rules=disabled_rules or None,
                    severity_overrides=severity_overrides or None,
                ),
            )
            request = ReviewRequest(
                repo_full_name=ingest.snapshot.repo_full_name,
                execution_mode=spec.mode,
                context_policy=(
                    ContextPolicy.NOT_APPLICABLE
                    if spec.mode == ExecutionMode.A_STATIC
                    else spec.context_policy
                ),
                policy=eff_policy,
                llm_model_name=spec.model_name,
            )
            report = orchestrator.run(ingest, request)

            published_total = 0
            with self._store_factory() as store:
                saved = save_review_run(
                    store,
                    request,
                    report,
                    username=spec.requested_by,
                    event_id=spec.event_id,
                    pr_source_branch=meta.source_branch,
                    pr_target_branch=meta.target_branch,
                    pr_status=meta.pr_status,
                )
                if spec.publish:
                    pub = GitHubPublisher().publish_report(
                        saved,
                        gh_client,
                        store=store,
                        auto_publish_pr=True,
                        atomic_review=eff_atomic,
                    )
                    published_total = pub.published_count + pub.reconciled_count
                if spec.event_id is not None:
                    note = f"Run #{saved.run_id} {saved.run_status.value} (findings={len(saved.findings)})"
                    store.conn.execute(
                        "UPDATE WebhookEvent SET status_note = ? WHERE event_id = ?",
                        (note[:500], spec.event_id),
                    )
                    store.conn.commit()

            self._update_job(
                job_id,
                status="COMPLETED",
                finished_at=_now_iso(),
                run_id=saved.run_id,
                run_status=saved.run_status.value,
                findings_count=len(saved.findings),
                published_count=published_total,
            )
        except Exception as exc:
            err_msg = redact_text(str(exc))[:500]
            if spec.event_id is not None:
                try:
                    with self._store_factory() as store:
                        store.conn.execute(
                            "UPDATE WebhookEvent SET process_status = ?, status_note = ? WHERE event_id = ?",
                            (WebhookProcessStatus.ERROR.value, err_msg, spec.event_id),
                        )
                        store.conn.commit()
                except Exception:
                    pass
            self._update_job(
                job_id,
                status="FAILED",
                finished_at=_now_iso(),
                error_detail=err_msg,
            )

    def get_job(self, job_id: str) -> dict[str, Any] | None:
        with self._lock:
            rec = self._jobs.get(job_id)
            return rec.to_dict() if rec is not None else None

    def list_jobs(self, limit: int = 20) -> list[dict[str, Any]]:
        with self._lock:
            recent_ids = list(reversed(self._job_order[-max(1, limit) :]))
            return [self._jobs[jid].to_dict() for jid in recent_ids if jid in self._jobs]

    def stats(self) -> dict[str, int]:
        with self._lock:
            queued = sum(1 for j in self._jobs.values() if j.status == "QUEUED")
            running = sum(1 for j in self._jobs.values() if j.status == "RUNNING")
            completed = sum(1 for j in self._jobs.values() if j.status == "COMPLETED")
            failed = sum(1 for j in self._jobs.values() if j.status == "FAILED")
            return {
                "queued": queued,
                "running": running,
                "completed": completed,
                "failed": failed,
                "total": len(self._jobs),
            }

    def wait_all(self, timeout: float = 10.0) -> bool:
        deadline = time.monotonic() + timeout
        while True:
            with self._lock:
                pending = list(self._futures)
            if not pending:
                return True
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return False
            wait(pending, timeout=remaining)

    def shutdown(self, wait: bool = False) -> None:
        with self._lock:
            self._closed = True
        self._executor.shutdown(wait=wait)
