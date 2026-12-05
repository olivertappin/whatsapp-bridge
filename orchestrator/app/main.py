"""FastAPI entrypoint: WAHA webhook receiver + internal notify endpoint."""

from __future__ import annotations

import asyncio
import hmac
import logging
import sys
from collections import OrderedDict
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager, suppress
from typing import Any

from fastapi import FastAPI, Header, HTTPException, Request, status
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field

from .agent import Agent
from .config import Settings, get_settings
from .waha_client import WahaClient
from .worker import InboundMessage, Notification, Worker

settings: Settings = get_settings()

logging.basicConfig(
    level=settings.log_level.upper(),
    format="%(asctime)s %(levelname)-7s %(name)s: %(message)s",
    stream=sys.stdout,
)
logging.getLogger("httpx").setLevel(logging.WARNING)
log = logging.getLogger("orchestrator")

IGNORED_CHAT_SUFFIXES = ("@broadcast", "@newsletter")
NON_TEXT_REPLY = "📎 I can only read text messages for now."


class _SeenIds:
    """Bounded LRU of processed message IDs (WAHA may redeliver webhooks)."""

    def __init__(self, capacity: int = 2048) -> None:
        self._ids: OrderedDict[str, None] = OrderedDict()
        self._capacity = capacity

    def add_if_new(self, msg_id: str) -> bool:
        if msg_id in self._ids:
            self._ids.move_to_end(msg_id)
            return False
        self._ids[msg_id] = None
        if len(self._ids) > self._capacity:
            self._ids.popitem(last=False)
        return True

    def discard(self, msg_id: str | None) -> None:
        if msg_id:
            self._ids.pop(msg_id, None)


async def _bootstrap_session(waha: WahaClient) -> None:
    """Make sure WAHA's session exists and webhooks point at us (retries forever)."""
    delay = 2.0
    while True:
        try:
            state = await waha.ensure_session(settings.orchestrator_webhook_url, settings.webhook_api_key)
            log.info("WAHA session %r is %s", settings.waha_session, state)
            if state == "SCAN_QR_CODE":
                log.warning("WhatsApp not paired yet - run `make qr` on the host and scan it.")
            return
        except Exception as exc:  # noqa: BLE001
            log.warning("WAHA session bootstrap failed (%s); retrying in %.0fs", exc, delay)
            await asyncio.sleep(delay)
            delay = min(delay * 2, 60.0)


@asynccontextmanager
async def lifespan(app: FastAPI) -> AsyncIterator[None]:
    waha = WahaClient(settings)
    agent = Agent(settings)
    worker = Worker(settings, waha, agent)
    await worker.start()

    app.state.waha = waha
    app.state.worker = worker
    app.state.seen = _SeenIds()

    bootstrap = (
        asyncio.create_task(_bootstrap_session(waha), name="waha-bootstrap")
        if settings.waha_auto_configure_session
        else None
    )
    log.info(
        "Orchestrator ready: model=%s llm=%s whitelist=%s",
        settings.llm_model, settings.llm_base_url, sorted(settings.allowed_senders),
    )
    try:
        yield
    finally:
        if bootstrap:
            bootstrap.cancel()
            with suppress(asyncio.CancelledError):
                await bootstrap
        await worker.stop()
        await agent.aclose()
        await waha.aclose()


app = FastAPI(
    title="whatsapp-bridge orchestrator",
    lifespan=lifespan,
    docs_url=None,
    redoc_url=None,
    openapi_url=None,
)


def _secret_matches(provided: str | None, expected: str) -> bool:
    return provided is not None and hmac.compare_digest(provided.encode(), expected.encode())


def _ignored(reason: str) -> dict[str, str]:
    return {"status": "ignored", "reason": reason}


# --------------------------------------------------------------------- health
@app.get("/healthz")
async def healthz(request: Request) -> JSONResponse:
    worker: Worker = request.app.state.worker
    body = {
        "status": "ok" if worker.healthy else "degraded",
        "inbound_queue": worker.inbound.qsize(),
        "notify_queue": worker.notify.qsize(),
    }
    return JSONResponse(body, status_code=200 if worker.healthy else 503)


# -------------------------------------------------------------------- webhook
@app.post("/webhook/whatsapp")
async def whatsapp_webhook(
    request: Request,
    x_api_key: str | None = Header(default=None, alias="X-Api-Key"),
) -> Any:
    if not _secret_matches(x_api_key, settings.webhook_api_key):
        client = request.client.host if request.client else "?"
        log.warning("Rejected webhook with invalid/missing X-Api-Key from %s", client)
        raise HTTPException(status.HTTP_401_UNAUTHORIZED, "invalid api key")

    try:
        event = await request.json()
    except ValueError:
        log.warning("Ignoring webhook with non-JSON body")
        return _ignored("invalid json")
    if not isinstance(event, dict):
        return _ignored("invalid payload")

    if event.get("event") != "message":
        return _ignored("event type")
    if event.get("session") not in (None, settings.waha_session):
        return _ignored("session")

    payload = event.get("payload") or {}
    chat_id = str(payload.get("from") or "")
    msg_id = str(payload.get("id") or "") or None

    # Loop prevention: never react to our own messages or broadcast/status traffic.
    if payload.get("fromMe"):
        return _ignored("fromMe")
    if not chat_id or chat_id == "status@broadcast" or chat_id.endswith(IGNORED_CHAT_SUFFIXES):
        return _ignored("broadcast")

    # Strict whitelist: silently drop (HTTP 200, no reply) and log anyone else.
    if chat_id not in settings.allowed_senders:
        log.warning("Dropped message %s from non-whitelisted JID %s", msg_id, chat_id)
        return _ignored("sender")

    if msg_id and not request.app.state.seen.add_if_new(msg_id):
        log.info("Ignoring duplicate delivery of %s", msg_id)
        return _ignored("duplicate")

    worker: Worker = request.app.state.worker
    text = str(payload.get("body") or "").strip()
    if not text:
        if payload.get("hasMedia"):
            worker.submit_notification(Notification(chat_id=chat_id, text=NON_TEXT_REPLY))
        return _ignored("no text")

    if not worker.submit_inbound(InboundMessage(chat_id=chat_id, message_id=msg_id, text=text)):
        log.error("Inbound queue full (%d); asking WAHA to retry", worker.inbound.qsize())
        # Forget the ID so the retried delivery is accepted.
        request.app.state.seen.discard(msg_id)
        return JSONResponse({"status": "busy"}, status_code=503, headers={"Retry-After": "30"})

    log.info("Queued message %s from %s (%d chars)", msg_id, chat_id, len(text))
    return {"status": "queued"}


# ------------------------------------------------------------- internal notify
class NotifyRequest(BaseModel):
    message: str = Field(min_length=1, max_length=20_000)
    title: str | None = Field(default=None, max_length=200)
    chat_id: str | None = Field(
        default=None, description="Destination JID; must be whitelisted. Defaults to the first ALLOWED_SENDER_JID."
    )


@app.post("/internal/notify", status_code=status.HTTP_202_ACCEPTED)
async def internal_notify(
    body: NotifyRequest,
    request: Request,
    authorization: str | None = Header(default=None),
) -> Any:
    scheme, _, token = (authorization or "").partition(" ")
    if scheme.lower() != "bearer" or not _secret_matches(token.strip(), settings.internal_notify_token):
        raise HTTPException(
            status.HTTP_401_UNAUTHORIZED, "invalid token", headers={"WWW-Authenticate": "Bearer"}
        )

    chat_id = body.chat_id or settings.default_notify_jid
    if chat_id not in settings.allowed_senders:
        # Never let a local script spam arbitrary numbers (ban risk).
        raise HTTPException(status.HTTP_403_FORBIDDEN, "chat_id is not whitelisted")

    text = body.message.strip()
    if body.title:
        text = f"*{body.title.strip()}*\n{text}"

    worker: Worker = request.app.state.worker
    if not worker.submit_notification(Notification(chat_id=chat_id, text=text)):
        raise HTTPException(status.HTTP_503_SERVICE_UNAVAILABLE, "notify queue full")

    log.info("Queued notification to %s (%d chars)", chat_id, len(text))
    return {"status": "queued", "queue_depth": worker.notify.qsize()}
