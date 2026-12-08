from __future__ import annotations

import argparse
import hashlib
import sqlite3
import time
from collections import Counter
from datetime import UTC, datetime
from pathlib import Path
from typing import Literal

from pydantic import BaseModel

from code_review_llm.analyzers import DifferentialStaticEngine, StaticToolOutput
from code_review_llm.diff import ParsedFileDiff
from code_review_llm.domain import (
    CallStatus,
    ContextPolicy,
    ExecutionMode,
    ReviewPolicy,
    ReviewReport,
    ReviewRequest,
    RunStatus,
    UsageSource,
)
from code_review_llm.ingest import IngestResult, ingest_snapshot_pair
from code_review_llm.llm import (
    GeminiProvider,
    LLMProvider,
    OpenAICompatProvider,
    ProviderResponse,
    ReplayProvider,
)
from code_review_llm.pipeline import OrchestratorConfig, ReviewOrchestrator
from evaluation.metrics import SampleEvalRecord
from evaluation.validate_dataset import (
    DatasetManifest,
    ManifestEntry,
    SampleGroundTruth,
    SampleInputMetadata,
)

_CHECKPOINT_SQL = """
CREATE TABLE IF NOT EXISTS eval_checkpoints (
    experiment_id TEXT NOT NULL,
    sample_id TEXT NOT NULL,
    execution_mode TEXT NOT NULL,
    context_policy TEXT NOT NULL,
    verify_enabled INTEGER NOT NULL,
    repeat_idx INTEGER NOT NULL DEFAULT 1,
    model_name TEXT NOT NULL,
    run_status TEXT NOT NULL,
    latency_ms REAL NOT NULL,
    llm_calls INTEGER NOT NULL,
    input_tokens INTEGER NOT NULL,
    output_tokens INTEGER NOT NULL,
    usage_source TEXT NOT NULL,
    report_json TEXT NOT NULL,
    created_at TEXT NOT NULL,
    PRIMARY KEY (experiment_id, sample_id, execution_mode, context_policy, verify_enabled, repeat_idx)
);

CREATE TABLE IF NOT EXISTS llm_response_cache (
    prompt_hash TEXT NOT NULL,
    model_name TEXT NOT NULL,
    schema_name TEXT NOT NULL,
    temperature REAL NOT NULL,
    max_output_tokens INTEGER NOT NULL,
    repeat_idx INTEGER NOT NULL DEFAULT 1,
    call_status TEXT NOT NULL,
    resolved_model_name TEXT NOT NULL,
    raw_text TEXT NOT NULL,
    input_tokens INTEGER NULL,
    output_tokens INTEGER NULL,
    usage_source TEXT NOT NULL,
    latency_ms INTEGER NOT NULL,
    error_detail TEXT NULL,
    retryable INTEGER NOT NULL,
    created_at TEXT NOT NULL,
    PRIMARY KEY (prompt_hash, model_name, schema_name, temperature, max_output_tokens, repeat_idx)
);
"""


def _open_eval_db(db_path: Path | str) -> sqlite3.Connection:
    target = str(db_path)
    if target != ":memory:":
        Path(target).parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(target, check_same_thread=False)
    conn.row_factory = sqlite3.Row
    if target != ":memory:":
        conn.execute("PRAGMA journal_mode = WAL;")
        conn.execute("PRAGMA synchronous = NORMAL;")
    conn.execute("PRAGMA busy_timeout = 5000;")
    conn.executescript(_CHECKPOINT_SQL)
    return conn


class DeterministicStaticEngine(DifferentialStaticEngine):
    def analyze(
        self,
        parsed_files: list[ParsedFileDiff],
        base_contents: dict[str, str],
        head_contents: dict[str, str],
    ) -> StaticToolOutput:
        out = super().analyze(parsed_files, base_contents, head_contents)
        sorted_cands = sorted(
            out.candidates,
            key=lambda c: (
                c.file_path,
                c.start_line,
                c.end_line,
                c.source_type.value,
                c.rule_code or "",
                c.title,
                c.raw_message,
            ),
        )
        return StaticToolOutput(candidates=sorted_cands, errors=list(out.errors))


class CachingReplayProvider:
    def __init__(
        self,
        cache_db: Path | str,
        inner: LLMProvider | None = None,
        read_only: bool = False,
        repeat_idx: int = 1,
    ) -> None:
        if repeat_idx < 1:
            raise ValueError("repeat_idx must be >= 1")
        self.conn = _open_eval_db(cache_db)
        self.inner = inner
        self.read_only = read_only
        self.repeat_idx = repeat_idx
        self.provider_name = inner.provider_name if (inner is not None and not read_only) else "replay"
        self.cache_hits = 0
        self.upstream_calls = 0
        self.replayed_latency_ms = 0.0

    def close(self) -> None:
        self.conn.close()

    def consume_replayed_latency_ms(self) -> float:
        val = self.replayed_latency_ms
        self.replayed_latency_ms = 0.0
        return val

    def generate_structured(
        self,
        system_prompt: str,
        user_prompt: str,
        schema_cls: type[BaseModel],
        model_name: str,
        temperature: float = 0.1,
        max_output_tokens: int = 4096,
        timeout_seconds: int = 60,
    ) -> ProviderResponse:
        p_hash = hashlib.sha256(f"{system_prompt}\n{user_prompt}".encode()).hexdigest()
        s_name = schema_cls.__name__
        temp_key = round(float(temperature), 6)
        tok_key = int(max_output_tokens)

        t_hit = time.perf_counter()
        row = self.conn.execute(
            """SELECT call_status, resolved_model_name, raw_text, input_tokens, output_tokens,
                      usage_source, latency_ms, error_detail, retryable
               FROM llm_response_cache
               WHERE prompt_hash = ? AND model_name = ? AND schema_name = ?
                 AND temperature = ? AND max_output_tokens = ? AND repeat_idx = ?""",
            (p_hash, model_name, s_name, temp_key, tok_key, self.repeat_idx),
        ).fetchone()
        if row is not None:
            self.cache_hits += 1
            raw_text = str(row["raw_text"])
            status = CallStatus(str(row["call_status"]))
            parsed = (
                schema_cls.model_validate_json(raw_text)
                if status == CallStatus.SUCCESS and raw_text
                else None
            )
            cached_ms = int(row["latency_ms"])
            lookup_ms = (time.perf_counter() - t_hit) * 1000.0
            self.replayed_latency_ms += max(0.0, float(cached_ms) - lookup_ms)
            return ProviderResponse(
                call_status=status,
                resolved_model_name=str(row["resolved_model_name"]),
                parsed=parsed,
                raw_text=raw_text,
                input_tokens=int(row["input_tokens"]) if row["input_tokens"] is not None else None,
                output_tokens=int(row["output_tokens"]) if row["output_tokens"] is not None else None,
                usage_source=UsageSource(str(row["usage_source"])),
                latency_ms=cached_ms,
                error_detail=str(row["error_detail"]) if row["error_detail"] is not None else None,
                retryable=bool(row["retryable"]),
            )

        if self.read_only or self.inner is None:
            raise RuntimeError(
                f"Cache miss in read-only replay mode for {s_name} ({p_hash[:12]}, repeat={self.repeat_idx})"
            )

        self.upstream_calls += 1
        resp = self.inner.generate_structured(
            system_prompt=system_prompt,
            user_prompt=user_prompt,
            schema_cls=schema_cls,
            model_name=model_name,
            temperature=temperature,
            max_output_tokens=max_output_tokens,
            timeout_seconds=timeout_seconds,
        )
        if resp.call_status == CallStatus.SUCCESS and resp.raw_text:
            with self.conn:
                self.conn.execute(
                    """INSERT OR REPLACE INTO llm_response_cache (
                        prompt_hash, model_name, schema_name, temperature, max_output_tokens, repeat_idx,
                        call_status, resolved_model_name, raw_text, input_tokens, output_tokens,
                        usage_source, latency_ms, error_detail, retryable, created_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                    (
                        p_hash,
                        model_name,
                        s_name,
                        temp_key,
                        tok_key,
                        self.repeat_idx,
                        resp.call_status.value,
                        resp.resolved_model_name,
                        resp.raw_text,
                        resp.input_tokens,
                        resp.output_tokens,
                        resp.usage_source.value,
                        resp.latency_ms,
                        resp.error_detail,
                        int(resp.retryable),
                        datetime.now(UTC).isoformat(),
                    ),
                )
        return resp


class CheckpointStore:
    def __init__(self, db_path: Path | str) -> None:
        self.conn = _open_eval_db(db_path)

    def close(self) -> None:
        self.conn.close()

    def get(
        self,
        experiment_id: str,
        sample_id: str,
        mode: ExecutionMode,
        context_policy: ContextPolicy,
        verify_enabled: bool,
        repeat_idx: int = 1,
    ) -> tuple[ReviewReport, float] | None:
        row = self.conn.execute(
            """SELECT report_json, latency_ms FROM eval_checkpoints
               WHERE experiment_id = ? AND sample_id = ? AND execution_mode = ?
                 AND context_policy = ? AND verify_enabled = ? AND repeat_idx = ?""",
            (experiment_id, sample_id, mode.value, context_policy.value, int(verify_enabled), repeat_idx),
        ).fetchone()
        if row is None:
            return None
        report = ReviewReport.model_validate_json(str(row["report_json"]))
        return report, float(row["latency_ms"])

    def save(
        self,
        experiment_id: str,
        sample_id: str,
        mode: ExecutionMode,
        context_policy: ContextPolicy,
        verify_enabled: bool,
        model_name: str,
        report: ReviewReport,
        latency_ms: float,
        repeat_idx: int = 1,
    ) -> None:
        in_tok, out_tok, u_src = _summarize_usage(report)
        with self.conn:
            self.conn.execute(
                """INSERT OR REPLACE INTO eval_checkpoints (
                    experiment_id, sample_id, execution_mode, context_policy, verify_enabled, repeat_idx,
                    model_name, run_status, latency_ms, llm_calls, input_tokens, output_tokens,
                    usage_source, report_json, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                (
                    experiment_id,
                    sample_id,
                    mode.value,
                    context_policy.value,
                    int(verify_enabled),
                    repeat_idx,
                    model_name,
                    report.run_status.value,
                    float(latency_ms),
                    len(report.invocations),
                    in_tok,
                    out_tok,
                    u_src.value,
                    report.model_dump_json(),
                    datetime.now(UTC).isoformat(),
                ),
            )


def _summarize_usage(report: ReviewReport) -> tuple[int, int, UsageSource]:
    if not report.invocations:
        return 0, 0, UsageSource.NONE
    in_tok = sum(i.input_tokens for i in report.invocations if i.input_tokens is not None)
    out_tok = sum(i.output_tokens for i in report.invocations if i.output_tokens is not None)
    sources = {i.usage_source for i in report.invocations}
    if UsageSource.ACTUAL in sources and UsageSource.ESTIMATED not in sources:
        src = UsageSource.ACTUAL
    elif UsageSource.ESTIMATED in sources:
        src = UsageSource.ESTIMATED
    else:
        src = UsageSource.NONE
    return in_tok, out_tok, src


def _load_tree_files(root_dir: Path) -> dict[str, str]:
    if not root_dir.is_dir():
        return {}
    out: dict[str, str] = {}
    for fpath in sorted(root_dir.rglob("*")):
        if fpath.is_file():
            rel = fpath.relative_to(root_dir).as_posix()
            out[rel] = fpath.read_text(encoding="utf-8")
    return out


def load_dataset_sample_ingest(
    dataset_dir: Path,
    sample_id: str,
    policy: ReviewPolicy | None = None,
) -> tuple[IngestResult, SampleInputMetadata]:
    in_dir = dataset_dir / "input" / sample_id
    meta = SampleInputMetadata.model_validate_json((in_dir / "metadata.json").read_text(encoding="utf-8"))
    diff_text = (in_dir / "diff.patch").read_text(encoding="utf-8")
    base_files = _load_tree_files(in_dir / "base")
    head_files = _load_tree_files(in_dir / "head")
    ingest = ingest_snapshot_pair(
        repo_full_name=meta.repo,
        base_files=base_files,
        head_files=head_files,
        diff_text=diff_text,
        base_sha=meta.base_sha,
        head_sha=meta.head_sha,
        policy=policy or ReviewPolicy(max_files_limit=20, max_diff_lines=1000),
        pr_title=meta.pr_title,
        pr_description=meta.pr_description,
    )
    return ingest, meta


def _load_ground_truth(dataset_dir: Path, sample_id: str) -> SampleGroundTruth:
    gt_path = dataset_dir / "ground_truth" / f"{sample_id}.json"
    return SampleGroundTruth.model_validate_json(gt_path.read_text(encoding="utf-8"))


def _build_record(
    entry: ManifestEntry,
    gt: SampleGroundTruth,
    report: ReviewReport,
    latency_ms: float,
    repeat_idx: int = 1,
) -> SampleEvalRecord:
    in_tok, out_tok, u_src = _summarize_usage(report)
    cand_counts = dict(Counter(c.filter_status.value for c in report.candidates))
    cand_counts["total_candidates"] = len(report.candidates)
    cand_counts["final_findings"] = len(report.findings)
    return SampleEvalRecord(
        sample_id=entry.sample_id,
        split=entry.split,
        origin=entry.origin,
        diff_size_stratum=entry.diff_size_stratum,
        is_negative=gt.is_negative,
        run_status=report.run_status,
        is_full_coverage=report.is_full_coverage,
        latency_ms=latency_ms,
        llm_calls=len(report.invocations),
        input_tokens=in_tok,
        output_tokens=out_tok,
        usage_source=u_src,
        predictions=tuple(report.findings),
        gold_defects=tuple(gt.defects),
        candidate_counts=cand_counts,
        cluster_id=entry.sample_id,
        repeat_idx=repeat_idx,
    )


def _should_reuse_checkpoint(
    report: ReviewReport,
    retry_failed: bool,
    retry_partial: bool,
) -> bool:
    if report.run_status == RunStatus.COMPLETED:
        return True
    if report.run_status == RunStatus.FAILED:
        return not retry_failed
    if retry_partial:
        return False
    has_llm_error = any(inv.call_status != CallStatus.SUCCESS for inv in report.invocations) or (
        (report.termination_reason or "").startswith("LLM review failed")
    )
    if retry_failed and has_llm_error:
        return False
    return True


def build_provider(provider_name: str) -> LLMProvider | None:
    low = provider_name.strip().lower()
    if low in ("", "none"):
        return None
    if low == "replay":
        return ReplayProvider()
    if low == "gemini":
        return GeminiProvider()
    if low == "groq":
        return OpenAICompatProvider(
            provider_name="groq",
            base_url="https://api.groq.com/openai/v1",
            env_var="GROQ_API_KEY",
        )
    if low == "openrouter":
        return OpenAICompatProvider(
            provider_name="openrouter",
            base_url="https://openrouter.ai/api/v1",
            env_var="OPENROUTER_API_KEY",
        )
    if low == "cerebras":
        return OpenAICompatProvider(
            provider_name="cerebras",
            base_url="https://api.cerebras.ai/v1",
            env_var="CEREBRAS_API_KEY",
        )
    raise ValueError(f"Unknown provider: {provider_name}")


def run_experiment(
    dataset_dir: Path,
    checkpoint_db: Path,
    experiment_id: str,
    mode: ExecutionMode,
    context_policy: ContextPolicy = ContextPolicy.DIFF_AST_INTENT,
    verify_enabled: bool = True,
    provider: LLMProvider | None = None,
    model_name: str | None = None,
    split: Literal["dev", "test", "all"] = "test",
    policy: ReviewPolicy | None = None,
    force: bool = False,
    limit: int | None = None,
    rpm_limit: int = 12,
    max_retries: int = 2,
    repeat_idx: int = 1,
    retry_failed: bool = True,
    retry_partial: bool = False,
    static_engine: DifferentialStaticEngine | None = None,
) -> list[SampleEvalRecord]:
    if repeat_idx < 1:
        raise ValueError("repeat_idx must be >= 1")
    manifest = DatasetManifest.model_validate_json(
        (dataset_dir / "manifest.json").read_text(encoding="utf-8")
    )
    selected = [e for e in manifest.samples if split == "all" or e.split == split]
    selected.sort(key=lambda e: e.sample_id)
    if limit is not None:
        selected = selected[: max(0, limit)]

    eff_policy = policy or ReviewPolicy(max_files_limit=20, max_diff_lines=1000)
    eff_context = ContextPolicy.NOT_APPLICABLE if mode == ExecutionMode.A_STATIC else context_policy
    eff_model = model_name or ("none" if mode == ExecutionMode.A_STATIC else "default")
    eff_static = static_engine if static_engine is not None else DeterministicStaticEngine()

    orchestrator = ReviewOrchestrator(
        static_engine=eff_static,
        provider=None if mode == ExecutionMode.A_STATIC else provider,
        config=OrchestratorConfig(
            enable_verification=verify_enabled,
            rpm_limit=rpm_limit,
            max_retries=max_retries,
        ),
    )

    store = CheckpointStore(checkpoint_db)
    records: list[SampleEvalRecord] = []
    try:
        for entry in selected:
            cached = (
                None
                if force
                else store.get(
                    experiment_id,
                    entry.sample_id,
                    mode,
                    eff_context,
                    verify_enabled,
                    repeat_idx=repeat_idx,
                )
            )
            if cached is not None and _should_reuse_checkpoint(cached[0], retry_failed, retry_partial):
                report, latency_ms = cached
            else:
                ingest, _meta = load_dataset_sample_ingest(dataset_dir, entry.sample_id, policy=eff_policy)
                req = ReviewRequest(
                    repo_full_name=entry.repo,
                    execution_mode=mode,
                    context_policy=eff_context,
                    policy=eff_policy,
                    llm_model_name=model_name,
                    benchmark_sample_id=entry.sample_id,
                    benchmark_manifest_hash=manifest.manifest_sha256,
                )
                if isinstance(provider, CachingReplayProvider):
                    provider.consume_replayed_latency_ms()
                t0 = time.perf_counter()
                report = orchestrator.run(ingest, req)
                latency_ms = (time.perf_counter() - t0) * 1000.0
                if isinstance(provider, CachingReplayProvider):
                    latency_ms += provider.consume_replayed_latency_ms()
                store.save(
                    experiment_id=experiment_id,
                    sample_id=entry.sample_id,
                    mode=mode,
                    context_policy=eff_context,
                    verify_enabled=verify_enabled,
                    model_name=eff_model,
                    report=report,
                    latency_ms=latency_ms,
                    repeat_idx=repeat_idx,
                )
            gt = _load_ground_truth(dataset_dir, entry.sample_id)
            records.append(_build_record(entry, gt, report, latency_ms, repeat_idx=repeat_idx))
    finally:
        store.close()
    return records


def run_zero_call_verify_ablation(
    dataset_dir: Path,
    checkpoint_db: Path,
    experiment_id: str,
    mode: ExecutionMode,
    context_policy: ContextPolicy = ContextPolicy.DIFF_AST_INTENT,
    provider: LLMProvider | None = None,
    model_name: str | None = None,
    split: Literal["dev", "test", "all"] = "test",
    policy: ReviewPolicy | None = None,
    limit: int | None = None,
    repeat_idx: int = 1,
    rpm_limit: int = 12,
    max_retries: int = 2,
    force: bool = False,
    static_engine: DifferentialStaticEngine | None = None,
) -> tuple[list[SampleEvalRecord], list[SampleEvalRecord], int]:
    if repeat_idx < 1:
        raise ValueError("repeat_idx must be >= 1")
    default_models = {
        "replay": "replay-v1",
        "gemini": "gemini-2.5-flash",
        "groq": "llama-3.3-70b-versatile",
        "openrouter": "meta-llama/llama-3.3-70b-instruct:free",
        "cerebras": "llama-3.3-70b",
    }
    eff_model = model_name or (
        default_models.get(provider.provider_name, "replay-v1") if provider else "replay-v1"
    )
    base_policy = policy or ReviewPolicy(max_files_limit=20, max_diff_lines=1000)

    caching_writer = CachingReplayProvider(
        cache_db=checkpoint_db,
        inner=provider,
        read_only=False,
        repeat_idx=repeat_idx,
    )
    try:
        with_verify = run_experiment(
            dataset_dir=dataset_dir,
            checkpoint_db=checkpoint_db,
            experiment_id=f"{experiment_id}_verify",
            mode=mode,
            context_policy=context_policy,
            verify_enabled=True,
            provider=caching_writer,
            model_name=eff_model,
            split=split,
            policy=base_policy,
            force=force,
            limit=limit,
            rpm_limit=rpm_limit,
            max_retries=max_retries,
            repeat_idx=repeat_idx,
            static_engine=static_engine,
        )
    finally:
        caching_writer.close()

    cache_reader = CachingReplayProvider(
        cache_db=checkpoint_db,
        inner=None,
        read_only=True,
        repeat_idx=repeat_idx,
    )
    try:
        no_verify = run_experiment(
            dataset_dir=dataset_dir,
            checkpoint_db=checkpoint_db,
            experiment_id=f"{experiment_id}_noverify",
            mode=mode,
            context_policy=context_policy,
            verify_enabled=False,
            provider=cache_reader,
            model_name=eff_model,
            split=split,
            policy=base_policy.model_copy(update={"allow_external_llm": False}),
            force=force,
            limit=limit,
            rpm_limit=rpm_limit,
            max_retries=max_retries,
            repeat_idx=repeat_idx,
            static_engine=static_engine,
        )
        zero_api_upstream_calls = cache_reader.upstream_calls
    finally:
        cache_reader.close()
    return with_verify, no_verify, zero_api_upstream_calls


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Run checkpointed Code Review LLM benchmark experiments.")
    parser.add_argument("dataset_dir", nargs="?", default="datasets/pyrevbench_120")
    parser.add_argument("checkpoint_db", nargs="?", default="eval_checkpoints.db")
    parser.add_argument("mode", nargs="?", default=ExecutionMode.A_STATIC.value)
    parser.add_argument("split", nargs="?", default="test", choices=["dev", "test", "all"])
    parser.add_argument("repeat_idx", nargs="?", type=int, default=1)
    parser.add_argument("--provider", default="none")
    parser.add_argument("--model", default=None)
    parser.add_argument("--context-policy", default=ContextPolicy.DIFF_AST_INTENT.value)
    parser.add_argument("--no-verify", action="store_true")
    parser.add_argument("--ablation-zero-call", action="store_true")
    parser.add_argument("--rpm-limit", type=int, default=12)
    parser.add_argument("--max-retries", type=int, default=2)
    parser.add_argument("--allow-external-llm", action="store_true")
    parser.add_argument("--experiment-id", default=None)
    ns = parser.parse_args(argv)

    dataset_dir = Path(ns.dataset_dir)
    checkpoint_db = Path(ns.checkpoint_db)
    mode = ExecutionMode(ns.mode)
    context_policy = ContextPolicy(ns.context_policy)
    split_val: Literal["dev", "test", "all"] = ns.split
    repeat_idx = int(ns.repeat_idx)
    exp_id = ns.experiment_id or f"cli_{mode.value}_{split_val}"
    policy = ReviewPolicy(
        max_files_limit=20,
        max_diff_lines=1000,
        allow_external_llm=bool(ns.allow_external_llm),
    )

    raw_provider = None if mode == ExecutionMode.A_STATIC else build_provider(ns.provider)
    if mode != ExecutionMode.A_STATIC and ns.ablation_zero_call:
        with_v, no_v, up_calls = run_zero_call_verify_ablation(
            dataset_dir=dataset_dir,
            checkpoint_db=checkpoint_db,
            experiment_id=exp_id,
            mode=mode,
            context_policy=context_policy,
            provider=raw_provider,
            model_name=ns.model,
            split=split_val,
            policy=policy,
            repeat_idx=repeat_idx,
            rpm_limit=ns.rpm_limit,
            max_retries=ns.max_retries,
        )
        print(
            f"Completed {len(with_v)}+{len(no_v)} samples in {mode.value} "
            f"({split_val}, repeat={repeat_idx}, pass2_upstream_calls={up_calls})"
        )
        return 0

    caching_provider: CachingReplayProvider | None = None
    if raw_provider is not None:
        caching_provider = CachingReplayProvider(
            cache_db=checkpoint_db,
            inner=raw_provider,
            read_only=False,
            repeat_idx=repeat_idx,
        )
    try:
        recs = run_experiment(
            dataset_dir=dataset_dir,
            checkpoint_db=checkpoint_db,
            experiment_id=exp_id,
            mode=mode,
            context_policy=context_policy,
            verify_enabled=not ns.no_verify,
            provider=caching_provider,
            model_name=ns.model,
            split=split_val,
            policy=policy,
            rpm_limit=ns.rpm_limit,
            max_retries=ns.max_retries,
            repeat_idx=repeat_idx,
        )
    finally:
        if caching_provider is not None:
            caching_provider.close()
    print(f"Completed {len(recs)} samples in {mode.value} ({split_val}, repeat={repeat_idx})")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
