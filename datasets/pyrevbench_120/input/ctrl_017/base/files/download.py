from pathlib import Path

def resolve_file(base_dir: Path, name: str) -> Path:
    target = (base_dir / name).resolve()
    if not target.is_relative_to(base_dir.resolve()):
        raise ValueError('bad path')
    return target
