from pathlib import Path

import httpx
import pytest
import respx
from pydantic import ValidationError

from code_review_llm.domain import ContextPolicy, ExecutionMode, ReviewPolicy, Severity
from code_review_llm.ingest import GitHubClient, GitHubConfig
from code_review_llm.repo_config import (
    apply_repo_config,
    load_github_repo_config,
    load_local_repo_config,
    parse_repo_config_yaml,
)


def test_parse_repo_config_yaml_valid_and_empty() -> None:
    empty_cfg = parse_repo_config_yaml("")
    assert empty_cfg.exclude_globs == []

    cfg = parse_repo_config_yaml(
        "mode: D_HYBRID\n"
        "context_policy: DIFF_AST_INTENT\n"
        "exclude_globs:\n"
        "  - 'migrations/*'\n"
        "disabled_rules:\n"
        "  - s101\n"
        "severity_overrides:\n"
        "  AST04: HIGH\n"
        "max_files_limit: 8\n"
        "enable_verification: false\n"
        "atomic_review: true\n"
    )
    assert cfg.mode == ExecutionMode.D_HYBRID
    assert cfg.context_policy == ContextPolicy.DIFF_AST_INTENT
    assert cfg.exclude_globs == ["migrations/*"]
    assert cfg.disabled_rules == ["s101"]
    assert cfg.severity_overrides == {"AST04": Severity.HIGH}
    assert cfg.max_files_limit == 8
    assert cfg.enable_verification is False
    assert cfg.atomic_review is True


def test_parse_repo_config_rejects_unknown_keys_and_oversize() -> None:
    with pytest.raises(ValidationError):
        parse_repo_config_yaml("unknown_key: true\n")
    with pytest.raises(ValueError, match="byte limit"):
        parse_repo_config_yaml("exclude_globs:\n  - '" + ("a" * 70_000) + "'\n")


def test_load_local_repo_config_and_apply_security_clamp(tmp_path: Path) -> None:
    cfg_path = tmp_path / ".code-review-llm.yaml"
    cfg_path.write_text(
        "exclude_globs:\n"
        "  - 'vendor/*'\n"
        "disabled_rules:\n"
        "  - S101\n"
        "severity_overrides:\n"
        "  f401: MEDIUM\n"
        "max_files_limit: 50\n"
        "max_llm_calls: 2\n"
        "auto_publish_pr: true\n",
        encoding="utf-8",
    )
    cfg, warn = load_local_repo_config(tmp_path)
    assert warn is None
    assert cfg is not None

    base = ReviewPolicy(
        max_files_limit=10,
        max_llm_calls=6,
        allow_external_llm=False,
        auto_publish_pr=False,
        exclude_globs=["tests/*"],
    )
    merged_pol, disabled, overrides = apply_repo_config(base, cfg)
    assert merged_pol.exclude_globs == ["tests/*", "vendor/*"]
    assert merged_pol.max_files_limit == 10
    assert merged_pol.max_llm_calls == 2
    assert merged_pol.allow_external_llm is False
    assert merged_pol.auto_publish_pr is False
    assert disabled == {"S101"}
    assert overrides == {"F401": Severity.MEDIUM}


@respx.mock
def test_load_github_repo_config_handles_missing_and_valid() -> None:
    repo = "org/cfg"
    client = GitHubClient(GitHubConfig(token="tok"))  # nosec B106
    respx.get(
        f"https://api.github.com/repos/{repo}/contents/.code-review-llm.yaml",
        params={"ref": "base1"},
    ).mock(
        return_value=httpx.Response(200, text="disabled_rules:\n  - S101\n"),
    )
    cfg, warn = load_github_repo_config(client, repo, "base1")
    assert warn is None
    assert cfg is not None and cfg.disabled_rules == ["S101"]

    respx.get(
        f"https://api.github.com/repos/{repo}/contents/.code-review-llm.yaml",
        params={"ref": "missing"},
    ).mock(return_value=httpx.Response(404))
    respx.get(
        f"https://api.github.com/repos/{repo}/contents/.code-review-llm.yml",
        params={"ref": "missing"},
    ).mock(return_value=httpx.Response(404))
    cfg2, warn2 = load_github_repo_config(client, repo, "missing")
    assert cfg2 is None and warn2 is None
