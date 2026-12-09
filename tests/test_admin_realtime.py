"""Admin console API, the WebSocket event stream, and IMAP IDLE push against the real Dovecot test instance."""

import asyncio
import json
import uuid
from collections.abc import AsyncIterator
from datetime import UTC, datetime
from typing import Any

import pytest
import pytest_asyncio
from httpx import ASGITransport, AsyncClient
from sqlalchemy import select, update

from app.api.v1 import realtime
from app.db.session import SessionLocal
from app.imap import idle
from app.main import app
from app.models import MailboxStatus, OutgoingMessage, User
from app.realtime import publish
from tests.conftest import FakeJobs, FakeOutbox, create_user, login
from tests.test_mail import append, make

# ---------- helpers ----------


async def make_user(client: AsyncClient, outbox: FakeOutbox, username: str, role: str = "user") -> uuid.UUID:
    await create_user(client, outbox, username=username, recovery_email=f"{username}@example.org")
    async with SessionLocal() as db:
        user_id = (await db.execute(update(User).where(User.username == username).values(role=role)
                                    .returning(User.id))).scalar_one()
        await db.commit()
    return user_id


async def sign_in(client: AsyncClient, username: str) -> None:
    client.headers["X-CSRF-Token"] = await login(client, identifier=username)


@pytest_asyncio.fixture
async def other_client() -> AsyncIterator[AsyncClient]:
    async with AsyncClient(transport=ASGITransport(app=app, client=("10.0.0.2", 1234)), base_url="http://test",
                           headers={"X-Requested-With": "Techomato Email", "User-Agent": "pytest-2"}) as c:
        yield c


class Socket:
    """Drives the ASGI app's WebSocket directly, in the test's event loop (httpx has no WebSocket client)."""

    def __init__(self, cookie: str, origin: str = "http://app.test") -> None:
        self.inbox: asyncio.Queue[dict[str, Any]] = asyncio.Queue()
        self.outbox: asyncio.Queue[dict[str, Any]] = asyncio.Queue()
        self.scope = {"type": "websocket", "asgi": {"version": "3.0"}, "http_version": "1.1", "scheme": "ws",
                      "path": "/api/v1/ws", "raw_path": b"/api/v1/ws", "root_path": "", "query_string": b"",
                      "headers": [(b"host", b"test"), (b"origin", origin.encode()), (b"cookie", cookie.encode())],
                      "client": ("10.0.0.1", 1), "server": ("test", 80), "subprotocols": []}

    async def open(self) -> dict[str, Any]:
        await self.inbox.put({"type": "websocket.connect"})
        self.task = asyncio.create_task(app(self.scope, self.inbox.get, self.outbox.put))
        return await asyncio.wait_for(self.outbox.get(), 5)

    async def event(self, wait: float = 5, skip_pings: bool = True) -> dict[str, Any]:
        while True:
            msg = await asyncio.wait_for(self.outbox.get(), wait)
            if msg["type"] != "websocket.send":
                return msg
            data = json.loads(msg["text"])
            if not (skip_pings and data["type"] == "ping"):
                return data

    async def close(self) -> None:
        await self.inbox.put({"type": "websocket.disconnect", "code": 1000})
        await asyncio.wait_for(self.task, 5)


def cookie(client: AsyncClient) -> str:
    return f"techomato_access={client.cookies.get('techomato_access')}"


# ---------- WebSocket ----------

async def test_websocket_relays_this_users_events(client: AsyncClient, outbox: FakeOutbox) -> None:
    user_id = await make_user(client, outbox, "wsuser")
    await sign_in(client, "wsuser")
    ws = Socket(cookie(client))
    assert (await ws.open())["type"] == "websocket.accept"
    publish(uuid.uuid4(), {"type": "send_status", "id": "someone-else"})
    publish(user_id, {"type": "send_status", "id": "mine", "status": "accepted"})
    assert await ws.event() == {"type": "send_status", "id": "mine", "status": "accepted"}
    await ws.close()


async def test_websocket_rejects_foreign_origin_and_anonymous(client: AsyncClient, outbox: FakeOutbox) -> None:
    await make_user(client, outbox, "wsuser")
    await sign_in(client, "wsuser")
    ws = Socket(cookie(client), origin="https://evil.example")
    assert await ws.open() == {"type": "websocket.close", "code": 4403, "reason": ""}
    ws = Socket("techomato_access=garbage")
    assert (await ws.open())["code"] == 4401


async def test_websocket_closes_when_session_is_revoked(client: AsyncClient, outbox: FakeOutbox,
                                                        monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(realtime, "HEARTBEAT_SECONDS", 0.05)
    monkeypatch.setattr(realtime, "RECHECK_SECONDS", 0.1)
    await make_user(client, outbox, "wsuser")
    await sign_in(client, "wsuser")
    ws = Socket(cookie(client))
    await ws.open()
    assert (await ws.event(skip_pings=False))["type"] == "ping"
    assert (await client.post("/api/v1/auth/logout")).status_code in (200, 204)
    msg = await ws.event(wait=5)
    assert msg == {"type": "websocket.close", "code": 4401, "reason": ""}
    await ws.close()


async def test_idle_pushes_new_inbox_mail(client: AsyncClient, mailbox: str) -> None:
    ws = Socket(cookie(client))
    await ws.open()
    try:
        event = None
        for _ in range(10):  # the watcher needs a moment to log in and enter IDLE
            await asyncio.sleep(0.5)
            await asyncio.to_thread(append, mailbox, "INBOX", make(subject="Pushed"))
            try:
                event = await ws.event(wait=2)
                break
            except TimeoutError:
                continue
        assert event == {"type": "mailbox_changed", "folder": "INBOX"}
    finally:
        await ws.close()
    for _ in range(50):  # the last socket closing stops the watcher thread
        if not idle._watchers:
            break
        await asyncio.sleep(0.1)
    assert not idle._watchers


# ---------- admin ----------

async def test_admin_stats_and_audit(client: AsyncClient, outbox: FakeOutbox) -> None:
    await make_user(client, outbox, "boss", role="admin")
    target = await make_user(client, outbox, "worker1")
    await sign_in(client, "boss")
    r = await client.get("/api/v1/admin/stats")
    assert r.status_code == 200, r.text
    assert r.json()["users_by_status"] == {"active": 2}
    assert (await client.patch(f"/api/v1/admin/users/{target}", json={"daily_send_limit": 10,
                                                                     "reason": "new hire"})).status_code == 200
    r = await client.get("/api/v1/admin/audit", params={"user_id": str(target), "action": "admin.user_daily"})
    [entry] = r.json()["items"]
    assert entry["action"] == "admin.user_daily_send_limit_changed"
    assert entry["actor_email"] == "boss@techomato.com"
    assert entry["meta"] == {"old": None, "new": 10, "reason": "new hire"}


async def test_suspend_and_unsuspend(client: AsyncClient, other_client: AsyncClient, outbox: FakeOutbox,
                                     jobs: FakeJobs) -> None:
    await make_user(client, outbox, "boss", role="admin")
    target = await make_user(client, outbox, "worker1")
    await sign_in(other_client, "worker1")
    assert (await other_client.get("/api/v1/users/me")).status_code == 200
    async with SessionLocal() as db:  # as if provisioning had finished
        await db.execute(update(User).where(User.id == target).values(mailbox_status=MailboxStatus.READY,
                                                                      mailbox_external_id=42))
        await db.commit()

    await sign_in(client, "boss")
    r = await client.patch(f"/api/v1/admin/users/{target}", json={"status": "suspended", "reason": "spam"})
    assert r.status_code == 200, r.text
    assert r.json()["status"] == "suspended" and r.json()["sessions"] == []
    assert ("disable", str(target)) in jobs.calls
    assert (await other_client.get("/api/v1/users/me")).status_code == 401  # signed out everywhere
    r = await other_client.post("/api/v1/auth/login", json={"identifier": "worker1", "password": "Correct-horse-42"})
    assert r.json()["error"]["code"] == "account_suspended"

    async with SessionLocal() as db:  # what the worker's disable_mailbox does
        await db.execute(update(User).where(User.id == target).values(mailbox_status=MailboxStatus.DISABLED))
        await db.commit()
    r = await client.patch(f"/api/v1/admin/users/{target}", json={"status": "active"})
    assert r.json()["status"] == "active"
    assert ("enable", str(target)) in jobs.calls


async def test_unsuspend_before_mailbox_existed_reprovisions(client: AsyncClient, outbox: FakeOutbox,
                                                             jobs: FakeJobs) -> None:
    await make_user(client, outbox, "boss", role="admin")
    target = await make_user(client, outbox, "worker1")
    await sign_in(client, "boss")
    await client.patch(f"/api/v1/admin/users/{target}", json={"status": "suspended"})
    async with SessionLocal() as db:
        await db.execute(update(User).where(User.id == target).values(mailbox_status=MailboxStatus.DISABLED))
        await db.commit()
    jobs.calls.clear()
    r = await client.patch(f"/api/v1/admin/users/{target}", json={"status": "active"})
    assert r.json()["mailbox_status"] == "not_provisioned"
    assert jobs.calls == [("provision", str(target))]


async def test_admin_permission_rules(client: AsyncClient, outbox: FakeOutbox) -> None:
    me = await make_user(client, outbox, "boss", role="admin")
    peer = await make_user(client, outbox, "peer", role="admin")
    target = await make_user(client, outbox, "worker1")
    await sign_in(client, "boss")

    async def patch(user_id: uuid.UUID, body: dict) -> str | None:
        r = await client.patch(f"/api/v1/admin/users/{user_id}", json=body)
        return None if r.status_code == 200 else r.json()["error"]["code"]

    assert await patch(target, {"role": "admin"}) == "super_admin_required"
    assert await patch(peer, {"status": "suspended"}) == "super_admin_required"
    assert await patch(me, {"status": "suspended"}) == "self_change"
    assert await patch(target, {"sending_disabled": True, "mailbox_quota_mb": 2048}) is None

    async with SessionLocal() as db:
        await db.execute(update(User).where(User.id == me).values(role="super_admin"))
        await db.commit()
    assert await patch(target, {"role": "admin"}) is None
    assert await patch(peer, {"status": "suspended"}) is None
    assert await patch(me, {"role": "user"}) == "self_change"
    async with SessionLocal() as db:
        row = (await db.execute(select(User).where(User.id == target))).unique().scalar_one()
        assert (row.role, row.sending_disabled, row.mailbox_quota_mb) == ("admin", True, 2048)


async def test_admin_user_detail_and_session_revocation(client: AsyncClient, other_client: AsyncClient,
                                                        outbox: FakeOutbox) -> None:
    await make_user(client, outbox, "boss", role="admin")
    target = await make_user(client, outbox, "worker1")
    await sign_in(other_client, "worker1")
    await sign_in(client, "boss")
    detail = (await client.get(f"/api/v1/admin/users/{target}")).json()
    assert len(detail["sessions"]) == 1 and detail["sessions"][0]["user_agent"] == "pytest-2"
    assert (await client.post(f"/api/v1/admin/users/{target}/revoke-sessions")).status_code == 204
    assert (await other_client.get("/api/v1/users/me")).status_code == 401
    assert (await client.get(f"/api/v1/admin/users/{uuid.uuid4()}")).status_code == 404


async def test_admin_sent_count_matches_the_daily_limit(client: AsyncClient, outbox: FakeOutbox) -> None:
    await make_user(client, outbox, "boss", role="admin")
    target = await make_user(client, outbox, "worker1")
    now = datetime.now(UTC)
    async with SessionLocal() as db:
        for recipients, meta in ((["a@techomato.com", "b@example.org"], {}),  # sent before "counted" was recorded
                                 (["hello@techomato.com"], {"counted": 1})):  # an alias that was counted
            db.add(OutgoingMessage(user_id=target, status="accepted", sender="worker1@techomato.com",
                                   recipients=recipients, message_id=uuid.uuid4().hex, meta=meta, send_after=now))
        await db.commit()
    await sign_in(client, "boss")
    assert (await client.get(f"/api/v1/admin/users/{target}")).json()["sent_today"] == 2


async def test_retry_provisioning(client: AsyncClient, outbox: FakeOutbox, jobs: FakeJobs) -> None:
    await make_user(client, outbox, "boss", role="admin")
    target = await make_user(client, outbox, "worker1")
    await sign_in(client, "boss")
    async with SessionLocal() as db:
        await db.execute(update(User).where(User.id == target).values(mailbox_status=MailboxStatus.FAILED,
                                                                      mailbox_error="ImapError"))
        await db.commit()
    jobs.calls.clear()
    r = await client.post(f"/api/v1/admin/users/{target}/retry-provisioning")
    assert r.status_code == 202 and r.json() == {"mailbox_status": "pending"}
    assert jobs.calls == [("provision", str(target))]
    r = await client.post(f"/api/v1/admin/users/{target}/retry-provisioning")
    assert r.status_code == 409


async def test_abuse_view(client: AsyncClient, mailbox: str) -> None:
    r = await client.post("/api/v1/mail/send", json={"to": [{"email": "a@example.org"}, {"email": "b@example.org"}],
                                                     "subject": "x", "html": "y"})
    assert r.status_code == 202
    async with SessionLocal() as db:
        await db.execute(update(User).where(User.email == mailbox).values(role="admin"))
        await db.commit()
    r = await client.get("/api/v1/admin/abuse")
    assert r.status_code == 200, r.text
    [top] = r.json()["top_senders"]
    assert (top["email"], top["messages"], top["recipients"]) == (mailbox, 1, 2)
