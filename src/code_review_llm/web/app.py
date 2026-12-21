from __future__ import annotations

import hashlib
import hmac
import ipaddress
import os
import re
import sqlite3
import threading
import time
from collections import deque
from collections.abc import AsyncIterator, Callable, Iterator
from contextlib import asynccontextmanager, contextmanager
from pathlib import Path
from typing import Annotated, Any
from urllib.parse import urlparse

from fastapi import FastAPI, Form, HTTPException, Query, Request
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse, Response
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates
from pydantic import BaseModel, ConfigDict, Field, model_validator

from code_review_llm.config_paths import load_dotenv_if_present
from code_review_llm.db import ReviewStore, init_schema, open_connection
from code_review_llm.domain import (
    Category,
    ContextPolicy,
    ExecutionMode,
    FeedbackLabel,
    RunStatus,
    WebhookProcessStatus,
)
from code_review_llm.ingest import GitHubClient, WebhookAuthError, process_github_webhook
from code_review_llm.llm import LLMProvider
from code_review_llm.reporters.redactor import redact_run_detail_dict, redact_text
from code_review_llm.web.worker import ReviewJobSpec, ReviewWorker, WorkerQueueFullError

_WEB_DIR = Path(__file__).resolve().parent
_TEMPLATES_DIR = _WEB_DIR / "templates"
_STATIC_DIR = _WEB_DIR / "static"
_ORDERED_CATEGORIES = tuple(c.value for c in Category)
_MAX_WEBHOOK_BYTES = 1_048_576
_MAX_REASON_NOTE_LEN = 2000
_MAX_USERNAME_LEN = 100
_PR_URL_RE = re.compile(r"^https?://github\.com/([A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+)/pull/(\d+)(?:[/?#].*)?$")
_REPO_SLUG_RE = re.compile(r"^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+$")
_VALID_PROVIDERS = frozenset({"auto", "replay", "gemini", "groq", "cerebras", "openrouter"})
_AUTH_COOKIE_NAME = "crl_auth"
_AUTH_COOKIE_MAX_AGE = 28800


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


class LiveReviewRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    pr_url: str | None = Field(default=None, max_length=300)
    repo_full_name: str | None = Field(default=None, max_length=140)
    pr_number: int | None = Field(default=None, ge=1)
    mode: ExecutionMode = ExecutionMode.D_HYBRID
    context_policy: ContextPolicy = ContextPolicy.DIFF_AST_INTENT
    provider: str = Field(default="auto", min_length=1, max_length=64)
    model: str | None = Field(default=None, max_length=120)
    allow_external_llm: bool = True
    publish: bool = False
    atomic_review: bool = True
    allow_fork_prs: bool = False

    @model_validator(mode="after")
    def validate_target_and_provider(self) -> LiveReviewRequest:
        raw_url = (self.pr_url or "").strip()
        if raw_url:
            m = _PR_URL_RE.match(raw_url)
            if not m:
                raise ValueError("pr_url must be a valid https://github.com/<owner>/<repo>/pull/<number> URL")
            self.repo_full_name = m.group(1)
            self.pr_number = int(m.group(2))
        else:
            slug = (self.repo_full_name or "").strip()
            if not _REPO_SLUG_RE.match(slug) or self.pr_number is None:
                raise ValueError("Provide either pr_url or both repo_full_name and pr_number")
            self.repo_full_name = slug
        parts = [p.strip().lower() for p in self.provider.split(",") if p.strip()]
        if not parts or any(p not in _VALID_PROVIDERS for p in parts):
            raise ValueError(f"Unsupported provider specification: {self.provider}")
        self.provider = ",".join(parts)
        return self


class AuthLoginRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    token: str = Field(min_length=1, max_length=512)


def _sanitize_run_summary(item: dict[str, Any]) -> dict[str, Any]:
    cleaned = dict(item)
    if cleaned.get("termination_reason") is not None:
        cleaned["termination_reason"] = redact_text(str(cleaned["termination_reason"]))
    return cleaned


def _sanitize_run_detail(detail: dict[str, Any]) -> dict[str, Any]:
    return redact_run_detail_dict(detail)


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


def _auth_cookie_digest(secret: str) -> str:
    return hmac.new(secret.encode("utf-8"), b"crl-session-v1", hashlib.sha256).hexdigest()


def _is_https_request(
    request: Request,
    trusted_proxies: tuple[frozenset[str], tuple[_ProxyNetwork, ...], bool] = (frozenset(), (), False),
) -> bool:
    peer = request.client.host if request.client else ""
    exact_hosts, networks, trust_all = trusted_proxies
    if _is_trusted_proxy(peer, exact_hosts, networks, trust_all):
        forwarded_proto = request.headers.get("x-forwarded-proto", "").split(",")[0].strip().lower()
        if forwarded_proto:
            return forwarded_proto == "https"
    return request.url.scheme == "https"


_ProxyNetwork = ipaddress.IPv4Network | ipaddress.IPv6Network


def _parse_trusted_proxies(
    raw: str | list[str] | set[str] | None,
) -> tuple[frozenset[str], tuple[_ProxyNetwork, ...], bool]:
    if raw is None:
        return frozenset(), (), False
    items = raw.split(",") if isinstance(raw, str) else list(raw)
    exact: set[str] = set()
    networks: list[_ProxyNetwork] = []
    trust_all = False
    for item in items:
        tok = item.strip().lower()
        if not tok:
            continue
        if tok == "*":
            trust_all = True
            continue
        try:
            networks.append(ipaddress.ip_network(tok, strict=False))
        except ValueError:
            exact.add(tok)
    return frozenset(exact), tuple(networks), trust_all


def _is_trusted_proxy(
    host: str,
    exact_hosts: frozenset[str],
    networks: tuple[_ProxyNetwork, ...],
    trust_all: bool,
) -> bool:
    if trust_all:
        return True
    norm = host.strip().lower()
    if not norm:
        return False
    if norm in exact_hosts:
        return True
    try:
        addr = ipaddress.ip_address(norm)
    except ValueError:
        return False
    return any(addr in net for net in networks)


def _extract_client_ip(
    request: Request,
    trusted_proxies: tuple[frozenset[str], tuple[_ProxyNetwork, ...], bool] = (frozenset(), (), False),
) -> str:
    peer = request.client.host if request.client else "unknown"
    exact_hosts, networks, trust_all = trusted_proxies
    if not _is_trusted_proxy(peer, exact_hosts, networks, trust_all):
        return peer
    raw_xff = request.headers.get("x-forwarded-for", "")
    if raw_xff:
        hops = [h.strip() for h in raw_xff.split(",") if h.strip()]
        for hop in reversed(hops):
            if not _is_trusted_proxy(hop, exact_hosts, networks, trust_all):
                return hop
        if hops:
            return hops[0]
    real_ip = request.headers.get("x-real-ip", "").strip()
    if real_ip:
        return real_ip
    return peer


def create_app(
    db_path: Path | str = "code_review_llm.db",
    webhook_secret: str | None = None,
    allow_fork_prs: bool = False,
    api_token: str | None = None,
    enable_webhook_worker: bool | None = None,
    review_rate_limit: int = 10,
    auth_rate_limit: int = 10,
    webhook_rate_limit: int = 60,
    allowed_repos: list[str] | set[str] | None = None,
    trusted_proxies: str | list[str] | set[str] | None = None,
    github_client_factory: Callable[[], GitHubClient] | None = None,
    provider_factory: Callable[[str], LLMProvider | None] | None = None,
) -> FastAPI:
    load_dotenv_if_present()
    db_target = str(db_path)
    is_memory = db_target == ":memory:"
    lock = threading.Lock()
    shared_conn: sqlite3.Connection | None = None

    effective_api_token = (
        api_token.strip()
        if api_token is not None
        else os.environ.get("CODE_REVIEW_LLM_API_TOKEN", "").strip()
    )
    webhook_autorun = (
        enable_webhook_worker
        if enable_webhook_worker is not None
        else os.environ.get("CODE_REVIEW_LLM_WEBHOOK_AUTORUN", "").strip().lower() in ("1", "true", "yes")
    )
    if allowed_repos is not None:
        effective_allowed_repos = frozenset(r.strip().lower() for r in allowed_repos if r.strip())
    else:
        raw_allowed = os.environ.get("CODE_REVIEW_LLM_ALLOWED_REPOS", "")
        effective_allowed_repos = frozenset(r.strip().lower() for r in raw_allowed.split(",") if r.strip())
    raw_trusted = (
        trusted_proxies
        if trusted_proxies is not None
        else os.environ.get("CODE_REVIEW_LLM_TRUSTED_PROXIES", "")
    )
    effective_trusted_proxies = _parse_trusted_proxies(raw_trusted)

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

    worker = ReviewWorker(
        store_factory=_store_ctx,
        github_client_factory=github_client_factory,
        provider_factory=provider_factory,
    )
    rate_lock = threading.Lock()
    rate_buckets: dict[tuple[str, str], deque[float]] = {}
    last_rate_prune = [time.monotonic()]

    def _is_repo_allowed(repo_full_name: str | None) -> bool:
        if not effective_allowed_repos:
            return True
        if not repo_full_name:
            return False
        return repo_full_name.strip().lower() in effective_allowed_repos

    def _is_authorized(request: Request) -> bool:
        if not effective_api_token:
            return True
        auth_hdr = request.headers.get("authorization", "").strip()
        if auth_hdr.lower().startswith("bearer "):
            supplied = auth_hdr[7:].strip()
            if hmac.compare_digest(supplied, effective_api_token):
                return True
        cookie_val = request.cookies.get(_AUTH_COOKIE_NAME, "").strip()
        expected_cookie = _auth_cookie_digest(effective_api_token)
        return bool(cookie_val) and hmac.compare_digest(cookie_val, expected_cookie)

    def _require_auth(request: Request) -> None:
        if not _is_authorized(request):
            raise HTTPException(status_code=401, detail="Operator authentication required")

    def _check_csrf_origin(request: Request) -> None:
        sec_fetch = request.headers.get("sec-fetch-site", "").strip().lower()
        origin = request.headers.get("origin", "").strip()
        if not origin:
            if sec_fetch == "cross-site":
                raise HTTPException(status_code=403, detail="Cross-origin request rejected")
            return
        if origin.lower() == "null":
            if sec_fetch == "same-origin":
                return
            raise HTTPException(status_code=403, detail="Cross-origin request rejected")
        parsed_origin = urlparse(origin)
        host_hdr = (request.headers.get("host") or request.url.netloc).strip().lower()
        if parsed_origin.netloc.lower() != host_hdr:
            raise HTTPException(status_code=403, detail="Cross-origin request rejected")

    def _check_rate_limit(
        request: Request,
        scope: str = "review",
        limit_val: int | None = None,
    ) -> None:
        limit = max(1, int(review_rate_limit if limit_val is None else limit_val))
        client_ip = _extract_client_ip(request, effective_trusted_proxies)
        key = (scope, client_ip)
        now = time.monotonic()
        with rate_lock:
            if (now - last_rate_prune[0]) >= 60.0 or len(rate_buckets) > 256:
                stale_keys: list[tuple[str, str]] = []
                for k, q in rate_buckets.items():
                    while q and (now - q[0]) >= 60.0:
                        q.popleft()
                    if not q:
                        stale_keys.append(k)
                for k in stale_keys:
                    del rate_buckets[k]
                last_rate_prune[0] = now
            bucket = rate_buckets.setdefault(key, deque())
            while bucket and (now - bucket[0]) >= 60.0:
                bucket.popleft()
            if len(bucket) >= limit:
                raise HTTPException(
                    status_code=429,
                    detail="Rate limit exceeded; retry in 60 seconds",
                    headers={"Retry-After": "60"},
                )
            bucket.append(now)

    @asynccontextmanager
    async def lifespan(_app: FastAPI) -> AsyncIterator[None]:
        try:
            yield
        finally:
            worker.shutdown(wait=False)

    app = FastAPI(title="Code Review LLM Console", version="0.1.0", lifespan=lifespan)
    app.state.worker = worker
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
        response.headers.setdefault("Referrer-Policy", "same-origin")
        response.headers.setdefault("Permissions-Policy", "camera=(), microphone=(), geolocation=()")
        response.headers.setdefault(
            "Content-Security-Policy",
            "default-src 'self'; script-src 'self'; style-src 'self'; "
            "img-src 'self' data:; frame-ancestors 'none'; base-uri 'self'; form-action 'self'",
        )
        return response

    @app.get("/favicon.ico", include_in_schema=False)
    def favicon() -> Response:
        return Response(status_code=204)

    @app.get("/health")
    def health() -> dict[str, Any]:
        with _store_ctx() as store:
            store.conn.execute("SELECT 1").fetchone()
        return {"status": "ok", "db_ready": True}

    @app.get("/api/status")
    def api_status(request: Request) -> dict[str, Any]:
        _require_auth(request)
        return {
            "auth_required": bool(effective_api_token),
            "authorized": _is_authorized(request),
            "webhook_autorun": webhook_autorun,
            "default_model": os.environ.get("CODE_REVIEW_LLM_MODEL", "").strip() or "gemini-3.5-flash-lite",
            "providers": {
                "gemini": bool(os.environ.get("GEMINI_API_KEY", "").strip()),
                "groq": bool(os.environ.get("GROQ_API_KEY", "").strip()),
                "cerebras": bool(os.environ.get("CEREBRAS_API_KEY", "").strip()),
                "openrouter": bool(os.environ.get("OPENROUTER_API_KEY", "").strip()),
                "github_token": bool(os.environ.get("GITHUB_TOKEN", "").strip()),
            },
            "worker": worker.stats(),
        }

    @app.post("/auth/login")
    def auth_login(request: Request, payload: AuthLoginRequest) -> JSONResponse:
        _check_csrf_origin(request)
        _check_rate_limit(request, scope="auth", limit_val=auth_rate_limit)
        if not effective_api_token:
            return JSONResponse({"authenticated": True, "auth_required": False})
        if not hmac.compare_digest(payload.token.strip(), effective_api_token):
            raise HTTPException(status_code=401, detail="Invalid operator token")
        resp = JSONResponse({"authenticated": True, "auth_required": True})
        resp.set_cookie(
            key=_AUTH_COOKIE_NAME,
            value=_auth_cookie_digest(effective_api_token),
            httponly=True,
            samesite="lax",
            secure=_is_https_request(request, effective_trusted_proxies),
            max_age=_AUTH_COOKIE_MAX_AGE,
        )
        return resp

    @app.post("/auth/login-form")
    def auth_login_form(
        request: Request,
        token: Annotated[str, Form(min_length=1, max_length=512)],
    ) -> Response:
        _check_csrf_origin(request)
        _check_rate_limit(request, scope="auth", limit_val=auth_rate_limit)
        if effective_api_token and not hmac.compare_digest(token.strip(), effective_api_token):
            raise HTTPException(status_code=401, detail="Invalid operator token")
        resp = RedirectResponse(url="/", status_code=303)
        if effective_api_token:
            resp.set_cookie(
                key=_AUTH_COOKIE_NAME,
                value=_auth_cookie_digest(effective_api_token),
                httponly=True,
                samesite="lax",
                secure=_is_https_request(request, effective_trusted_proxies),
                max_age=_AUTH_COOKIE_MAX_AGE,
            )
        return resp

    @app.post("/auth/logout")
    def auth_logout(request: Request) -> Response:
        _check_csrf_origin(request)
        resp = RedirectResponse(url="/", status_code=303)
        resp.delete_cookie(_AUTH_COOKIE_NAME)
        return resp

    @app.get("/", response_class=HTMLResponse)
    def runs_page(
        request: Request,
        mode: str = "",
        status: str = "",
        repo: str = "",
        limit: Annotated[int, Query(ge=1, le=200)] = 50,
    ) -> Response:
        if effective_api_token and not _is_authorized(request):
            return templates.TemplateResponse(
                request=request,
                name="runs.html",
                context={
                    "runs": [],
                    "summary": None,
                    "filters": {"mode": "", "status": "", "repo": ""},
                    "modes": [],
                    "statuses": [],
                    "jobs": [],
                    "auth_required": True,
                    "authorized": False,
                    "default_model": "",
                },
            )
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
                "jobs": worker.list_jobs(limit=10),
                "auth_required": bool(effective_api_token),
                "authorized": _is_authorized(request),
                "default_model": os.environ.get("CODE_REVIEW_LLM_MODEL", "").strip()
                or "gemini-3.5-flash-lite",
            },
        )

    @app.get("/runs/{run_id}", response_class=HTMLResponse)
    def run_detail_page(request: Request, run_id: int) -> Response:
        if effective_api_token and not _is_authorized(request):
            return RedirectResponse(url="/", status_code=303)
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
        request: Request,
        limit: Annotated[int, Query(ge=1, le=200)] = 50,
        mode: str | None = None,
        status: str | None = None,
        repo: str | None = None,
    ) -> dict[str, Any]:
        _require_auth(request)
        with _store_ctx() as store:
            runs = [
                _sanitize_run_summary(r)
                for r in store.list_runs(limit=limit, mode=mode, status=status, repo=repo)
            ]
        return {"runs": runs, "count": len(runs)}

    @app.get("/api/runs/{run_id}")
    def api_get_run(request: Request, run_id: int) -> dict[str, Any]:
        _require_auth(request)
        with _store_ctx() as store:
            raw = store.get_run_detail(run_id)
        if raw is None:
            raise HTTPException(status_code=404, detail=f"Run #{run_id} not found")
        detail = _sanitize_run_detail(raw)
        detail["quality_assessments"] = _order_assessments(detail.get("quality_assessments", []))
        detail["funnel"] = _compute_funnel(detail)
        detail["telemetry"] = _compute_telemetry(detail)
        return detail

    @app.post("/api/reviews/github", status_code=202)
    def api_trigger_github_review(
        request: Request,
        payload: LiveReviewRequest,
    ) -> dict[str, Any]:
        _check_csrf_origin(request)
        _require_auth(request)
        _check_rate_limit(request, scope="review", limit_val=review_rate_limit)
        assert payload.repo_full_name is not None and payload.pr_number is not None
        if not _is_repo_allowed(payload.repo_full_name):
            raise HTTPException(status_code=403, detail="Repository not allowed")
        eff_model = (payload.model or "").strip() or None
        if eff_model is None and payload.provider != "replay":
            eff_model = os.environ.get("CODE_REVIEW_LLM_MODEL", "").strip() or None
        spec = ReviewJobSpec(
            repo_full_name=payload.repo_full_name,
            pr_number=payload.pr_number,
            source="manual",
            mode=payload.mode,
            context_policy=payload.context_policy,
            provider_spec=payload.provider,
            model_name=eff_model,
            allow_external_llm=payload.allow_external_llm,
            publish=payload.publish,
            atomic_review=payload.atomic_review,
            allow_fork_prs=allow_fork_prs and payload.allow_fork_prs,
            requested_by="web-console",
        )
        try:
            job = worker.enqueue(spec)
        except WorkerQueueFullError as exc:
            raise HTTPException(status_code=503, detail=str(exc)) from exc
        return job.to_dict()

    @app.get("/api/jobs")
    def api_list_jobs(request: Request, limit: Annotated[int, Query(ge=1, le=100)] = 20) -> dict[str, Any]:
        _require_auth(request)
        jobs = worker.list_jobs(limit=limit)
        return {"jobs": jobs, "count": len(jobs)}

    @app.get("/api/jobs/{job_id}")
    def api_get_job(request: Request, job_id: str) -> dict[str, Any]:
        _require_auth(request)
        job = worker.get_job(job_id)
        if job is None:
            raise HTTPException(status_code=404, detail=f"Job {job_id} not found")
        return job

    @app.post("/api/findings/{finding_id}/feedback", status_code=201)
    def api_submit_feedback(
        request: Request,
        finding_id: int,
        payload: FeedbackCreateRequest,
    ) -> dict[str, Any]:
        _check_csrf_origin(request)
        _require_auth(request)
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
        request: Request,
        run_id: int,
        finding_id: int,
        feedback_label: Annotated[FeedbackLabel, Form()],
        reason_note: Annotated[str | None, Form(max_length=_MAX_REASON_NOTE_LEN)] = None,
        username: Annotated[str, Form(min_length=1, max_length=_MAX_USERNAME_LEN)] = "reviewer",
    ) -> Response:
        _check_csrf_origin(request)
        _require_auth(request)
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
        _check_rate_limit(request, scope="webhook", limit_val=webhook_rate_limit)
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

        if decision.repo_full_name and not _is_repo_allowed(decision.repo_full_name):
            if decision.event_id is not None:
                with _store_ctx() as store:
                    store.conn.execute(
                        "UPDATE WebhookEvent SET process_status = ?, status_note = ? WHERE event_id = ?",
                        (WebhookProcessStatus.IGNORED.value, "Repository not allowed", decision.event_id),
                    )
                    store.conn.commit()
            return JSONResponse(
                status_code=403,
                content={
                    "accepted": False,
                    "is_duplicate": decision.is_duplicate,
                    "process_status": WebhookProcessStatus.IGNORED.value,
                    "event_id": decision.event_id,
                    "repo_full_name": decision.repo_full_name,
                    "pr_number": decision.pr_number,
                    "head_sha": decision.head_sha,
                    "delivery_uuid": decision.delivery_uuid,
                    "reason": "Repository not allowed",
                },
            )

        job_id: str | None = None
        if (
            webhook_autorun
            and decision.accepted
            and not decision.is_duplicate
            and decision.pr_number is not None
        ):
            wh_provider = os.environ.get("CODE_REVIEW_LLM_PROVIDER", "auto").strip() or "auto"
            wh_model = os.environ.get("CODE_REVIEW_LLM_MODEL", "").strip() or None
            wh_ext_raw = os.environ.get("CODE_REVIEW_LLM_ALLOW_EXTERNAL_LLM", "").strip().lower()
            if wh_ext_raw in ("1", "true", "yes"):
                wh_allow_ext = True
            elif wh_ext_raw in ("0", "false", "no"):
                wh_allow_ext = False
            else:
                wh_allow_ext = any(
                    bool(os.environ.get(k, "").strip())
                    for k in ("GEMINI_API_KEY", "GROQ_API_KEY", "CEREBRAS_API_KEY", "OPENROUTER_API_KEY")
                )
            wh_publish = os.environ.get("CODE_REVIEW_LLM_WEBHOOK_PUBLISH", "").strip().lower() in (
                "1",
                "true",
                "yes",
            )
            try:
                job = worker.enqueue(
                    ReviewJobSpec(
                        repo_full_name=decision.repo_full_name,
                        pr_number=decision.pr_number,
                        source="webhook",
                        mode=ExecutionMode.D_HYBRID if wh_allow_ext else ExecutionMode.A_STATIC,
                        context_policy=ContextPolicy.DIFF_AST_INTENT,
                        provider_spec=wh_provider,
                        model_name=wh_model,
                        allow_external_llm=wh_allow_ext,
                        publish=wh_publish,
                        atomic_review=True,
                        allow_fork_prs=allow_fork_prs,
                        event_id=decision.event_id,
                        head_sha=decision.head_sha,
                        requested_by="github-webhook",
                    )
                )
                job_id = job.job_id
            except WorkerQueueFullError:
                job_id = None

        status_code = 202 if decision.accepted and not decision.is_duplicate else 200
        resp_body: dict[str, Any] = {
            "accepted": decision.accepted,
            "is_duplicate": decision.is_duplicate,
            "process_status": decision.process_status.value,
            "event_id": decision.event_id,
            "repo_full_name": decision.repo_full_name,
            "pr_number": decision.pr_number,
            "head_sha": decision.head_sha,
            "delivery_uuid": decision.delivery_uuid,
            "reason": decision.reason,
        }
        if job_id is not None:
            resp_body["job_id"] = job_id
        return JSONResponse(status_code=status_code, content=resp_body)

    return app
