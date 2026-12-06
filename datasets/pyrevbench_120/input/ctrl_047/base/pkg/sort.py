def sort_versions(vers: list[str]) -> list[str]:
    return sorted(vers, key=lambda v: tuple(int(p) for p in v.split('.')))
