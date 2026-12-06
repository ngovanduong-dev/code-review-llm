def push(x, items=None):
    buf = list(items) if items is not None else []
    buf.append(x)
    return buf
