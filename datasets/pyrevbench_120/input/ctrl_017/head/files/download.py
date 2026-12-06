from pathlib import Path

def resolve_file(base_dir: Path, name: str) -> Path:
    return base_dir / name
