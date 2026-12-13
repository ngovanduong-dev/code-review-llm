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


def load_dotenv_if_present(dotenv_path: Path | None = None) -> Path | None:
    if dotenv_path is None and "PYTEST_CURRENT_TEST" in os.environ:
        return None
    candidates: list[Path]
    if dotenv_path is not None:
        candidates = [dotenv_path]
    else:
        pkg_root = Path(__file__).resolve().parents[2]
        candidates = [Path.cwd().resolve() / ".env", pkg_root / ".env"]
    for candidate in candidates:
        if not candidate.is_file():
            continue
        for raw_line in candidate.read_text(encoding="utf-8").splitlines():
            line = raw_line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            key, _, val = line.partition("=")
            key = key.strip()
            val = val.strip()
            if len(val) >= 2 and val[0] == val[-1] and val[0] in ("'", '"'):
                val = val[1:-1]
            if key:
                os.environ.setdefault(key, val)
        return candidate
    return None
