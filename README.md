# whatsapp-bridge

A self-hosted bridge between WhatsApp and a local LLM, built for an Apple Silicon (ARM64) Mac Mini.

```
 ┌──────────┐      ┌──────────────────── Docker network: ai-net ───────────────────┐
 │ WhatsApp │◄────►│  waha (GOWS engine)  ── webhook + X-Api-Key ──►  orchestrator │
 │  (phone) │      │  127.0.0.1:3000      ◄── sendText / typing ───   127.0.0.1:8000│
 └──────────┘      └───────────────────────────────────────────────────────┬───────┘
                                                                           │ OpenAI API
                   cron / CI / scripts ── scripts/notify.sh ──► /internal/notify
                                                                           ▼
                                               Ollama :11434 / LM Studio :1234 (host)
```

- **waha**: [WAHA](https://waha.devlike.pro) running the `GOWS` engine (Go/whatsmeow, no headless Chromium). Session state lives in `./data/waha/sessions`.
- **orchestrator**: a Python 3.12 FastAPI service. It answers webhooks right away, then a background worker queues the message, calls the LLM and sends the reply.
- **LLM**: any OpenAI-compatible server on the Mac host, reached at `host.docker.internal`.

> **Validation status:** the orchestrator is unit-tested and has been verified end-to-end against mocked WAHA and LLM servers, and its Docker image builds and runs healthy on arm64. It has **not yet run against a live WAHA instance**. The WAHA API assumptions still to verify are listed in [`CLAUDE.md`](CLAUDE.md#known-assumptions-not-yet-verified-against-a-live-waha). For first deployment with an AI agent, use [`docs/AGENT_PROMPT.md`](docs/AGENT_PROMPT.md).

## Documentation

| Document | Audience |
|---|---|
| `README.md` (this file) | Setup and day-to-day operation |
| [`CLAUDE.md`](CLAUDE.md) | AI coding agents: code map, invariants, conventions, unverified assumptions |
| [`docs/AGENT_PROMPT.md`](docs/AGENT_PROMPT.md) | Copy-paste first prompt for the agent doing the real deployment on the Mac Mini |
| [`.env.example`](.env.example) | Every configuration variable, documented |

## Features

| Area | Behaviour |
|---|---|
| Webhook auth | WAHA sends `X-Api-Key: $WEBHOOK_API_KEY` on every webhook. The orchestrator compares it in constant time and returns 401 if it doesn't match. |
| Whitelist | Only JIDs listed in `ALLOWED_SENDER_JID` get a reply. Messages from anyone else (including groups) get HTTP 200, no reply, and a log line. |
| Loop guard | `fromMe` events and `status@broadcast`, `*@broadcast` and `*@newsletter` chats are ignored. Duplicate deliveries of the same message ID are dropped. |
| Async | `/webhook/whatsapp` returns 200 straight away and the work goes onto an `asyncio.Queue`. If the queue is full it returns 503 with `Retry-After`, so WAHA tries again. |
| Typing | The worker sends `startTyping` while the LLM runs and refreshes it every 20s. It sends `stopTyping` before calling `sendText`. |
| Alerts | `POST /internal/notify` takes a bearer token, is bound to localhost, and has its own queue so alerts don't wait behind LLM inference. |
| Anti-ban | One global limit covers every outbound message: at least 1.5s apart plus random jitter. Replies over 3,500 chars are split on paragraph, then sentence, then word boundaries and labelled `(1/n)`. Alerts can only go to whitelisted JIDs. |
| Resilience | WAHA calls are retried with backoff. If the LLM fails, you get a polite error reply. Both containers have healthchecks and use `restart: unless-stopped`. On shutdown the queues are drained before the process exits. |
| Hardening | The orchestrator runs as a non-root user with a read-only root filesystem, `cap_drop: ALL` and `no-new-privileges`. Both services bind to `127.0.0.1` only. |

## Prerequisites

- An Apple Silicon Mac (M1 or later) running macOS 13+.
- One of these container runtimes:
  - **[OrbStack](https://orbstack.dev)** (recommended: lighter on resources). Install it with `brew install --cask orbstack` and open it once.
  - **[Docker Desktop](https://www.docker.com/products/docker-desktop/)**. Install it with `brew install --cask docker`, then open it. Under *Settings → General*, keep "Use Virtualization framework" enabled.
- A local LLM server:
  - **Ollama**: `brew install ollama && brew services start ollama && ollama pull llama3.1:8b`
  - **LM Studio**: load a model, then go to *Developer → Start Server* (port 1234).
- A WhatsApp account to act as the bot. A **dedicated number** is strongly recommended over your personal one. You'll message it from your personal phone.

## Setup

### 1. Configure

```bash
make init          # creates .env with random secrets (WAHA_API_KEY, WEBHOOK_API_KEY, …)
$EDITOR .env
```

At minimum, set these:

- `ALLOWED_SENDER_JID`: your **personal** number in international format without the `+`, followed by `@c.us`. For example, `+44 7700 900000` becomes `447700900000@c.us`.
- `LLM_BASE_URL` / `LLM_MODEL`: for example `http://host.docker.internal:11434/v1` with `llama3.1:8b`. For LM Studio, use `http://host.docker.internal:1234/v1` with the model identifier shown in LM Studio.

Check that a container can reach your LLM server:

```bash
docker run --rm curlimages/curl -s http://host.docker.internal:11434/v1/models
```

Both OrbStack and Docker Desktop forward `host.docker.internal` to the Mac's localhost. If the check fails with Ollama, make it listen on all interfaces with `launchctl setenv OLLAMA_HOST 0.0.0.0` and restart Ollama. With LM Studio, turn on *Serve on Local Network*.

### 2. Start

```bash
make up            # builds the orchestrator, starts both containers
make ps            # wait until both show (healthy)
```

When the orchestrator starts, it creates the WAHA `default` session. It points the session's webhook at `http://orchestrator:8000/webhook/whatsapp` and sets the `X-Api-Key` header. This is idempotent and safe to run on every restart.

### 3. Pair WhatsApp

```bash
make qr            # waits for SCAN_QR_CODE, saves data/qr.png and opens it in Preview
```

On the **bot** phone, go to *WhatsApp → Settings → Linked devices → Link a device* and scan the code. QR codes expire after about 20 seconds; if yours does, run `make qr` again. You can also pair from the dashboard at <http://localhost:3000/dashboard>, using `WAHA_DASHBOARD_USERNAME` / `WAHA_DASHBOARD_PASSWORD`.

```bash
make status        # should report "status":"WORKING"
```

Pairing survives restarts because it is stored in `./data/waha/sessions`.

### 4. Test

- From your personal phone, send the bot "hi". You should see a typing indicator, then a reply.
- Send `/reset` to clear the conversation history.
- Run `make test-notify` to send a proactive alert to your phone.
- Run `make logs` to follow both services.

> **Your messages are being dropped?** Newer WhatsApp clients sometimes deliver messages under a privacy ID (`…@lid`) rather than `…@c.us`. Look for `Dropped message … from non-whitelisted JID <jid>` in `make logs-orch`, add that JID to `ALLOWED_SENDER_JID` (comma-separated), then run `make up`.

## Proactive alerts from the Mac Mini

```bash
scripts/notify.sh "Backup finished"
scripts/notify.sh -t "CI" "Build #42 failed on main"
df -h / | scripts/notify.sh -t "Disk usage"           # body from stdin
```

The script reads `INTERNAL_NOTIFY_TOKEN` from the environment or from `.env`. It doesn't execute `.env`; it only reads values from it. It works with the stock macOS bash 3.2 and curl, and doesn't need jq. Exit codes: `0` queued, `1` failed, `2` usage error.

Here is an example crontab entry (`crontab -e`):

```cron
0 3 * * * /usr/local/bin/backup.sh && /Users/you/whatsapp-bridge/scripts/notify.sh -t Backup "OK" || /Users/you/whatsapp-bridge/scripts/notify.sh -t Backup "FAILED"
```

To call the endpoint directly:

```bash
curl -X POST http://127.0.0.1:8000/internal/notify \
  -H "Authorization: Bearer $INTERNAL_NOTIFY_TOKEN" \
  -H "Content-Type: application/json" \
  -d '{"title":"Deploy","message":"v1.2.3 is live"}'
# -> 202 {"status":"queued","queue_depth":1}
```

`chat_id` is optional and defaults to the first `ALLOWED_SENDER_JID`. The endpoint returns 403 for any `chat_id` that isn't whitelisted.

## Make targets

| Target | Description |
|---|---|
| `make init` | Create `.env` with generated secrets |
| `make up` / `make down` | Start (and build) / stop the stack |
| `make logs` (`logs-waha`, `logs-orch`) | Tail logs |
| `make qr` | Fetch and open the pairing QR code |
| `make status` | Show WAHA session status |
| `make test-notify` | Send a test alert |
| `make test` | Run the orchestrator unit tests locally |

## Project layout

```
CLAUDE.md                   context, invariants and open assumptions for AI agents
docs/AGENT_PROMPT.md        first prompt for the deployment agent
docker-compose.yml          waha + orchestrator on the ai-net bridge network
.env.example                every setting, documented
orchestrator/
  Dockerfile                python:3.12-slim, non-root, healthcheck
  app/config.py             typed settings (pydantic-settings) + secret validation
  app/main.py               FastAPI: /webhook/whatsapp, /internal/notify, /healthz
  app/worker.py             inbound (LLM) and notify queues + worker loops
  app/agent.py              OpenAI-SDK chat loop, per-chat history, tool calling
  app/waha_client.py        WAHA API client, rate limiter, message chunking, session bootstrap
  requirements.txt          runtime deps (requirements-dev.txt adds pytest)
  tests/                    pytest suite
scripts/notify.sh           host CLI for proactive alerts
scripts/qr.sh               QR fetch helper used by `make qr`
```

## Development

```bash
make test                                     # creates ./.venv, installs deps, runs pytest
cd orchestrator && python -m pytest -q tests  # if you already have an environment
```

The tests set dummy secrets themselves, so they don't need `.env`, Docker or a running WAHA. When you add a configuration variable, update `config.py`, the orchestrator `environment:` block in `docker-compose.yml`, `.env.example` and this README. See `CLAUDE.md` for the full conventions and the guardrails that must not be weakened.

## Troubleshooting

| Symptom | Check |
|---|---|
| `waha` never becomes healthy | `make logs-waha`; confirm the image is arm64 (`docker image inspect devlikeapro/waha --format '{{.Architecture}}'`) |
| Orchestrator logs `WAHA session bootstrap failed` | WAHA isn't up yet (bootstrap retries automatically) or it rejected the session config. See the 4xx message in `make logs-orch` |
| `make qr` says the session is `WORKING` | Already paired. Nothing to do |
| No reply, log says `Dropped message … non-whitelisted JID` | Add that exact JID (often `…@lid`) to `ALLOWED_SENDER_JID`, then `make up` |
| Reply says "local model is unavailable" | LLM server down or unreachable. Run the `host.docker.internal` curl check in step 1 |
| `Model … rejected tool definitions` warning | Expected for models without tool support; tools have been disabled automatically |
| `notify.sh` returns 401 | `INTERNAL_NOTIFY_TOKEN` in your shell or `.env` doesn't match the running container. After editing `.env`, run `make up` |

## Extending: adding tools

The agent exposes OpenAI-style function tools. To add one, register it in `Agent._register_builtin_tools` in `orchestrator/app/agent.py`:

```python
async def uptime(_: dict) -> str:
    return "…"

self.register_tool("get_uptime", "Return host uptime.", {"type": "object", "properties": {}}, uptime)
```

If the model doesn't support tool calls (Ollama returns an error like "does not support tools"), the agent disables tools automatically. You can also turn them off with `LLM_ENABLE_TOOLS=false`.

## Operations notes

- **Back up `./data/waha/sessions`.** Losing it means pairing again.
- **Upgrades.** Pin `WAHA_IMAGE` to a version tag. Upgrade with `docker compose pull waha && make up`.
- **Single process by design.** Queues, the rate limiter and chat history are held in memory, so don't scale the orchestrator to more than one replica or uvicorn worker. History resets when the container restarts.
- **Ban risk.** Unofficial WhatsApp clients can be banned at any time. Use a dedicated number, keep the whitelist tight, and don't lower the outbound interval.
- **Security.** Nothing is published beyond `127.0.0.1`. To reach the WAHA dashboard remotely, use an SSH tunnel (`ssh -L 3000:127.0.0.1:3000 mac-mini`) or Tailscale instead of opening ports.
