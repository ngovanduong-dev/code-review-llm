# Production Deployment & Operations Guide

## Environment Variables

Copy `.env.example` to `.env` for local usage or set secrets directly in your hosting control panel:

| Variable | Required | Default | Purpose |
| --- | --- | --- | --- |
| `GEMINI_API_KEY` | Yes (for `D_HYBRID`/`B_LLM`) | `""` | Google AI Studio key for primary Gemini calls |
| `GROQ_API_KEY` | Optional fallback | `""` | Fallback OpenAI-compatible provider |
| `CEREBRAS_API_KEY` | Optional fallback | `""` | Fallback OpenAI-compatible provider |
| `OPENROUTER_API_KEY` | Optional fallback | `""` | Fallback OpenAI-compatible provider |
| `GITHUB_TOKEN` | Yes (for private PRs / publishing) | `""` | GitHub PAT or GitHub App installation token |
| `CODE_REVIEW_LLM_PROVIDER` | No | `auto` | Provider chain (`auto`, `gemini`, `groq`, `cerebras`, `openrouter`, `replay`) |
| `CODE_REVIEW_LLM_MODEL` | No | `gemini-3.5-flash-lite` | Default model ID when `--model` is omitted |
| `CODE_REVIEW_LLM_WEBHOOK_SECRET` | Yes (for `/webhooks/github`) | `""` | GitHub webhook HMAC-SHA256 secret |
| `CODE_REVIEW_LLM_API_TOKEN` | Recommended in production | `""` | Bearer/cookie operator token protecting Web/API read and mutating routes |
| `CODE_REVIEW_LLM_WEBHOOK_AUTORUN` | No | `true` (Docker) | Enqueue background PR reviews on accepted webhooks |
| `CODE_REVIEW_LLM_ALLOW_EXTERNAL_LLM` | No | `true` when key present | Allow background webhook jobs to call external LLMs |
| `CODE_REVIEW_LLM_WEBHOOK_PUBLISH` | No | `false` | Auto-publish webhook review comments to GitHub PRs |
| `CODE_REVIEW_LLM_ALLOWED_REPOS` | No | `""` | Comma-separated `owner/repo` allowlist for web triggers and webhooks |
| `CODE_REVIEW_LLM_TRUSTED_PROXIES` | No | `""` | Comma-separated trusted reverse-proxy IPs enabling `X-Forwarded-For`/`X-Forwarded-Proto` and `proxy_headers=True` |
| `CODE_REVIEW_LLM_DB_PATH` | No | `/data/code_review_llm.db` | SQLite WAL database path |

## Local Docker Compose

```bash
cp .env.example .env
docker compose up --build -d
curl -fsS http://127.0.0.1:8000/health
```

## Render.com ($0 Free Tier Docker Blueprint)

1. Connect the `code-review-llm` GitHub repository in Render.com using [render.yaml](../render.yaml).
2. Configure secret environment variables in Render Dashboard (`GEMINI_API_KEY`, `GITHUB_TOKEN`, `CODE_REVIEW_LLM_WEBHOOK_SECRET`, `CODE_REVIEW_LLM_API_TOKEN`).
3. Deploy and verify `GET https://<service>.onrender.com/health` returns `{"status":"ok","db_ready":true}`.
4. In GitHub Repository Settings -> **Webhooks**, point Payload URL to `https://<service>.onrender.com/webhooks/github`, Content type `application/json`, Secret = `CODE_REVIEW_LLM_WEBHOOK_SECRET`, and select **Pull requests**.

## Hugging Face Spaces ($0 Docker SDK)

1. Create a Space with SDK **Docker**.
2. Set Space Variable `PORT=7860` and add Secrets (`GEMINI_API_KEY`, `GITHUB_TOKEN`, `CODE_REVIEW_LLM_WEBHOOK_SECRET`, `CODE_REVIEW_LLM_API_TOKEN`).
3. Push the repository (`Dockerfile` automatically honors `$PORT`).

## Per-Repository Policy (`.code-review-llm.yaml`)

Target repositories may optionally place `.code-review-llm.yaml` (max 64 KiB, strict schema). Execution `mode` and `context_policy` are selected via CLI flags, API requests, or server environment variables; repository YAML configures exclusions, rule overrides, resource ceilings (clamped with `min()`), verification toggling, and atomic PR review batching:

```yaml
exclude_globs:
  - "migrations/*"
  - "generated/*"
disabled_rules:
  - "S101"
severity_overrides:
  AST04: HIGH
max_files_limit: 15
max_diff_lines: 1200
max_input_tokens: 12000
max_llm_calls: 6
enable_verification: true
atomic_review: true
```

## Security Checklist

- Always set `CODE_REVIEW_LLM_API_TOKEN` when exposing the Web Console on a public URL (protects UI/API read routes, `POST /api/reviews/github`, `POST /api/findings/*/feedback`, and `/auth/login`).
- Optionally set `CODE_REVIEW_LLM_ALLOWED_REPOS` to restrict live PR triggers and webhooks to approved repositories.
- Always configure `CODE_REVIEW_LLM_WEBHOOK_SECRET`; unsigned payloads receive `401` and missing secret returns `503`.
- Keep `allow_fork_prs=False` unless reviewing trusted forks in isolated environments.
- Rotate any API keys pasted into chat logs or CI transcripts before final handoff.
