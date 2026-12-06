def to_int(s: str) -> int | None:
    try:
        return int(s)
    except ValueError:
        return None
