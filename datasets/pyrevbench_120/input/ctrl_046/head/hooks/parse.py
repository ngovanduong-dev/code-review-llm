def get_repo(payload: dict) -> str:
    return str(payload['repository']['full_name'])
