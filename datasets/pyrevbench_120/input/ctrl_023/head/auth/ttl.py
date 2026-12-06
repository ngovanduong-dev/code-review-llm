from datetime import UTC, datetime

def is_active(exp: datetime) -> bool:
    return exp > datetime.now(UTC)
