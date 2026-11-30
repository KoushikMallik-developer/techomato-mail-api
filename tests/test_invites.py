"""Invite-only and closed sign-up (REGISTRATION_MODE), and the admin invite endpoints."""

import asyncio
from collections.abc import AsyncIterator, Iterator
from datetime import timedelta
from urllib.parse import parse_qs, urlparse

import pytest
import pytest_asyncio
from httpx import ASGITransport, AsyncClient
from sqlalchemy import select, update

from app.core.config import get_settings
from app.db.base import utcnow
from app.db.session import SessionLocal
from app.main import app
from app.models import Invite
from tests.conftest import FakeOutbox, register_payload
from tests.test_admin_realtime import make_user, sign_in


def set_mode(mode: str) -> None:
    app.dependency_overrides[get_settings] = lambda: get_settings().model_copy(update={"registration_mode": mode})


@pytest.fixture(autouse=True)
def restore_mode() -> Iterator[None]:
    yield
    app.dependency_overrides.pop(get_settings, None)


@pytest_asyncio.fixture
async def anon() -> AsyncIterator[AsyncClient]:
    async with AsyncClient(transport=ASGITransport(app=app, client=("10.0.0.9", 1)), base_url="http://test",
                           headers={"X-Requested-With": "TMail"}) as c:
        yield c


async def admin(client: AsyncClient, outbox: FakeOutbox) -> None:
    await make_user(client, outbox, "boss", role="admin")  # registered while the mode is still open
    await sign_in(client, "boss")


async def new_invite(client: AsyncClient, **body) -> tuple[str, str]:  # noqa: ANN003
    r = await client.post("/api/v1/admin/invites", json=body)
    assert r.status_code == 201, r.text
    data = r.json()
    return data["id"], parse_qs(urlparse(data["link"]).query)["invite"][0]


def signup(username: str, **extra) -> dict:  # noqa: ANN003
    return register_payload(username=username, recovery_email=f"{username}@example.org", **extra)


async def test_invite_only_signup(client: AsyncClient, anon: AsyncClient, outbox: FakeOutbox) -> None:
    await admin(client, outbox)
    set_mode("invite")
    invite_id, token = await new_invite(client, note="for Ana")

    assert (await anon.get("/api/v1/auth/registration")).json() == {"mode": "invite", "invite_valid": None}
    assert (await anon.get("/api/v1/auth/registration", params={"invite": token})).json()["invite_valid"] is True

    r = await anon.post("/api/v1/auth/register", json=signup("ana"))
    assert r.status_code == 403 and r.json()["error"]["code"] == "invite_invalid"
    r = await anon.post("/api/v1/auth/register", json=signup("ana", invite_token=token))
    assert r.status_code == 201, r.text

    r = await anon.post("/api/v1/auth/register", json=signup("ana2", invite_token=token))
    assert r.json()["error"]["code"] == "invite_invalid"  # single use
    assert (await anon.get("/api/v1/auth/registration", params={"invite": token})).json()["invite_valid"] is False

    listed = (await client.get("/api/v1/admin/invites")).json()
    assert listed["mode"] == "invite"
    [item] = listed["items"]
    assert item["id"] == invite_id and item["state"] == "used" and item["note"] == "for Ana"
    assert item["used_by_email"] == "ana@techomato.com" and item["created_by_email"] == "boss@techomato.com"
    assert "link" not in item

    async with SessionLocal() as db:  # only the hash is stored
        assert token not in [i.token_hash for i in (await db.execute(select(Invite))).scalars()]


async def test_one_invite_one_account_even_when_racing(client: AsyncClient, anon: AsyncClient,
                                                      outbox: FakeOutbox) -> None:
    await admin(client, outbox)
    set_mode("invite")
    _, token = await new_invite(client)
    results = await asyncio.gather(*(anon.post("/api/v1/auth/register", json=signup(name, invite_token=token))
                                     for name in ("ana", "bea")))
    assert sorted(r.status_code for r in results) == [201, 403]


async def test_failed_signup_keeps_the_invite(client: AsyncClient, anon: AsyncClient, outbox: FakeOutbox) -> None:
    await admin(client, outbox)
    set_mode("invite")
    _, token = await new_invite(client)
    r = await anon.post("/api/v1/auth/register", json=signup("boss", invite_token=token))
    assert r.status_code == 409  # username taken
    assert (await anon.post("/api/v1/auth/register", json=signup("ana", invite_token=token))).status_code == 201


async def test_revoked_and_expired_invites(client: AsyncClient, anon: AsyncClient, outbox: FakeOutbox) -> None:
    await admin(client, outbox)
    set_mode("invite")
    revoked_id, revoked = await new_invite(client)
    assert (await client.delete(f"/api/v1/admin/invites/{revoked_id}")).status_code == 204
    expired_id, expired = await new_invite(client, expires_days=1)
    async with SessionLocal() as db:
        await db.execute(update(Invite).where(Invite.id == expired_id).values(expires_at=utcnow() - timedelta(1)))
        await db.commit()
    for token in (revoked, expired):
        r = await anon.post("/api/v1/auth/register", json=signup("ana", invite_token=token))
        assert r.json()["error"]["code"] == "invite_invalid"
    states = {i["id"]: i["state"] for i in (await client.get("/api/v1/admin/invites")).json()["items"]}
    assert states == {revoked_id: "revoked", expired_id: "expired"}

    used_id, used = await new_invite(client)
    await anon.post("/api/v1/auth/register", json=signup("ana", invite_token=used))
    assert (await client.delete(f"/api/v1/admin/invites/{used_id}")).json()["error"]["code"] == "invite_used"


async def test_closed_mode(client: AsyncClient, anon: AsyncClient, outbox: FakeOutbox) -> None:
    await admin(client, outbox)
    set_mode("closed")
    _, token = await new_invite(client)  # invites don't open a closed sign-up
    assert (await anon.get("/api/v1/auth/registration")).json()["mode"] == "closed"
    r = await anon.post("/api/v1/auth/register", json=signup("ana", invite_token=token))
    assert r.status_code == 403 and r.json()["error"]["code"] == "registration_closed"


async def test_open_mode_ignores_invites(anon: AsyncClient) -> None:
    assert (await anon.get("/api/v1/auth/registration")).json() == {"mode": "open", "invite_valid": None}
    assert (await anon.post("/api/v1/auth/register", json=signup("ana"))).status_code == 201


async def test_only_admins_manage_invites(client: AsyncClient, outbox: FakeOutbox) -> None:
    await make_user(client, outbox, "plain")
    await sign_in(client, "plain")
    assert (await client.post("/api/v1/admin/invites", json={})).status_code == 403
    assert (await client.get("/api/v1/admin/invites")).status_code == 403
