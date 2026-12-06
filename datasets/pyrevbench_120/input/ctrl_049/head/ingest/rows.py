def load_items(raw_items):
    out = []
    for x in raw_items:
        try:
            out.append(int(x))
        except ValueError:
            continue
    return out
