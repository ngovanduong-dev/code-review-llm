def page_offset(page: int, size: int) -> int:
    return max(0, (page - 1) * size)
