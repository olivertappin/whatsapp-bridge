# CLAUDE.md: whatsapp-bridge

Context for AI coding agents working in this repository. Read this file first, then `README.md`. For the first deployment on the Mac Mini, follow `docs/AGENT_PROMPT.md`.

## What this is

This repository connects WhatsApp to a local LLM on an Apple Silicon Mac Mini. It runs two containers on the `ai-net` bridge network:

- **`waha`**: the `devlikeapro/waha` image, with `WHATSAPP_DEFAULT_ENGINE=GOWS` (Go/whatsmeow, no Chromium). Its session state lives in `./data/waha/sessions`.
- **`orchestrator`**: a Python 3.12 FastAPI service in `orchestrator/app/`. It receives WAHA webhooks, queues the work, calls an OpenAI-compatible LLM on the host (`host.docker.internal:11434/v1` for Ollama, `:1234/v1` for LM Studio), and replies through the WAHA REST API.

Both services publish their ports on `127.0.0.1` only. Host scripts send proactive alerts through `POST /internal/notify` using `scripts/notify.sh`.

## Code map

| File | Responsibility |
|---|---|
| `orchestrator/app/config.py` | `Settings` (pydantic-settings). It validates secrets (at least 16 chars, no placeholders) and the JID whitelist, and enforces an outbound interval of at least 1.5s. |
| `orchestrator/app/main.py` | FastAPI app and lifespan. Routes: `/webhook/whatsapp`, `/internal/notify`, `/healthz`. It also handles message-ID dedupe and runs the background task that bootstraps the WAHA session. |
| `orchestrator/app/worker.py` | Two `asyncio.Queue`s: `inbound` for messages that need the LLM and `notify` for alerts. Worker loops never die on a bad job. `/reset` is handled here. |
| `orchestrator/app/agent.py` | `AsyncOpenAI` chat loop with per-chat in-memory history and a tool registry. It strips `<think>` blocks and disables tools automatically if the model rejects them. |
| `orchestrator/app/waha_client.py` | httpx client for WAHA with retries. Contains `OutboundRateLimiter` (global), `split_message`/`chunk_for_whatsapp`, the `typing()` context manager and `ensure_session()`. |
| `orchestrator/tests/test_app.py` | pytest suite covering chunking, the rate limiter, webhook filters, notify auth and health. |
| `scripts/notify.sh`, `scripts/qr.sh` | Host CLIs. They must stay compatible with **macOS bash 3.2** and need no jq. They read `.env` with grep and never `source` it. |

## Commands

```bash
make init          # create .env with random secrets (never overwrites)
make up / down     # start (and build) / stop the stack
make ps            # container health
make logs          # or logs-waha / logs-orch
make qr            # pair WhatsApp (opens data/qr.png)
make status        # WAHA session JSON
make test-notify   # send a test alert
make test          # pytest in ./.venv (run from repo root)
```

To run the tests directly: `cd orchestrator && python -m pytest -q tests`. Tests must be run from `orchestrator/` because the package is imported as `app`.

## Invariants: do not weaken

These are deliberate security and anti-ban guardrails. Change them only if the user explicitly asks.

1. Webhooks must carry `X-Api-Key == WEBHOOK_API_KEY`, compared with `hmac.compare_digest`. A missing or wrong key gets 401.
2. Only JIDs in `ALLOWED_SENDER_JID` get a reply. Everyone else is dropped silently: HTTP 200, no reply, a warning log line.
3. `fromMe` events, `status@broadcast`, `*@broadcast` and `*@newsletter` are ignored, which prevents self-reply loops.
4. `/webhook/whatsapp` never waits on the LLM. It enqueues the message and returns 200, or 503 with `Retry-After` when the queue is full.
5. Every outbound `sendText` goes through the single global `OutboundRateLimiter`, with at least 1.5s between messages plus jitter. Messages longer than `MAX_MESSAGE_CHARS` (default 3500) are split.
6. `stopTyping` is always sent before the reply's `sendText`; the `typing()` context manager exits before sending.
7. `/internal/notify` requires `Authorization: Bearer $INTERNAL_NOTIFY_TOKEN`, may only send to whitelisted JIDs, and its port stays bound to `127.0.0.1`.
8. The orchestrator runs as **one process with one uvicorn worker**. Queues, the rate limiter, dedupe and history are all held in memory.
9. The container runs non-root with a read-only root filesystem, `cap_drop: ALL` and `no-new-privileges`.
10. Message bodies are never logged at INFO or above. Log lengths and IDs only.

## Conventions

- Python 3.12, fully type-hinted, `from __future__ import annotations`, standard-library `logging`. No new runtime dependency without a good reason; update `requirements.txt` ranges if you add one.
- Configuration is env-only. When you add a setting, update **all four** of: `config.py`, `docker-compose.yml` (the orchestrator `environment:` block, which is explicit with no `env_file`), `.env.example` (with a comment) and `README.md` if it is user-facing.
- Cosmetic WAHA calls (typing, seen) are best-effort and must never raise. Calls that send messages retry, then raise `WahaError`.
- Add or adjust tests in `orchestrator/tests/` for any behaviour change. Keep `make test` green.
- Never commit `.env` or `data/`; both are git-ignored. `data/waha/sessions` holds the WhatsApp login credentials.

## Known assumptions (not yet verified against a live WAHA)

The code was built and tested against a mocked WAHA and LLM, so the WAHA API shapes below are written from documentation knowledge. Verify them during the first real deployment and update this list as you go.

| # | Assumption | Location | If wrong |
|---|---|---|---|
| A1 | `devlikeapro/waha:latest` is multi-arch (arm64) and includes the GOWS engine | `docker-compose.yml:14` | Set `WAHA_IMAGE` to the correct arm64 tag |
| A2 | Session webhook config accepts `customHeaders: [{name, value}]` and `retries: {policy, delaySeconds, attempts}` | `waha_client.py:212-217` | Look for 400/422 errors from the bootstrap in `make logs-orch`; drop `retries` first |
| A3 | `GET /api/sessions/{name}` returns 404 when the session is missing; `PUT /api/sessions/{name}` updates config; `POST /api/sessions/{name}/start` exists | `waha_client.py:203-246` | Adjust `ensure_session()` |
| A4 | `GET /ping` responds 200 with the API key (used by the healthcheck); `node` is on PATH in the WAHA image | `docker-compose.yml:38-46` | Change the healthcheck command or endpoint |
| A5 | `GET /api/{session}/auth/qr?format=image` with `Accept: image/png` returns a PNG | `scripts/qr.sh:50-51` | Fix the endpoint or use the dashboard |
| A6 | `POST /api/sendSeen` accepts `messageIds` | `waha_client.py:158-162` | Best-effort only; drop the field |
| A7 | Webhook body looks like `{event:"message", session, payload:{id, from, fromMe, body, hasMedia}}` and, for direct chats under GOWS, `from` is `…@c.us` (sometimes `…@lid`) | `main.py:154-181` | Adjust parsing and add the LID to the whitelist |
| A8 | `WAHA_API_KEY` accepts a plaintext key (not only `sha512:` hashes) | `docker-compose.yml:20` | Use the format WAHA expects |
| A9 | Ollama or LM Studio bound to host `127.0.0.1` is reachable from containers through `host.docker.internal` | `.env` `LLM_BASE_URL` | `launchctl setenv OLLAMA_HOST 0.0.0.0`, or enable LM Studio network serving |
