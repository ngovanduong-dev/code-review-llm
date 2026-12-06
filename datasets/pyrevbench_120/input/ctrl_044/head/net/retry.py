def should_retry(status: int) -> bool:
    return status != 200 or status >= 500
