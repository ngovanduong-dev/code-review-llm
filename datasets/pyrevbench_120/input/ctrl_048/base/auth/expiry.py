from datetime import UTC, datetime

def is_expired(exp: datetime) -> bool:
    return exp <= datetime.now(UTC)
