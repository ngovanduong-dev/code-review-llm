import re

_DIGIT_RE = re.compile(r'\d')

def has_digit(lines):
    return [ln for ln in lines if _DIGIT_RE.search(ln)]
