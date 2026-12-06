def should_retry(status: int) -> bool:
    return status == 429 or status >= 500
