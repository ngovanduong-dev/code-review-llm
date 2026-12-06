from pathlib import Path

def join_safe(root: Path, rel: str) -> Path:
    base = root.resolve()
    target = (base / rel).resolve()
    if not target.is_relative_to(base):
        raise ValueError('traversal')
    return target
