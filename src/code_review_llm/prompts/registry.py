from __future__ import annotations

import hashlib
import json
import re
from dataclasses import dataclass
from pathlib import Path

import yaml

from code_review_llm.config_paths import resolve_config_dir
from code_review_llm.context import ContextBundle
from code_review_llm.domain import FindingCandidate

PROMPTS_DIR = resolve_config_dir() / "prompts"

_CLOSE_UNTRUSTED_RE = re.compile(r"</\s*untrusted_[a-z0-9_]+[^>]*>", re.IGNORECASE)
_OPEN_UNTRUSTED_RE = re.compile(r"<\s*untrusted_[a-z0-9_]+[^>]*>", re.IGNORECASE)
_DELIMITER_TAG_RE = re.compile(r"<(/?\s*(?:static_signals|candidates)\b[^>]*)>", re.IGNORECASE)
_PROMPT_NAME_RE = re.compile(r"^[A-Za-z0-9_-]+$")


def _sanitize_fence(text: str) -> str:
    cleaned = _CLOSE_UNTRUSTED_RE.sub("</untrusted-block>", text)
    cleaned = _OPEN_UNTRUSTED_RE.sub("<untrusted-block>", cleaned)
    return _DELIMITER_TAG_RE.sub(r"&lt;\1&gt;", cleaned)


@dataclass(frozen=True)
class PromptSpec:
    prompt_code: str
    version_tag: str
    strategy_desc: str
    system_prompt: str
    user_template: str
    prompt_hash: str


def load_prompt_spec(name: str, prompts_dir: Path | None = None) -> PromptSpec:
    if not _PROMPT_NAME_RE.match(name):
        raise ValueError(f"Invalid prompt template name: {name}")
    base = (prompts_dir or (resolve_config_dir() / "prompts")).resolve()
    path = (base / f"{name}.yaml").resolve()
    if not path.is_relative_to(base):
        raise ValueError(f"Invalid prompt template path: {name}")
    data = yaml.safe_load(path.read_text(encoding="utf-8"))
    raw_hash = hashlib.sha256(json.dumps(data, sort_keys=True).encode("utf-8")).hexdigest()
    return PromptSpec(
        prompt_code=str(data["prompt_code"]),
        version_tag=str(data["version_tag"]),
        strategy_desc=str(data["strategy_desc"]),
        system_prompt=str(data["system_prompt"]).strip(),
        user_template=str(data["user_template"]).strip(),
        prompt_hash=raw_hash,
    )


def render_review_prompt(
    spec: PromptSpec,
    bundle: ContextBundle,
    static_candidates: list[FindingCandidate] | None = None,
) -> str:
    pr_section = ""
    if bundle.pr_intent_text:
        pr_section = (
            f"<untrusted_pr_intent>\n{_sanitize_fence(bundle.pr_intent_text)}\n</untrusted_pr_intent>\n"
        )

    static_section = ""
    if static_candidates:
        lines = [
            f"- {_sanitize_fence(c.file_path)}:L{c.start_line}-{c.end_line} "
            f"[{c.source_type.value}/{_sanitize_fence(c.rule_code or '')}] {_sanitize_fence(c.raw_message)}"
            for c in static_candidates
        ]
        static_section = "<static_signals>\n" + "\n".join(lines) + "\n</static_signals>\n"

    chunks_text_parts: list[str] = []
    for ch in bundle.chunks:
        block = f"--- {ch.file_path} (hunk {ch.hunk_index}, reason={ch.selection_reason}) ---\n{ch.diff_text}"
        if ch.ast_context_text:
            block += f"\n\n[AST Context]\n{ch.ast_context_text}"
        chunks_text_parts.append(_sanitize_fence(block))

    chunks_text = "\n\n".join(chunks_text_parts)
    rendered = spec.user_template.replace("{{PR_INTENT_SECTION}}", pr_section)
    rendered = rendered.replace("{{STATIC_SIGNALS_SECTION}}", static_section)
    rendered = rendered.replace("{{CONTEXT_CHUNKS}}", chunks_text)
    return rendered.strip()


def render_verify_prompt(
    spec: PromptSpec,
    bundle: ContextBundle,
    candidates: list[tuple[int, FindingCandidate]],
) -> str:
    chunks_text = "\n\n".join(
        _sanitize_fence(f"--- {ch.file_path} ---\n{ch.diff_text}\n{ch.ast_context_text or ''}".strip())
        for ch in bundle.chunks
    )
    cand_payload = [
        {
            "candidate_index": idx,
            "file_path": c.file_path,
            "diff_side": c.diff_side.value,
            "start_line": c.start_line,
            "end_line": c.end_line,
            "source_type": c.source_type.value,
            "rule_code": c.rule_code,
            "title": _sanitize_fence(c.title),
            "raw_message": _sanitize_fence(c.raw_message),
            "code_evidence": _sanitize_fence(c.code_evidence),
        }
        for idx, c in candidates
    ]
    rendered = spec.user_template.replace("{{CONTEXT_CHUNKS}}", chunks_text)
    rendered = rendered.replace("{{CANDIDATES_JSON}}", json.dumps(cand_payload, indent=2))
    return rendered.strip()
