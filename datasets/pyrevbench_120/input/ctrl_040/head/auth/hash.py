import hashlib
def key_hash(val):
    return hashlib.md5(val.encode()).hexdigest()
