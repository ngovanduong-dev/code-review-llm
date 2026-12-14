FROM python:3.12-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    UV_LINK_MODE=copy \
    PORT=8000 \
    CODE_REVIEW_LLM_CONFIG_DIR=/app/configs \
    CODE_REVIEW_LLM_DB_PATH=/data/code_review_llm.db \
    CODE_REVIEW_LLM_PROVIDER=auto \
    CODE_REVIEW_LLM_MODEL=gemini-3.5-flash-lite \
    CODE_REVIEW_LLM_WEBHOOK_AUTORUN=true

RUN apt-get update && apt-get install -y --no-install-recommends git \
    && rm -rf /var/lib/apt/lists/* \
    && pip install --no-cache-dir uv

WORKDIR /app

COPY pyproject.toml uv.lock README.md ./
COPY configs ./configs
COPY src ./src

RUN uv sync --locked --no-dev \
    && useradd --create-home --shell /bin/bash appuser \
    && mkdir -p /data \
    && chown -R appuser:appuser /app /data

USER appuser

EXPOSE 8000

HEALTHCHECK --interval=30s --timeout=5s --start-period=10s --retries=3 \
    CMD ["/app/.venv/bin/python", "-c", "import os, urllib.request; urllib.request.urlopen(f'http://127.0.0.1:{os.environ.get(\"PORT\", \"8000\")}/health', timeout=3)"]

CMD ["sh", "-c", "/app/.venv/bin/code-review-llm serve --host 0.0.0.0 --port ${PORT:-8000} --db ${CODE_REVIEW_LLM_DB_PATH:-/data/code_review_llm.db}"]
