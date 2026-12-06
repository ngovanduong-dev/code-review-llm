_CACHE = {}
def get_invoice(store, inv_id):
    if inv_id not in _CACHE:
        _CACHE[inv_id] = store.get(inv_id)
    return _CACHE[inv_id]
