from __future__ import annotations

import os
from pathlib import Path


def resolve_config_dir() -> Path:
    env_dir = os.environ.get("CODE_REVIEW_LLM_CONFIG_DIR", "").strip()
    if env_dir:
        return Path(env_dir).expanduser().resolve()
    pkg_dir = Path(__file__).resolve().parent
    repo_dir = pkg_dir.parents[1] / "configs"
    if repo_dir.is_dir():
        return repo_dir
    bundled_dir = pkg_dir / "_configs"
    if bundled_dir.is_dir():
        return bundled_dir
    cwd_dir = Path.cwd().resolve() / "configs"
    if cwd_dir.is_dir():
        return cwd_dir
    return repo_dir
