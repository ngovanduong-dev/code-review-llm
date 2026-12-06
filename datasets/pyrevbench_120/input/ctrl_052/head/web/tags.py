def index_tag(name, counts={}):
    counts[name] = counts.get(name, 0) + 1
    return counts
