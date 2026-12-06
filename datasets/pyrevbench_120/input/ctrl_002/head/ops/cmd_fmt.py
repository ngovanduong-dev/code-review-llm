import shlex

def format_cmd(args: list[str]) -> str:
    return ' '.join(shlex.quote(a) for a in args)
