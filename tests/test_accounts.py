"""Accounts exist only by an admin's hand: create → emailed setup link → the employee sets a password."""

import pytest
from httpx import AsyncClient
from sqlalchemy import select

from app.db.session import SessionLocal
from app.models import MailboxStatus, User, UserStatus
from tests.conftest import PASSWORD, FakeJobs, FakeOutbox, create_user, login
from tests.test_admin_realtime import make_user, sign_in

ADMIN = "/api/v1/admin/users"
NEW = {"full_name": "Jane Roe", "username": "Jane.Roe", "recovery_email": "JANE@Example.org"}


async def as_admin(client: AsyncClient, outbox: FakeOutbox) -> None:
    await make_user(client, outbox, "boss", role="admin")
    await sign_in(client, "boss")


async def activate(client: AsyncClient, token: str, password: str = PASSWORD) -> int:
    r = await client.post("/api/v1/auth/activate",
                          json={"token": token, "password": password, "confirm_password": password})
    return r.status_code


async def test_admin_creates_pending_account_and_emails_setup_link(
        client: AsyncClient, outbox: FakeOutbox, jobs: FakeJobs) -> None:
    await as_admin(client, outbox)
    r = await client.post(ADMIN, json=NEW)
    assert r.status_code == 201, r.text
    body = r.json()
    assert (body["email"], body["status"], body["mailbox_status"]) == (
        "jane.roe@techomato.com", "pending_verification", "not_provisioned")
    mail = outbox.sent[-1]
    assert (mail["template"], mail["to"]) == ("account_ready", "jane@example.org")
    assert mail["context"]["link"].startswith("http://app.test/activate?token=")
    assert ("provision", body["id"]) not in jobs.calls  # no mailbox until the employee has a password
    r = await client.post("/api/v1/auth/login", json={"identifier": "jane.roe", "password": PASSWORD})
    assert r.status_code == 401


async def test_setup_link_sets_password_activates_and_provisions(
        client: AsyncClient, outbox: FakeOutbox, jobs: FakeJobs) -> None:
    await as_admin(client, outbox)
    await client.post(ADMIN, json=NEW)
    token = outbox.token("account_ready")
    assert await activate(client, token, "password1") == 422  # weak: rejected, link still usable
    assert await activate(client, token) == 200
    assert await activate(client, token) == 400  # single use
    async with SessionLocal() as db:
        user = (await db.execute(select(User).where(User.username == "jane.roe"))).scalar_one()
    assert user.status == UserStatus.ACTIVE and user.recovery_email_verified_at
    assert user.mailbox_status == MailboxStatus.NOT_PROVISIONED and user.mailbox_password_hash
    assert ("provision", str(user.id)) in jobs.calls
    await login(client, identifier="jane.roe")


async def test_resend_setup_replaces_the_link(client: AsyncClient, outbox: FakeOutbox) -> None:
    await as_admin(client, outbox)
    user_id = (await client.post(ADMIN, json=NEW)).json()["id"]
    old = outbox.token("account_ready")
    assert (await client.post(f"{ADMIN}/{user_id}/resend-setup")).status_code == 204
    new = outbox.token("account_ready")
    assert new != old
    assert await activate(client, old) == 400
    assert await activate(client, new) == 200
    r = await client.post(f"{ADMIN}/{user_id}/resend-setup")
    assert (r.status_code, r.json()["error"]["code"]) == (409, "already_set_up")


@pytest.mark.parametrize(("overrides", "status", "code"), [
    ({"username": "koushik.mallik"}, 409, "username_taken"),  # mailbox already on the mail server
    ({"username": "hello"}, 409, "username_taken"),  # alias on the mail server
    ({"username": "postmaster"}, 409, "username_reserved"),
    ({"username": "a..b"}, 422, None),
    ({"recovery_email": "someone@techomato.com"}, 422, "recovery_email_internal"),
    ({"recovery_email": "boss@example.org"}, 409, "recovery_email_limit"),  # the admin's own
])
async def test_create_refuses(client: AsyncClient, outbox: FakeOutbox, overrides: dict, status: int,
                              code: str | None) -> None:
    await as_admin(client, outbox)
    r = await client.post(ADMIN, json=NEW | overrides)
    assert r.status_code == status, r.text
    if code:
        assert r.json()["error"]["code"] == code


async def test_only_admins_create_accounts(client: AsyncClient, outbox: FakeOutbox) -> None:
    await create_user(client, outbox)
    client.headers["X-CSRF-Token"] = await login(client)
    assert (await client.post(ADMIN, json=NEW)).status_code == 403


@pytest.mark.parametrize("path", ["/register", "/registration", "/availability", "/verify-email",
                                  "/resend-verification"])
async def test_self_sign_up_is_gone(client: AsyncClient, path: str) -> None:
    assert (await client.post(f"/api/v1/auth{path}", json={})).status_code in (404, 405)
