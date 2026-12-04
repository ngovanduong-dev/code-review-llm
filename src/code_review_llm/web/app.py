from __future__ import annotations

import os
import sqlite3
import threading
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Annotated, Any

from fastapi import FastAPI, Form, HTTPException, Query, Request
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse, Response
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates
from pydantic import BaseModel, ConfigDict, Field, model_validator

from code_review_llm.db import ReviewStore, init_schema, open_connection
from code_review_llm.domain import Category, ExecutionMode, FeedbackLabel, RunStatus
from code_review_llm.ingest import WebhookAuthError, process_github_webhook
from code_review_llm.reporters.redactor import redact_text

_WEB_DIR = Path(__file__).resolve().parent
_TEMPLATES_DIR = _WEB_DIR / "templates"
_STATIC_DIR = _WEB_DIR / "static"
_ORDERED_CATEGORIES = tuple(c.value for c in Category)
_MAX_WEBHOOK_BYTES = 1_048_576
_MAX_REASON_NOTE_LEN = 2000
_MAX_USERNAME_LEN = 100


class FeedbackCreateRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    feedback_label: FeedbackLabel
    reason_note: str | None = Field(default=None, max_length=_MAX_REASON_NOTE_LEN)
    username: str = Field(default="reviewer", min_length=1, max_length=_MAX_USERNAME_LEN)

    @model_validator(mode="after")
    def validate_reason(self) -> FeedbackCreateRequest:
        if self.feedback_label == FeedbackLabel.INVALID:
            if not self.reason_note or not self.reason_note.strip():
                raise ValueError("reason_note is required when feedback_label is INVALID")
        return self


def _sanitize_run_summary(item: dict[str, Any]) -> dict[str, Any]:
    cleaned = dict(item)
    if cleaned.get("termination_reason") is not None:
        cleaned["termination_reason"] = redact_text(str(cleaned["termination_reason"]))
    return cleaned


def _sanitize_run_detail(detail: dict[str, Any]) -> dict[str, Any]:
    out = dict(detail)
    for key in ("termination_reason", "pr_title"):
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
        clean_candidates.append(cc)
    out["candidates"] = clean_candidates
    return out


def _compute_funnel(detail: dict[str, Any]) -> dict[str, Any]:
    cands = detail.get("candidates", [])
    counts: dict[str, Any] = {
        "total": len(cands),
        "KEPT": 0,
        "DROPPED_DUPLICATE": 0,
        "DROPPED_UNGROUNDED": 0,
        "DROPPED_INVALID_LINE": 0,
        "PRE_EXISTING": 0,
    }
    for c in cands:
        st = str(c.get("filter_status") or "")
        if st in counts:
            counts[st] = int(counts[st]) + 1
    findings_total = len(detail.get("findings", []))
    scale = max(1, int(counts["total"]), findings_total)
    counts["findings_total"] = findings_total
    counts["pct"] = {
        k: round((v / scale) * 100.0, 1)
        for k, v in (
            ("total", int(counts["total"])),
            ("KEPT", int(counts["KEPT"])),
            ("DROPPED_DUPLICATE", int(counts["DROPPED_DUPLICATE"])),
            ("DROPPED_UNGROUNDED", int(counts["DROPPED_UNGROUNDED"])),
            ("DROPPED_INVALID_LINE", int(counts["DROPPED_INVALID_LINE"])),
            ("PRE_EXISTING", int(counts["PRE_EXISTING"])),
            ("findings", findings_total),
        )
    }
    return counts


def _compute_telemetry(detail: dict[str, Any]) -> dict[str, Any]:
    invs = detail.get("invocations", [])
    in_tok = sum(int(i["input_tokens"]) for i in invs if i.get("input_tokens") is not None)
    out_tok = sum(int(i["output_tokens"]) for i in invs if i.get("output_tokens") is not None)
    lat_ms = sum(int(i["latency_ms"]) for i in invs if i.get("latency_ms") is not None)
    return {
        "calls": len(invs),
        "input_tokens": in_tok,
        "output_tokens": out_tok,
        "latency_ms": lat_ms,
    }


def _order_assessments(raw: list[dict[str, Any]]) -> list[dict[str, Any]]:
    by_dim = {str(a.get("dimension_name")): a for a in raw}
    ordered = [by_dim[d] for d in _ORDERED_CATEGORIES if d in by_dim]
    for a in raw:
        if str(a.get("dimension_name")) not in _ORDERED_CATEGORIES:
            ordered.append(a)
    return ordered


def create_app(
    db_path: Path | str = "code_review_llm.db",
    webhook_secret: str | None = None,
    allow_fork_prs: bool = False,
) -> FastAPI:
    db_target = str(db_path)
    is_memory = db_target == ":memory:"
    lock = threading.Lock()
    shared_conn: sqlite3.Connection | None = None

    if is_memory:
        shared_conn = open_connection(":memory:")
        init_schema(shared_conn)
    else:
        init_conn = open_connection(db_target)
        try:
            init_schema(init_conn)
        finally:
            init_conn.close()

    @contextmanager
    def _store_ctx() -> Iterator[ReviewStore]:
        if is_memory:
            assert shared_conn is not None
            with lock:
                yield ReviewStore(shared_conn)
        else:
            conn = open_connection(db_target)
            try:
                yield ReviewStore(conn)
            finally:
                conn.close()

    app = FastAPI(title="Code Review LLM Console", version="0.1.0")
    templates = Jinja2Templates(directory=str(_TEMPLATES_DIR))
    app.mount("/static", StaticFiles(directory=str(_STATIC_DIR)), name="static")

    @app.middleware("http")
    async def security_headers_middleware(
        request: Request,
        call_next: Any,
    ) -> Response:
        response: Response = await call_next(request)
        response.headers.setdefault("X-Content-Type-Options", "nosniff")
        response.headers.setdefault("X-Frame-Options", "DENY")
        response.headers.setdefault("Referrer-Policy", "no-referrer")
        return response

    @app.get("/favicon.ico", include_in_schema=False)
    def favicon() -> Response:
        return Response(status_code=204)

    @app.get("/health")
    def health() -> dict[str, Any]:
        with _store_ctx() as store:
            store.conn.execute("SELECT 1").fetchone()
        return {"status": "ok", "db_ready": True}

    @app.get("/", response_class=HTMLResponse)
    def runs_page(
        request: Request,
        mode: str = "",
        status: str = "",
        repo: str = "",
        limit: Annotated[int, Query(ge=1, le=200)] = 50,
    ) -> Response:
        with _store_ctx() as store:
            runs = [
                _sanitize_run_summary(r)
                for r in store.list_runs(
                    limit=limit,
                    mode=mode or None,
                    status=status or None,
                    repo=repo or None,
                )
            ]
        summary = {
            "total_runs": len(runs),
            "completed_runs": sum(1 for r in runs if r["run_status"] == RunStatus.COMPLETED.value),
            "total_findings": sum(int(r.get("finding_count") or 0) for r in runs),
            "stale_runs": sum(1 for r in runs if r.get("is_stale")),
        }
        return templates.TemplateResponse(
            request=request,
            name="runs.html",
            context={
                "runs": runs,
                "summary": summary,
                "filters": {"mode": mode, "status": status, "repo": repo},
                "modes": [m.value for m in ExecutionMode],
                "statuses": [s.value for s in RunStatus],
            },
        )

    @app.get("/runs/{run_id}", response_class=HTMLResponse)
    def run_detail_page(request: Request, run_id: int) -> Response:
        with _store_ctx() as store:
            raw = store.get_run_detail(run_id)
        if raw is None:
            return templates.TemplateResponse(
                request=request,
                name="run_detail.html",
                context={"run": None, "run_id": run_id},
                status_code=404,
            )
        detail = _sanitize_run_detail(raw)
        detail["quality_assessments"] = _order_assessments(detail.get("quality_assessments", []))
        funnel = _compute_funnel(detail)
        telemetry = _compute_telemetry(detail)
        return templates.TemplateResponse(
            request=request,
            name="run_detail.html",
            context={
                "run": detail,
                "run_id": run_id,
                "funnel": funnel,
                "telemetry": telemetry,
                "feedback_labels": [lbl.value for lbl in FeedbackLabel],
            },
        )

    @app.get("/api/runs")
    def api_list_runs(
        limit: Annotated[int, Query(ge=1, le=200)] = 50,
        mode: str | None = None,
        status: str | None = None,
        repo: str | None = None,
    ) -> dict[str, Any]:
        with _store_ctx() as store:
            runs = [
                _sanitize_run_summary(r)
                for r in store.list_runs(limit=limit, mode=mode, status=status, repo=repo)
            ]
        return {"runs": runs, "count": len(runs)}

    @app.get("/api/runs/{run_id}")
    def api_get_run(run_id: int) -> dict[str, Any]:
        with _store_ctx() as store:
            raw = store.get_run_detail(run_id)
        if raw is None:
            raise HTTPException(status_code=404, detail=f"Run #{run_id} not found")
        detail = _sanitize_run_detail(raw)
        detail["quality_assessments"] = _order_assessments(detail.get("quality_assessments", []))
        detail["funnel"] = _compute_funnel(detail)
        detail["telemetry"] = _compute_telemetry(detail)
        return detail

    @app.post("/api/findings/{finding_id}/feedback", status_code=201)
    def api_submit_feedback(
        finding_id: int,
        payload: FeedbackCreateRequest,
    ) -> dict[str, Any]:
        cleaned_note = payload.reason_note.strip() if payload.reason_note else None
        with _store_ctx() as store:
            if not store.finding_exists(finding_id):
                raise HTTPException(status_code=404, detail=f"Finding #{finding_id} not found")
            clean_user = payload.username.strip() or "reviewer"
            user_id = store.ensure_user(clean_user, clean_user, account_type="PERSONAL")
            fb = store.add_feedback(
                finding_id=finding_id,
                user_id=user_id,
                feedback_label=payload.feedback_label,
                reason_note=cleaned_note,
            )
        return {
            "finding_id": fb.finding_id,
            "user_id": fb.user_id,
            "username": clean_user,
            "revision_no": fb.revision_no,
            "feedback_label": fb.feedback_label.value,
            "reason_note": fb.reason_note,
            "created_at": fb.created_at.isoformat(),
        }

    @app.post("/runs/{run_id}/findings/{finding_id}/feedback")
    def form_submit_feedback(
        run_id: int,
        finding_id: int,
        feedback_label: Annotated[FeedbackLabel, Form()],
        reason_note: Annotated[str | None, Form(max_length=_MAX_REASON_NOTE_LEN)] = None,
        username: Annotated[str, Form(min_length=1, max_length=_MAX_USERNAME_LEN)] = "reviewer",
    ) -> Response:
        cleaned_note = reason_note.strip() if reason_note else None
        if feedback_label == FeedbackLabel.INVALID and not cleaned_note:
            raise HTTPException(
                status_code=422,
                detail="reason_note is required when feedback_label is INVALID",
            )
        with _store_ctx() as store:
            owner_run = store.get_finding_run_id(finding_id)
            if owner_run != run_id:
                raise HTTPException(status_code=404, detail=f"Finding #{finding_id} not found")
            clean_user = username.strip() or "reviewer"
            user_id = store.ensure_user(clean_user, clean_user, account_type="PERSONAL")
            store.add_feedback(
                finding_id=finding_id,
                user_id=user_id,
                feedback_label=feedback_label,
                reason_note=cleaned_note,
            )
        return RedirectResponse(url=f"/runs/{run_id}#finding-{finding_id}", status_code=303)

    @app.post("/webhooks/github")
    async def github_webhook(request: Request) -> JSONResponse:
        secret = (
            webhook_secret
            if webhook_secret is not None
            else os.environ.get("CODE_REVIEW_LLM_WEBHOOK_SECRET", "")
        )
        if not secret:
            raise HTTPException(status_code=503, detail="Webhook secret not configured")
        content_length = request.headers.get("content-length")
        if content_length is not None:
            try:
                parsed_len = int(content_length)
            except ValueError as exc:
                raise HTTPException(status_code=400, detail="Invalid Content-Length header") from exc
            if parsed_len < 0:
                raise HTTPException(status_code=400, detail="Invalid Content-Length header")
            if parsed_len > _MAX_WEBHOOK_BYTES:
                raise HTTPException(status_code=413, detail="Webhook payload exceeds 1 MiB limit")

        chunks: list[bytes] = []
        total_bytes = 0
        async for chunk in request.stream():
            total_bytes += len(chunk)
            if total_bytes > _MAX_WEBHOOK_BYTES:
                raise HTTPException(status_code=413, detail="Webhook payload exceeds 1 MiB limit")
            chunks.append(chunk)
        body = b"".join(chunks)
        try:
            with _store_ctx() as store:
                decision = process_github_webhook(
                    store=store,
                    headers=request.headers,
                    payload_body=body,
                    webhook_secret=secret,
                    allow_fork_prs=allow_fork_prs,
                )
        except WebhookAuthError as exc:
            raise HTTPException(status_code=401, detail=str(exc)) from exc
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

        status_code = 202 if decision.accepted and not decision.is_duplicate else 200
        return JSONResponse(
            status_code=status_code,
            content={
                "accepted": decision.accepted,
                "is_duplicate": decision.is_duplicate,
                "process_status": decision.process_status.value,
                "event_id": decision.event_id,
                "repo_full_name": decision.repo_full_name,
                "pr_number": decision.pr_number,
                "head_sha": decision.head_sha,
                "delivery_uuid": decision.delivery_uuid,
                "reason": decision.reason,
            },
        )

    return app
