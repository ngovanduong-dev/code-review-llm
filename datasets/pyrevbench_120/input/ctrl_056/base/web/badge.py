import html

def render_badge(name: str) -> str:
    return f'<span class="badge">{html.escape(name)}</span>'
