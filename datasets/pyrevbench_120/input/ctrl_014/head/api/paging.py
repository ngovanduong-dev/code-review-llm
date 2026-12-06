def has_next(page, page_size, total):
    return (page * page_size) <= total
