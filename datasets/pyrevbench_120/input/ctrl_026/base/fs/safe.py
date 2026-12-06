from pathlib import Path

def join_safe(root: Path, rel: str) -> Path:
    return root / rel
