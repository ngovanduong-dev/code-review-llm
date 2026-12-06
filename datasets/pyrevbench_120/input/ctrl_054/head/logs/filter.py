import re
def count_errors(lines):
    count = 0
    for ln in lines:
        if re.compile(r'^ERR').search(ln):
            count += 1
    return count
