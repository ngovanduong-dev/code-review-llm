from datetime import datetime

def is_expired(exp: datetime) -> bool:
    return exp <= datetime.now()
