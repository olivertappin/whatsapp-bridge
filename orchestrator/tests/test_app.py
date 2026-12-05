"""Unit tests for chunking, rate limiting and the HTTP endpoints."""

from __future__ import annotations

import asyncio
import os
import time

import pytest

os.environ.update(
    WAHA_API_KEY="w" * 32,
    WEBHOOK_API_KEY="h" * 32,
    INTERNAL_NOTIFY_TOKEN="n" * 32,
    ALLOWED_SENDER_JID="447700900000@c.us",
    WAHA_AUTO_CONFIGURE_SESSION="false",
)

from fastapi.testclient import TestClient  # noqa: E402

from app import main  # noqa: E402
from app.waha_client import OutboundRateLimiter, chunk_for_whatsapp, split_message  # noqa: E402

ME = "447700900000@c.us"


# ------------------------------------------------------------------ chunking
def test_short_message_single_chunk() -> None:
    assert chunk_for_whatsapp("hello", 3500) == ["hello"]
    assert chunk_for_whatsapp("   ", 3500) == []


def test_split_respects_limit_and_preserves_words() -> None:
    text = " ".join(f"word{i}" for i in range(3000))
    parts = split_message(text, 3500)
    assert all(len(p) <= 3500 for p in parts)
    assert " ".join(parts).split() == text.split()


def test_split_prefers_paragraphs() -> None:
    text = ("a" * 2000) + "\n\n" + ("b" * 2000)
    assert split_message(text, 3500) == ["a" * 2000, "b" * 2000]


def test_hard_cut_without_whitespace() -> None:
    parts = split_message("x" * 8000, 3500)
    assert [len(p) for p in parts] == [3500, 3500, 1000]


def test_part_markers_fit_limit() -> None:
    parts = chunk_for_whatsapp("lorem ipsum " * 1000, 3500)
    assert len(parts) > 1
    assert all(len(p) <= 3500 for p in parts)
    assert parts[0].endswith(f"(1/{len(parts)})")


# -------------------------------------------------------------- rate limiter
def test_rate_limiter_spacing() -> None:
    async def run() -> list[float]:
        limiter = OutboundRateLimiter(0.2, 0.0)
        stamps = []
        for _ in range(3):
            await limiter.acquire()
            stamps.append(time.monotonic())
        return stamps

    stamps = asyncio.run(run())
    assert stamps[1] - stamps[0] >= 0.19
    assert stamps[2] - stamps[1] >= 0.19


# ------------------------------------------------------------------ endpoints
@pytest.fixture
def client():
    with TestClient(main.app) as c:
        yield c


def _event(**payload):
    base = {"id": "msg-1", "from": ME, "fromMe": False, "body": "hi"}
    base.update(payload)
    return {"event": "message", "session": "default", "payload": base}


def _hook(client, body, key="h" * 32):
    return client.post("/webhook/whatsapp", json=body, headers={"X-Api-Key": key})


def test_webhook_rejects_bad_key(client) -> None:
    assert _hook(client, _event(), key="wrong").status_code == 401
    assert client.post("/webhook/whatsapp", json=_event()).status_code == 401


@pytest.mark.parametrize(
    "payload,reason",
    [
        ({"fromMe": True}, "fromMe"),
        ({"from": "status@broadcast"}, "broadcast"),
        ({"from": "441111111111@c.us"}, "sender"),
        ({"from": "1203630@g.us"}, "sender"),
    ],
)
def test_webhook_filters(client, payload, reason) -> None:
    resp = _hook(client, _event(**payload))
    assert resp.status_code == 200
    assert resp.json()["reason"] == reason
    assert client.app.state.worker.inbound.qsize() == 0


def test_webhook_queues_and_dedupes(client, monkeypatch) -> None:
    worker = client.app.state.worker
    submitted = []
    monkeypatch.setattr(worker, "submit_inbound", lambda job: submitted.append(job) or True)
    assert _hook(client, _event(id="abc")).json() == {"status": "queued"}
    assert _hook(client, _event(id="abc")).json()["reason"] == "duplicate"
    assert len(submitted) == 1 and submitted[0].text == "hi"


def test_notify_auth_and_whitelist(client, monkeypatch) -> None:
    worker = client.app.state.worker
    sent = []
    monkeypatch.setattr(worker, "submit_notification", lambda job: sent.append(job) or True)
    url = "/internal/notify"
    good = {"Authorization": "Bearer " + "n" * 32}

    assert client.post(url, json={"message": "x"}).status_code == 401
    assert client.post(url, json={"message": "x"}, headers={"Authorization": "Bearer nope"}).status_code == 401
    assert client.post(url, json={"message": "x", "chat_id": "1@c.us"}, headers=good).status_code == 403
    assert client.post(url, json={"message": ""}, headers=good).status_code == 422

    resp = client.post(url, json={"message": "disk full", "title": "Mac Mini"}, headers=good)
    assert resp.status_code == 202
    assert sent[-1].chat_id == ME and sent[-1].text == "*Mac Mini*\ndisk full"


def test_healthz(client) -> None:
    resp = client.get("/healthz")
    assert resp.status_code == 200 and resp.json()["status"] == "ok"
