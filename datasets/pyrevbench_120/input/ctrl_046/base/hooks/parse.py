def get_repo(payload: dict) -> str:
    return str((payload.get('repository') or {}).get('full_name') or '')
