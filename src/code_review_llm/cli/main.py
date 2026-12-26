from __future__ import annotations

import json
import os
from datetime import UTC, datetime, timedelta
from enum import StrEnum
from pathlib import Path
from typing import Annotated
from urllib.parse import urlparse
from urllib.request import url2pathname

import typer

from code_review_llm.config_paths import load_dotenv_if_present
from code_review_llm.db import ReviewStore, init_schema, open_connection
from code_review_llm.domain import (
    ArtifactType,
    ContextPolicy,
    ExecutionMode,
    ReviewPolicy,
    ReviewRequest,
    RunStatus,
)
from code_review_llm.ingest import GitHubClient, InputRejectedError, ingest_github_pr, ingest_local_repo
from code_review_llm.llm import LLMProvider, build_provider_from_spec
from code_review_llm.pipeline import OrchestratorConfig, ReviewOrchestrator, save_review_run
from code_review_llm.repo_config import (
    apply_repo_config,
    load_github_repo_config,
    load_local_repo_config,
)
from code_review_llm.reporters import (
    GitHubPublisher,
    redact_run_detail_dict,
    render_json_report,
    render_markdown_report,
    render_sarif_report,
    write_report_file,
)

app = typer.Typer(name="code-review-llm", help="Hybrid static + LLM Python PR code reviewer.")


class ReportFormat(StrEnum):
    JSON = "json"
    MD = "md"
    SARIF = "sarif"


def _build_provider(provider_name: str) -> LLMProvider | None:
    try:
        return build_provider_from_spec(provider_name)
    except ValueError as exc:
        raise typer.BadParameter(str(exc)) from exc


def _delete_local_artifact(storage_uri: str, allowed_root: Path | None = None) -> bool:
    if storage_uri.startswith("file://"):
        parsed = urlparse(storage_uri)
        raw = url2pathname(parsed.path)
    else:
        raw = storage_uri
    target = Path(raw)
    if target.is_symlink():
        return False
    if allowed_root is not None:
        try:
            if not target.resolve(strict=False).is_relative_to(allowed_root.resolve()):
                return False
        except OSError:
            return False
    if not target.exists():
        return True
    if target.is_dir():
        return False
    os.unlink(target)
    return True


@app.command("init-db")
def init_db_cmd(
    db: Annotated[str, typer.Option("--db", help="SQLite database path")] = "code_review_llm.db",
) -> None:
    conn = open_connection(db)
    try:
        init_schema(conn)
    finally:
        conn.close()
    typer.echo(f"Initialized database at {db}")


@app.command("review")
def review_cmd(
    repo_path: Annotated[str, typer.Argument(help="Path to local git repository")] = ".",
    base: Annotated[str, typer.Option("--base", help="Base git ref")] = "HEAD~1",
    head: Annotated[str, typer.Option("--head", help="Head git ref")] = "HEAD",
    working_tree: Annotated[bool, typer.Option("--working-tree", help="Review uncommitted diff")] = False,
    mode: Annotated[ExecutionMode, typer.Option("--mode", help="Execution mode")] = ExecutionMode.D_HYBRID,
    context_policy: Annotated[
        ContextPolicy, typer.Option("--context-policy", help="Context policy")
    ] = ContextPolicy.DIFF_AST_INTENT,
    provider: Annotated[str, typer.Option("--provider", help="LLM provider name")] = "replay",
    model: Annotated[str | None, typer.Option("--model", help="Model ID")] = None,
    allow_external_llm: Annotated[
        bool, typer.Option("--allow-external-llm", help="Allow outbound API calls")
    ] = False,
    no_verify: Annotated[bool, typer.Option("--no-verify", help="Disable verification filter")] = False,
    max_files: Annotated[int, typer.Option("--max-files", min=1)] = 10,
    max_diff_lines: Annotated[int, typer.Option("--max-diff-lines", min=1)] = 800,
    max_input_tokens: Annotated[int, typer.Option("--max-input-tokens", min=0)] = 12000,
    max_llm_calls: Annotated[int, typer.Option("--max-llm-calls", min=0)] = 6,
    timeout: Annotated[int, typer.Option("--timeout", min=1)] = 300,
    exclude: Annotated[list[str] | None, typer.Option("--exclude", help="Exclude path globs")] = None,
    db: Annotated[str, typer.Option("--db", help="SQLite database path")] = "code_review_llm.db",
    report_format: Annotated[ReportFormat, typer.Option("--format", help="Output report format")] = (
        ReportFormat.JSON
    ),
    output: Annotated[str | None, typer.Option("--output", help="Write report file")] = None,
    json_out: Annotated[bool, typer.Option("--json-out", help="Print JSON report to stdout")] = False,
) -> None:
    load_dotenv_if_present()
    effective_model = model
    if effective_model is None and provider.strip().lower() != "replay":
        effective_model = os.environ.get("CODE_REVIEW_LLM_MODEL", "").strip() or None
    policy = ReviewPolicy(
        max_files_limit=max_files,
        max_diff_lines=max_diff_lines,
        max_input_tokens=max_input_tokens,
        max_llm_calls=max_llm_calls,
        timeout_seconds=timeout,
        allow_external_llm=allow_external_llm,
        exclude_globs=exclude or [],
    )
    repo_cfg, cfg_warn = load_local_repo_config(Path(repo_path))
    if cfg_warn:
        typer.echo(f"Warning: {cfg_warn}", err=True)
    policy, disabled_rules, severity_overrides = apply_repo_config(policy, repo_cfg)
    try:
        ingest = ingest_local_repo(
            Path(repo_path),
            base_ref=base,
            head_ref=head,
            include_working_tree=working_tree,
            policy=policy,
        )
    except InputRejectedError as exc:
        typer.echo(f"Input rejected: {exc}", err=True)
        raise typer.Exit(code=2) from exc

    enable_verify = not no_verify
    if enable_verify and repo_cfg is not None and repo_cfg.enable_verification is not None:
        enable_verify = repo_cfg.enable_verification
    llm_provider = None if mode == ExecutionMode.A_STATIC else _build_provider(provider)
    orchestrator = ReviewOrchestrator(
        provider=llm_provider,
        config=OrchestratorConfig(
            enable_verification=enable_verify,
            disabled_rules=disabled_rules or None,
            severity_overrides=severity_overrides or None,
        ),
    )
    request = ReviewRequest(
        repo_full_name=ingest.snapshot.repo_full_name,
        execution_mode=mode,
        context_policy=context_policy,
        policy=policy,
        llm_model_name=effective_model,
    )
    report = orchestrator.run(ingest, request)

    if report_format == ReportFormat.MD:
        rendered_out = render_markdown_report(report)
        artifact_type = ArtifactType.REPORT_MD
    elif report_format == ReportFormat.SARIF:
        rendered_out = render_sarif_report(report)
        artifact_type = ArtifactType.REPORT_SARIF
    else:
        rendered_out = render_json_report(report)
        artifact_type = ArtifactType.REPORT_JSON

    if db and db.lower() != "none":
        conn = open_connection(db)
        try:
            init_schema(conn)
            store = ReviewStore(conn)
            report = save_review_run(store, request, report)
            if report_format == ReportFormat.JSON:
                rendered_out = render_json_report(report)
            if output:
                write_report_file(
                    rendered_out,
                    Path(output),
                    artifact_type=artifact_type,
                    store=store,
                    run_id=report.run_id,
                )
        finally:
            conn.close()
    elif output:
        write_report_file(rendered_out, Path(output), artifact_type=artifact_type)

    if json_out:
        typer.echo(render_json_report(report))
    else:
        typer.echo(
            f"Run #{report.run_id or '-'} [{report.execution_mode.value}] "
            f"status={report.run_status.value} findings={len(report.findings)}"
        )

    if report.run_status == RunStatus.FAILED:
        raise typer.Exit(code=1)


@app.command("history")
def history_cmd(
    db: Annotated[str, typer.Option("--db", help="SQLite database path")] = "code_review_llm.db",
    limit: Annotated[int, typer.Option("--limit", min=1)] = 20,
    json_out: Annotated[bool, typer.Option("--json-out", help="Print JSON output")] = False,
) -> None:
    conn = open_connection(db)
    try:
        init_schema(conn)
        runs = ReviewStore(conn).list_runs(limit=limit)
    finally:
        conn.close()
    if json_out:
        typer.echo(json.dumps(runs, indent=2))
        return
    if not runs:
        typer.echo("No review runs recorded.")
        return
    for r in runs:
        typer.echo(
            f"#{r['run_id']} {r['repo_full_name']} [{r['execution_mode']}] "
            f"status={r['run_status']} findings={r['finding_count']}"
        )


@app.command("export")
def export_cmd(
    run_id: Annotated[int, typer.Argument(help="Review run ID")],
    db: Annotated[str, typer.Option("--db", help="SQLite database path")] = "code_review_llm.db",
    output: Annotated[str | None, typer.Option("--output", help="Output JSON file path")] = None,
) -> None:
    conn = open_connection(db)
    try:
        init_schema(conn)
        detail = ReviewStore(conn).get_run_detail(run_id)
    finally:
        conn.close()
    if detail is None:
        typer.echo(f"Run #{run_id} not found", err=True)
        raise typer.Exit(code=1)
    payload = json.dumps(redact_run_detail_dict(detail), indent=2)
    if output:
        out_path = Path(output)
        out_path.parent.mkdir(parents=True, exist_ok=True)
        out_path.write_text(payload, encoding="utf-8")
        typer.echo(f"Exported run #{run_id} to {output}")
    else:
        typer.echo(payload)


@app.command("purge")
def purge_cmd(
    db: Annotated[str, typer.Option("--db", help="SQLite database path")] = "code_review_llm.db",
    days_offset: Annotated[int, typer.Option("--days-offset", help="Advance clock by N days")] = 0,
) -> None:
    conn = open_connection(db)
    allowed_root = Path(db).resolve().parent
    try:
        init_schema(conn)
        now = datetime.now(UTC) + timedelta(days=days_offset)
        counts = ReviewStore(conn).purge_expired_artifacts(
            now, lambda uri: _delete_local_artifact(uri, allowed_root=allowed_root)
        )
    finally:
        conn.close()
    typer.echo(json.dumps(counts, indent=2))


@app.command("review-pr")
def review_pr_cmd(
    repo_full_name: Annotated[str, typer.Argument(help="GitHub owner/repo")],
    pr_number: Annotated[int, typer.Argument(help="Pull request number", min=1)],
    mode: Annotated[ExecutionMode, typer.Option("--mode", help="Execution mode")] = ExecutionMode.D_HYBRID,
    context_policy: Annotated[
        ContextPolicy, typer.Option("--context-policy", help="Context policy")
    ] = ContextPolicy.DIFF_AST_INTENT,
    provider: Annotated[str, typer.Option("--provider", help="LLM provider name")] = "replay",
    model: Annotated[str | None, typer.Option("--model", help="Model ID")] = None,
    allow_external_llm: Annotated[
        bool, typer.Option("--allow-external-llm", help="Allow outbound API calls")
    ] = False,
    no_verify: Annotated[bool, typer.Option("--no-verify", help="Disable verification filter")] = False,
    allow_fork_prs: Annotated[
        bool, typer.Option("--allow-fork-prs", help="Allow reviewing fork PRs")
    ] = False,
    publish: Annotated[bool, typer.Option("--publish", help="Publish review comments to GitHub")] = False,
    atomic_review: Annotated[
        bool,
        typer.Option(
            "--atomic-review/--no-atomic-review",
            help="Publish summary and inline comments as one atomic GitHub PR review",
        ),
    ] = True,
    repo_config: Annotated[
        bool,
        typer.Option(
            "--repo-config/--no-repo-config",
            help="Load .code-review-llm.yaml from the target repository",
        ),
    ] = False,
    max_files: Annotated[int, typer.Option("--max-files", min=1)] = 10,
    max_diff_lines: Annotated[int, typer.Option("--max-diff-lines", min=1)] = 800,
    max_input_tokens: Annotated[int, typer.Option("--max-input-tokens", min=0)] = 12000,
    max_llm_calls: Annotated[int, typer.Option("--max-llm-calls", min=0)] = 6,
    timeout: Annotated[int, typer.Option("--timeout", min=1)] = 300,
    exclude: Annotated[list[str] | None, typer.Option("--exclude", help="Exclude path globs")] = None,
    db: Annotated[str, typer.Option("--db", help="SQLite database path")] = "code_review_llm.db",
    report_format: Annotated[ReportFormat, typer.Option("--format", help="Output report format")] = (
        ReportFormat.JSON
    ),
    output: Annotated[str | None, typer.Option("--output", help="Write report file")] = None,
    json_out: Annotated[bool, typer.Option("--json-out", help="Print JSON report to stdout")] = False,
) -> None:
    load_dotenv_if_present()
    effective_model = model
    if effective_model is None and provider.strip().lower() != "replay":
        effective_model = os.environ.get("CODE_REVIEW_LLM_MODEL", "").strip() or None
    policy = ReviewPolicy(
        max_files_limit=max_files,
        max_diff_lines=max_diff_lines,
        max_input_tokens=max_input_tokens,
        max_llm_calls=max_llm_calls,
        timeout_seconds=timeout,
        allow_external_llm=allow_external_llm,
        auto_publish_pr=publish,
        exclude_globs=exclude or [],
    )
    gh_client = GitHubClient()
    repo_cfg = None
    if repo_config:
        try:
            pr_meta_raw = gh_client.get_pull_request(repo_full_name, pr_number)
            base_ref_sha = str(((pr_meta_raw.get("base") or {}).get("sha")) or "HEAD")
            repo_cfg, cfg_warn = load_github_repo_config(gh_client, repo_full_name, base_ref_sha)
            if cfg_warn:
                typer.echo(f"Warning: {cfg_warn}", err=True)
        except Exception:
            repo_cfg = None
    policy, disabled_rules, severity_overrides = apply_repo_config(policy, repo_cfg)
    try:
        ingest, meta = ingest_github_pr(
            repo_full_name,
            pr_number,
            client=gh_client,
            policy=policy,
            allow_fork_prs=allow_fork_prs,
        )
    except InputRejectedError as exc:
        typer.echo(f"Input rejected: {exc}", err=True)
        raise typer.Exit(code=2) from exc

    enable_verify = not no_verify
    if enable_verify and repo_cfg is not None and repo_cfg.enable_verification is not None:
        enable_verify = repo_cfg.enable_verification
    eff_atomic = atomic_review
    if repo_cfg is not None and repo_cfg.atomic_review is not None:
        eff_atomic = repo_cfg.atomic_review
    llm_provider = None if mode == ExecutionMode.A_STATIC else _build_provider(provider)
    orchestrator = ReviewOrchestrator(
        provider=llm_provider,
        config=OrchestratorConfig(
            enable_verification=enable_verify,
            disabled_rules=disabled_rules or None,
            severity_overrides=severity_overrides or None,
        ),
    )
    request = ReviewRequest(
        repo_full_name=ingest.snapshot.repo_full_name,
        execution_mode=mode,
        context_policy=context_policy,
        policy=policy,
        llm_model_name=effective_model,
    )
    report = orchestrator.run(ingest, request)

    if report_format == ReportFormat.MD:
        rendered_out = render_markdown_report(report)
        artifact_type = ArtifactType.REPORT_MD
    elif report_format == ReportFormat.SARIF:
        rendered_out = render_sarif_report(report)
        artifact_type = ArtifactType.REPORT_SARIF
    else:
        rendered_out = render_json_report(report)
        artifact_type = ArtifactType.REPORT_JSON

    publisher = GitHubPublisher()
    if db and db.lower() != "none":
        conn = open_connection(db)
        try:
            init_schema(conn)
            store = ReviewStore(conn)
            report = save_review_run(
                store,
                request,
                report,
                pr_source_branch=meta.source_branch,
                pr_target_branch=meta.target_branch,
                pr_status=meta.pr_status,
            )
            if report_format == ReportFormat.JSON:
                rendered_out = render_json_report(report)
            if output:
                write_report_file(
                    rendered_out,
                    Path(output),
                    artifact_type=artifact_type,
                    store=store,
                    run_id=report.run_id,
                )
            if publish:
                publisher.publish_report(
                    report,
                    gh_client,
                    store=store,
                    auto_publish_pr=True,
                    atomic_review=eff_atomic,
                )
        finally:
            conn.close()
    else:
        if output:
            write_report_file(rendered_out, Path(output), artifact_type=artifact_type)
        if publish:
            publisher.publish_report(
                report,
                gh_client,
                auto_publish_pr=True,
                atomic_review=eff_atomic,
            )

    if json_out:
        typer.echo(render_json_report(report))
    else:
        typer.echo(
            f"PR {repo_full_name}#{pr_number} Run #{report.run_id or '-'} [{report.execution_mode.value}] "
            f"status={report.run_status.value} findings={len(report.findings)}"
        )

    if report.run_status == RunStatus.FAILED:
        raise typer.Exit(code=1)


@app.command("serve")
def serve_cmd(
    db: Annotated[str, typer.Option("--db", help="SQLite database path")] = "code_review_llm.db",
    host: Annotated[str, typer.Option("--host", help="Bind host")] = "127.0.0.1",
    port: Annotated[int, typer.Option("--port", min=1, max=65535, help="Bind port")] = 8000,
    webhook_secret: Annotated[
        str | None, typer.Option("--webhook-secret", help="GitHub webhook secret")
    ] = None,
    allow_fork_prs: Annotated[
        bool, typer.Option("--allow-fork-prs", help="Allow webhook processing for fork PRs")
    ] = False,
    api_token: Annotated[
        str | None,
        typer.Option("--api-token", help="Bearer/cookie operator token for mutating UI/API routes"),
    ] = None,
    webhook_autorun: Annotated[
        bool | None,
        typer.Option(
            "--webhook-autorun/--no-webhook-autorun",
            help="Automatically execute reviews asynchronously when webhooks arrive",
        ),
    ] = None,
    allowed_repos: Annotated[
        str | None,
        typer.Option(
            "--allowed-repos",
            help="Comma-separated owner/repo allowlist for GitHub reviews and webhooks",
        ),
    ] = None,
    trusted_proxies: Annotated[
        str | None,
        typer.Option(
            "--trusted-proxies",
            help="Comma-separated proxy IPs/CIDRs/hosts allowed to supply X-Forwarded-For/X-Real-IP",
        ),
    ] = None,
) -> None:
    import os

    import uvicorn

    from code_review_llm.web import create_app

    load_dotenv_if_present()

    parsed_allowed = (
        [r.strip() for r in allowed_repos.split(",") if r.strip()] if allowed_repos is not None else None
    )
    raw_proxies = (
        trusted_proxies
        if trusted_proxies is not None
        else os.environ.get("CODE_REVIEW_LLM_TRUSTED_PROXIES", "")
    )
    parsed_proxies = [p.strip() for p in raw_proxies.split(",") if p.strip()]
    web_app = create_app(
        db_path=db,
        webhook_secret=webhook_secret,
        allow_fork_prs=allow_fork_prs,
        api_token=api_token,
        enable_webhook_worker=webhook_autorun,
        allowed_repos=parsed_allowed,
        trusted_proxies=parsed_proxies,
    )
    uvicorn_forwarded_ips: str | list[str] = parsed_proxies if parsed_proxies else "127.0.0.1"
    uvicorn.run(
        web_app,
        host=host,
        port=port,
        proxy_headers=bool(parsed_proxies),
        forwarded_allow_ips=uvicorn_forwarded_ips,
    )
