def map_users(uids: list[int], lookup: dict[int, str]) -> list[str]:
    return [lookup.get(u, 'unknown') for u in uids]
