"""Async client for the WAHA HTTP API, with anti-ban outbound rate limiting."""

from __future__ import annotations

import asyncio
import logging
import random
import time
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager, suppress
from typing import Any

import httpx

from .config import Settings

log = logging.getLogger(__name__)

_RETRYABLE_STATUS = {429, 500, 502, 503, 504}
_PART_SUFFIX_RESERVE = 12  # room for "\n\n(12/34)"


class WahaError(RuntimeError):
    pass


def split_message(text: str, limit: int) -> list[str]:
    """Split ``text`` into chunks of at most ``limit`` chars on natural boundaries.

    Preference order: paragraph, line, sentence, word, then a hard cut. A boundary
    is only used if it keeps the chunk at least half full, to avoid tiny fragments.
    """
    text = text.strip()
    if not text:
        return []
    if limit <= 0:
        raise ValueError("limit must be positive")

    chunks: list[str] = []
    while len(text) > limit:
        window = text[: limit + 1]  # +1 so a separator right at the limit counts
        cut = -1
        for sep in ("\n\n", "\n", ". ", "! ", "? ", "; ", ", ", " "):
            idx = window.rfind(sep, 0, limit)
            if idx >= limit // 2:
                cut = idx + len(sep)
                break
        if cut <= 0:
            idx = window.rfind(" ", 0, limit)
            cut = idx + 1 if idx > 0 else limit
        chunk = text[:cut].rstrip()
        if chunk:
            chunks.append(chunk)
        text = text[cut:].lstrip()
    if text:
        chunks.append(text)
    return chunks


def chunk_for_whatsapp(text: str, max_chars: int) -> list[str]:
    """Split and, when there is more than one part, append ``(i/n)`` markers."""
    parts = split_message(text, max_chars)
    if len(parts) <= 1:
        return parts
    parts = split_message(text, max_chars - _PART_SUFFIX_RESERVE)
    total = len(parts)
    return [f"{p}\n\n({i}/{total})" for i, p in enumerate(parts, start=1)]


class OutboundRateLimiter:
    """Global gate enforcing a minimum interval (+ jitter) between outbound messages."""

    def __init__(self, min_interval: float, jitter: float = 0.0) -> None:
        self._min_interval = min_interval
        self._jitter = jitter
        self._lock = asyncio.Lock()
        self._next_allowed = 0.0

    async def acquire(self) -> None:
        async with self._lock:
            delay = self._next_allowed - time.monotonic()
            if delay > 0:
                await asyncio.sleep(delay)
            self._next_allowed = (
                time.monotonic() + self._min_interval + random.uniform(0, self._jitter)
            )


class WahaClient:
    def __init__(self, settings: Settings) -> None:
        self._settings = settings
        self._session = settings.waha_session
        self._limiter = OutboundRateLimiter(
            settings.outbound_min_interval_seconds, settings.outbound_jitter_seconds
        )
        self._http = httpx.AsyncClient(
            base_url=settings.waha_base_url,
            headers={"X-Api-Key": settings.waha_api_key, "Accept": "application/json"},
            timeout=httpx.Timeout(settings.waha_request_timeout_seconds, connect=5.0),
        )

    async def aclose(self) -> None:
        await self._http.aclose()

    # ------------------------------------------------------------------ core
    async def _request(
        self,
        method: str,
        path: str,
        *,
        json: dict[str, Any] | None = None,
        attempts: int = 3,
        ok_statuses: tuple[int, ...] = (),
    ) -> httpx.Response:
        last_exc: Exception | None = None
        for attempt in range(1, attempts + 1):
            try:
                resp = await self._http.request(method, path, json=json)
                if resp.status_code in ok_statuses or resp.is_success:
                    return resp
                if resp.status_code not in _RETRYABLE_STATUS:
                    raise WahaError(
                        f"{method} {path} -> HTTP {resp.status_code}: {resp.text[:300]}"
                    )
                last_exc = WahaError(f"{method} {path} -> HTTP {resp.status_code}")
            except httpx.TransportError as exc:
                last_exc = exc
            if attempt < attempts:
                backoff = min(2 ** (attempt - 1), 8) + random.uniform(0, 0.5)
                log.warning(
                    "WAHA %s %s failed (attempt %d/%d): %s; retrying in %.1fs",
                    method, path, attempt, attempts, last_exc, backoff,
                )
                await asyncio.sleep(backoff)
        raise WahaError(f"{method} {path} failed after {attempts} attempts: {last_exc}")

    async def ping(self) -> bool:
        try:
            resp = await self._http.get("/ping", timeout=3.0)
            return resp.is_success
        except httpx.HTTPError:
            return False

    # ------------------------------------------------------------ messaging
    async def _best_effort(self, path: str, payload: dict[str, Any]) -> None:
        """Fire-and-forget style call (typing/seen): never raises."""
        try:
            await self._request("POST", path, json=payload, attempts=1)
        except Exception as exc:  # noqa: BLE001 - cosmetic calls must never break flow
            log.debug("Best-effort WAHA call %s failed: %s", path, exc)

    async def start_typing(self, chat_id: str) -> None:
        await self._best_effort("/api/startTyping", {"session": self._session, "chatId": chat_id})

    async def stop_typing(self, chat_id: str) -> None:
        await self._best_effort("/api/stopTyping", {"session": self._session, "chatId": chat_id})

    async def send_seen(self, chat_id: str, message_id: str | None = None) -> None:
        payload: dict[str, Any] = {"session": self._session, "chatId": chat_id}
        if message_id:
            payload["messageIds"] = [message_id]
        await self._best_effort("/api/sendSeen", payload)

    @asynccontextmanager
    async def typing(self, chat_id: str) -> AsyncIterator[None]:
        """Show "typing…" for the duration of the block, refreshing before it expires.

        ``stopTyping`` is always sent on exit, i.e. before the reply is sent.
        """
        await self.start_typing(chat_id)

        async def _keepalive() -> None:
            while True:
                await asyncio.sleep(self._settings.typing_refresh_seconds)
                await self.start_typing(chat_id)

        task = asyncio.create_task(_keepalive(), name=f"typing:{chat_id}")
        try:
            yield
        finally:
            task.cancel()
            with suppress(asyncio.CancelledError):
                await task
            await self.stop_typing(chat_id)

    async def send_text(self, chat_id: str, text: str) -> int:
        """Send ``text`` (chunked if needed) through the global rate limiter.

        Returns the number of messages sent.
        """
        chunks = chunk_for_whatsapp(text, self._settings.max_message_chars)
        for chunk in chunks:
            await self._limiter.acquire()
            await self._request(
                "POST",
                "/api/sendText",
                json={"session": self._session, "chatId": chat_id, "text": chunk},
            )
        log.info("Sent %d message(s) (%d chars) to %s", len(chunks), len(text), chat_id)
        return len(chunks)

    # ------------------------------------------------------------- sessions
    async def get_session(self) -> dict[str, Any] | None:
        resp = await self._request("GET", f"/api/sessions/{self._session}", ok_statuses=(404,))
        return None if resp.status_code == 404 else resp.json()

    async def ensure_session(self, webhook_url: str, webhook_api_key: str) -> str:
        """Create/update/start the WAHA session so it posts webhooks to us.

        Idempotent. Returns the session status (e.g. SCAN_QR_CODE, WORKING).
        """
        webhook = {
            "url": webhook_url,
            "events": ["message"],
            "customHeaders": [{"name": "X-Api-Key", "value": webhook_api_key}],
            "retries": {"policy": "exponential", "delaySeconds": 2, "attempts": 5},
        }
        desired_config = {"webhooks": [webhook]}

        session = await self.get_session()
        if session is None:
            log.info("Creating WAHA session %r with webhook -> %s", self._session, webhook_url)
            await self._request(
                "POST",
                "/api/sessions",
                json={"name": self._session, "start": True, "config": desired_config},
            )
            session = await self.get_session() or {}
            return str(session.get("status", "UNKNOWN"))

        if not _webhook_matches(session.get("config") or {}, webhook_url, webhook_api_key):
            log.info("Updating WAHA session %r webhook config -> %s", self._session, webhook_url)
            config = {**(session.get("config") or {}), **desired_config}
            await self._request(
                "PUT",
                f"/api/sessions/{self._session}",
                json={"name": self._session, "config": config},
            )
            session = await self.get_session() or {}

        status = str(session.get("status", "UNKNOWN"))
        if status in {"STOPPED", "FAILED"}:
            log.info("Starting WAHA session %r (was %s)", self._session, status)
            await self._request("POST", f"/api/sessions/{self._session}/start")
            session = await self.get_session() or {}
            status = str(session.get("status", "UNKNOWN"))
        return status


def _webhook_matches(config: dict[str, Any], url: str, api_key: str) -> bool:
    for hook in config.get("webhooks") or []:
        if hook.get("url") != url or "message" not in (hook.get("events") or []):
            continue
        headers = {h.get("name", "").lower(): h.get("value") for h in hook.get("customHeaders") or []}
        if headers.get("x-api-key") == api_key:
            return True
    return False
