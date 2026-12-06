def action(payload: dict[str, object]) -> str:
    return str(payload.get('action') or '')
