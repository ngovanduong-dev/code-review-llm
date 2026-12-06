def ordered(vs: list[str]) -> list[str]:
    return sorted(vs, key=lambda v: tuple(int(p) for p in v.split('.')))
