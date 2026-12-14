from __future__ import annotations

from pathlib import Path
from typing import TYPE_CHECKING, Annotated

import httpx
import yaml
from pydantic import BaseModel, ConfigDict, Field, ValidationError

from code_review_llm.domain import ContextPolicy, ExecutionMode, ReviewPolicy, Severity

if TYPE_CHECKING:
    from code_review_llm.ingest.github import GitHubClient

_MAX_REPO_CONFIG_BYTES = 65_536
_CONFIG_CANDIDATES = (".code-review-llm.yaml", ".code-review-llm.yml")


class RepoReviewConfig(BaseModel):
    model_config = ConfigDict(extra="forbid")

    mode: ExecutionMode | None = None
    context_policy: ContextPolicy | None = None
    exclude_globs: list[str] = Field(default_factory=list)
    disabled_rules: list[str] = Field(default_factory=list)
    severity_overrides: dict[str, Severity] = Field(default_factory=dict)
    max_files_limit: Annotated[int, Field(gt=0, le=100)] | None = None
    max_diff_lines: Annotated[int, Field(gt=0, le=5000)] | None = None
    max_input_tokens: Annotated[int, Field(ge=0, le=64000)] | None = None
    max_llm_calls: Annotated[int, Field(ge=0, le=20)] | None = None
    enable_verification: bool | None = None
    auto_publish_pr: bool | None = None
    atomic_review: bool | None = None


def parse_repo_config_yaml(raw_text: str) -> RepoReviewConfig:
    if len(raw_text.encode("utf-8")) > _MAX_REPO_CONFIG_BYTES:
        raise ValueError(f"Repository config exceeds {_MAX_REPO_CONFIG_BYTES} byte limit")
    loaded = yaml.safe_load(raw_text)
    if loaded is None:
        return RepoReviewConfig()
    if not isinstance(loaded, dict):
        raise ValueError("Repository config must parse to a YAML mapping")
    return RepoReviewConfig.model_validate(loaded)


def load_local_repo_config(repo_root: Path) -> tuple[RepoReviewConfig | None, str | None]:
    resolved_root = repo_root.resolve()
    for fname in _CONFIG_CANDIDATES:
        candidate = resolved_root / fname
        if candidate.is_symlink():
            return None, f"Ignored symlinked repository config: {fname}"
        if not candidate.exists():
            continue
        try:
            resolved_cfg = candidate.resolve(strict=True)
            if not resolved_cfg.is_relative_to(resolved_root) or not resolved_cfg.is_file():
                return None, f"Ignored unsafe repository config path: {fname}"
            raw_text = resolved_cfg.read_text(encoding="utf-8")
            return parse_repo_config_yaml(raw_text), None
        except (OSError, UnicodeDecodeError, yaml.YAMLError, ValidationError, ValueError) as exc:
            return None, f"Invalid {fname}: {exc}"
    return None, None


def load_github_repo_config(
    client: GitHubClient,
    repo_full_name: str,
    ref: str,
) -> tuple[RepoReviewConfig | None, str | None]:
    from code_review_llm.ingest.github import GitHubAPIError
    from code_review_llm.ingest.local import InputRejectedError

    for fname in _CONFIG_CANDIDATES:
        try:
            raw_text = client.get_file_content(repo_full_name, fname, ref)
        except (GitHubAPIError, httpx.HTTPError, InputRejectedError) as exc:
            return None, f"Failed to fetch {fname}: {exc}"
        if raw_text is None:
            continue
        try:
            return parse_repo_config_yaml(raw_text), None
        except (yaml.YAMLError, ValidationError, ValueError) as exc:
            return None, f"Invalid {fname}: {exc}"
    return None, None


def apply_repo_config(
    policy: ReviewPolicy,
    cfg: RepoReviewConfig | None,
    *,
    base_disabled_rules: set[str] | None = None,
    base_severity_overrides: dict[str, Severity] | None = None,
) -> tuple[ReviewPolicy, set[str], dict[str, Severity]]:
    merged_disabled = set(base_disabled_rules or ())
    merged_overrides = dict(base_severity_overrides or {})
    if cfg is None:
        return policy, merged_disabled, merged_overrides

    seen_globs: set[str] = set()
    merged_globs: list[str] = []
    for g in [*policy.exclude_globs, *cfg.exclude_globs]:
        cleaned = g.strip()
        if cleaned and cleaned not in seen_globs:
            seen_globs.add(cleaned)
            merged_globs.append(cleaned)

    updates: dict[str, object] = {"exclude_globs": merged_globs}
    if cfg.max_files_limit is not None:
        updates["max_files_limit"] = min(policy.max_files_limit, cfg.max_files_limit)
    if cfg.max_diff_lines is not None:
        updates["max_diff_lines"] = min(policy.max_diff_lines, cfg.max_diff_lines)
    if cfg.max_input_tokens is not None:
        updates["max_input_tokens"] = min(policy.max_input_tokens, cfg.max_input_tokens)
    if cfg.max_llm_calls is not None:
        updates["max_llm_calls"] = min(policy.max_llm_calls, cfg.max_llm_calls)

    for r in cfg.disabled_rules:
        code = r.strip().upper()
        if code:
            merged_disabled.add(code)
    for k, sev in cfg.severity_overrides.items():
        code = k.strip().upper()
        if code:
            merged_overrides[code] = sev

    return policy.model_copy(update=updates), merged_disabled, merged_overrides
