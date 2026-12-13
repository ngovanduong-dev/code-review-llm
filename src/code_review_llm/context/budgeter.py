from __future__ import annotations

from dataclasses import dataclass, field

from code_review_llm.context.extractor import FileAstIndex, build_hunk_context, extract_ast_index
from code_review_llm.diff import ParsedFileDiff
from code_review_llm.domain import ContextPolicy, ReviewPolicy


def estimate_tokens(text: str) -> int:
    if not text:
        return 0
    return max(1, (len(text) + 3) // 4)


@dataclass
class ContextChunk:
    file_path: str
    hunk_index: int
    diff_text: str
    ast_symbol_name: str | None
    ast_context_text: str | None
    selection_reason: str
    estimated_tokens: int


@dataclass
class ContextBundle:
    chunks: list[ContextChunk] = field(default_factory=list)
    pr_intent_text: str | None = None
    total_estimated_tokens: int = 0
    is_full_coverage: bool = True
    omitted_files: list[str] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)


def _prepare_context_candidates(
    parsed_files: list[ParsedFileDiff],
    base_contents: dict[str, str],
    head_contents: dict[str, str],
    context_policy: ContextPolicy,
    policy: ReviewPolicy,
    pr_title: str | None,
    pr_description: str | None,
    static_signals_tokens: int,
    prompt_overhead_tokens: int,
) -> tuple[str | None, int, int, list[ContextChunk]]:
    indexes: dict[str, FileAstIndex] = {}
    for path, src in head_contents.items():
        if path.endswith((".py", ".pyi")):
            indexes[path] = extract_ast_index(src, path)
    for pf in parsed_files:
        if pf.display_path not in indexes:
            base_src = base_contents.get(pf.old_path or "")
            if base_src:
                indexes[pf.display_path] = extract_ast_index(base_src, pf.display_path)

    pr_intent: str | None = None
    intent_tokens = 0
    if context_policy == ContextPolicy.DIFF_AST_INTENT and (pr_title or pr_description):
        desc = (pr_description or "").strip()[:1200]
        pr_intent = f"PR Title: {pr_title or ''}\nPR Description:\n{desc}".strip()
        intent_tokens = estimate_tokens(pr_intent)

    reserved = prompt_overhead_tokens + static_signals_tokens + intent_tokens
    available = max(0, policy.max_input_tokens - reserved)

    candidates: list[ContextChunk] = []
    for pf in parsed_files:
        b_src = base_contents.get(pf.old_path) if pf.old_path else None
        h_src = head_contents.get(pf.new_path) if pf.new_path else None
        for hk in pf.hunks:
            sym, ast_ctx, reason = build_hunk_context(
                pf, hk, b_src, h_src, context_policy, all_indexes=indexes
            )
            diff_txt = f"File: {pf.display_path}\n{hk.patch_content}"
            tok = estimate_tokens(diff_txt) + estimate_tokens(ast_ctx or "")
            candidates.append(
                ContextChunk(
                    file_path=pf.display_path,
                    hunk_index=hk.hunk_index,
                    diff_text=diff_txt,
                    ast_symbol_name=sym,
                    ast_context_text=ast_ctx,
                    selection_reason=reason,
                    estimated_tokens=tok,
                )
            )
    return pr_intent, reserved, available, candidates


def _pack_single_pass(
    chunks_pool: list[ContextChunk],
    pr_intent: str | None,
    reserved: int,
    available: int,
    max_input_tokens: int,
) -> ContextBundle:
    kept: list[ContextChunk] = []
    omitted_files: set[str] = set()
    used_tokens = reserved
    full_cov = True
    warnings: list[str] = []

    for chunk in chunks_pool:
        if used_tokens - reserved + chunk.estimated_tokens <= available:
            kept.append(chunk)
            used_tokens += chunk.estimated_tokens
            continue
        diff_only_tok = estimate_tokens(chunk.diff_text)
        if chunk.ast_context_text and used_tokens - reserved + diff_only_tok <= available:
            trimmed = ContextChunk(
                file_path=chunk.file_path,
                hunk_index=chunk.hunk_index,
                diff_text=chunk.diff_text,
                ast_symbol_name=chunk.ast_symbol_name,
                ast_context_text=None,
                selection_reason="budget-trimmed-to-diff",
                estimated_tokens=diff_only_tok,
            )
            kept.append(trimmed)
            used_tokens += diff_only_tok
            full_cov = False
            warnings.append(
                f"Trimmed AST context for {chunk.file_path}#hunk{chunk.hunk_index} due to token budget"
            )
        else:
            full_cov = False
            omitted_files.add(chunk.file_path)
            warnings.append(
                f"Omitted {chunk.file_path}#hunk{chunk.hunk_index} "
                f"exceeding max_input_tokens={max_input_tokens}"
            )

    return ContextBundle(
        chunks=kept,
        pr_intent_text=pr_intent,
        total_estimated_tokens=used_tokens,
        is_full_coverage=full_cov,
        omitted_files=sorted(omitted_files),
        warnings=warnings,
    )


def pack_context_budget(
    parsed_files: list[ParsedFileDiff],
    base_contents: dict[str, str],
    head_contents: dict[str, str],
    context_policy: ContextPolicy,
    policy: ReviewPolicy,
    pr_title: str | None = None,
    pr_description: str | None = None,
    static_signals_tokens: int = 0,
    prompt_overhead_tokens: int = 500,
) -> ContextBundle:
    pr_intent, reserved, available, candidates = _prepare_context_candidates(
        parsed_files=parsed_files,
        base_contents=base_contents,
        head_contents=head_contents,
        context_policy=context_policy,
        policy=policy,
        pr_title=pr_title,
        pr_description=pr_description,
        static_signals_tokens=static_signals_tokens,
        prompt_overhead_tokens=prompt_overhead_tokens,
    )
    return _pack_single_pass(candidates, pr_intent, reserved, available, policy.max_input_tokens)


def pack_context_batches(
    parsed_files: list[ParsedFileDiff],
    base_contents: dict[str, str],
    head_contents: dict[str, str],
    context_policy: ContextPolicy,
    policy: ReviewPolicy,
    pr_title: str | None = None,
    pr_description: str | None = None,
    static_signals_tokens: int = 0,
    prompt_overhead_tokens: int = 500,
    max_batches: int = 4,
) -> list[ContextBundle]:
    pr_intent, reserved, available, candidates = _prepare_context_candidates(
        parsed_files=parsed_files,
        base_contents=base_contents,
        head_contents=head_contents,
        context_policy=context_policy,
        policy=policy,
        pr_title=pr_title,
        pr_description=pr_description,
        static_signals_tokens=static_signals_tokens,
        prompt_overhead_tokens=prompt_overhead_tokens,
    )
    single = _pack_single_pass(candidates, pr_intent, reserved, available, policy.max_input_tokens)
    if single.is_full_coverage or max_batches <= 1 or len(candidates) <= 1:
        return [single]

    batches: list[ContextBundle] = []
    cur_chunks: list[ContextChunk] = []
    cur_used = reserved
    cur_full = True
    cur_warnings: list[str] = []
    cur_omitted: set[str] = set()

    def _flush() -> None:
        nonlocal cur_chunks, cur_used, cur_full, cur_warnings, cur_omitted
        if not cur_chunks:
            return
        batches.append(
            ContextBundle(
                chunks=cur_chunks,
                pr_intent_text=pr_intent,
                total_estimated_tokens=cur_used,
                is_full_coverage=cur_full,
                omitted_files=sorted(cur_omitted),
                warnings=cur_warnings,
            )
        )
        cur_chunks = []
        cur_used = reserved
        cur_full = True
        cur_warnings = []
        cur_omitted = set()

    for chunk in candidates:
        diff_only_tok = estimate_tokens(chunk.diff_text)
        can_fit_full = chunk.estimated_tokens <= available
        can_fit_diff = diff_only_tok <= available

        if cur_used - reserved + chunk.estimated_tokens <= available:
            cur_chunks.append(chunk)
            cur_used += chunk.estimated_tokens
            continue

        if cur_chunks and (can_fit_full or can_fit_diff) and (len(batches) + 1) < max_batches:
            _flush()
            if cur_used - reserved + chunk.estimated_tokens <= available:
                cur_chunks.append(chunk)
                cur_used += chunk.estimated_tokens
                continue

        if chunk.ast_context_text and cur_used - reserved + diff_only_tok <= available:
            cur_chunks.append(
                ContextChunk(
                    file_path=chunk.file_path,
                    hunk_index=chunk.hunk_index,
                    diff_text=chunk.diff_text,
                    ast_symbol_name=chunk.ast_symbol_name,
                    ast_context_text=None,
                    selection_reason="budget-trimmed-to-diff",
                    estimated_tokens=diff_only_tok,
                )
            )
            cur_used += diff_only_tok
            cur_full = False
            cur_warnings.append(
                f"Trimmed AST context for {chunk.file_path}#hunk{chunk.hunk_index} due to token budget"
            )
        else:
            cur_full = False
            cur_omitted.add(chunk.file_path)
            cur_warnings.append(
                f"Omitted {chunk.file_path}#hunk{chunk.hunk_index} "
                f"exceeding max_input_tokens={policy.max_input_tokens}"
            )

    _flush()
    if not batches:
        return [single]
    if cur_omitted or cur_warnings:
        last = batches[-1]
        batches[-1] = ContextBundle(
            chunks=last.chunks,
            pr_intent_text=last.pr_intent_text,
            total_estimated_tokens=last.total_estimated_tokens,
            is_full_coverage=last.is_full_coverage and cur_full,
            omitted_files=sorted(set(last.omitted_files) | cur_omitted),
            warnings=last.warnings + cur_warnings,
        )
    return batches
