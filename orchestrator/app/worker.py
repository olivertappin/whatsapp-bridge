"""Background workers that decouple webhooks/alerts from LLM inference and sending.

Two independent queues:

* ``inbound``  - user messages that need an LLM reply (slow: seconds to minutes).
* ``notify``   - proactive alerts from the host (fast: just send).

Alerts therefore never wait behind a long-running inference. Both paths share the
global outbound rate limiter in :class:`WahaClient`.
"""

from __future__ import annotations

import asyncio
import logging
from dataclasses import dataclass

from .agent import Agent
from .config import Settings
from .waha_client import WahaClient

log = logging.getLogger(__name__)

RESET_COMMANDS = {"/reset", "/new", "/clear"}
LLM_FAILURE_REPLY = (
    "⚠️ Sorry, my local model is unavailable right now. Please try again in a moment."
)


@dataclass(frozen=True, slots=True)
class InboundMessage:
    chat_id: str
    message_id: str | None
    text: str


@dataclass(frozen=True, slots=True)
class Notification:
    chat_id: str
    text: str


class Worker:
    def __init__(self, settings: Settings, waha: WahaClient, agent: Agent) -> None:
        self._settings = settings
        self._waha = waha
        self._agent = agent
        self.inbound: asyncio.Queue[InboundMessage] = asyncio.Queue(settings.inbound_queue_max_size)
        self.notify: asyncio.Queue[Notification] = asyncio.Queue(settings.notify_queue_max_size)
        self._tasks: list[asyncio.Task[None]] = []

    # ------------------------------------------------------------ lifecycle
    async def start(self) -> None:
        for i in range(self._settings.worker_concurrency):
            self._tasks.append(asyncio.create_task(self._loop(self.inbound, self._handle_inbound), name=f"inbound-{i}"))
        self._tasks.append(asyncio.create_task(self._loop(self.notify, self._handle_notification), name="notify-0"))
        log.info("Started %d worker task(s)", len(self._tasks))

    async def stop(self) -> None:
        """Drain queues (bounded by SHUTDOWN_DRAIN_SECONDS), then cancel workers."""
        try:
            await asyncio.wait_for(
                asyncio.gather(self.inbound.join(), self.notify.join()),
                timeout=self._settings.shutdown_drain_seconds,
            )
        except TimeoutError:
            log.warning(
                "Shutdown drain timed out; dropping %d inbound / %d notify job(s)",
                self.inbound.qsize(), self.notify.qsize(),
            )
        for task in self._tasks:
            task.cancel()
        await asyncio.gather(*self._tasks, return_exceptions=True)
        self._tasks.clear()

    @property
    def healthy(self) -> bool:
        return bool(self._tasks) and not any(t.done() for t in self._tasks)

    # --------------------------------------------------------------- submit
    def submit_inbound(self, job: InboundMessage) -> bool:
        try:
            self.inbound.put_nowait(job)
            return True
        except asyncio.QueueFull:
            return False

    def submit_notification(self, job: Notification) -> bool:
        try:
            self.notify.put_nowait(job)
            return True
        except asyncio.QueueFull:
            return False

    # ---------------------------------------------------------------- loops
    @staticmethod
    async def _loop(queue: asyncio.Queue, handler) -> None:  # type: ignore[type-arg]
        while True:
            job = await queue.get()
            try:
                await handler(job)
            except asyncio.CancelledError:
                raise
            except Exception:  # noqa: BLE001 - a bad job must never kill the worker
                log.exception("Unhandled error processing %s", type(job).__name__)
            finally:
                queue.task_done()

    async def _handle_inbound(self, job: InboundMessage) -> None:
        await self._waha.send_seen(job.chat_id, job.message_id)

        if job.text.strip().lower() in RESET_COMMANDS:
            self._agent.reset(job.chat_id)
            await self._waha.send_text(job.chat_id, "🧹 Conversation history cleared.")
            return

        loop = asyncio.get_running_loop()
        started = loop.time()
        try:
            async with self._waha.typing(job.chat_id):
                reply = await self._agent.respond(job.chat_id, job.text)
        except Exception:  # noqa: BLE001
            log.exception("LLM inference failed for %s", job.chat_id)
            reply = LLM_FAILURE_REPLY
        log.info(
            "Generated reply for %s in %.1fs (%d chars)",
            job.chat_id, loop.time() - started, len(reply),
        )
        await self._waha.send_text(job.chat_id, reply)

    async def _handle_notification(self, job: Notification) -> None:
        await self._waha.send_text(job.chat_id, job.text)
