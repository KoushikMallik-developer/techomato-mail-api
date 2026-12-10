import pytest
from httpx import ASGITransport, AsyncClient

from app.core.errors import Conflict
from app.main import app
from tests.conftest import PASSWORD, FakeOutbox, create_user, login

NEW_PASSWORD = "Brand-new-pass-77"


async def test_get_and_update_profile(client: AsyncClient, outbox: FakeOutbox) -> None:
    await create_user(client, outbox)
    csrf = await login(client)
    me = (await client.get("/api/v1/users/me")).json()
    assert me["status"] == "active"
    assert me["mailbox_status"] == "not_provisioned"
    assert me["profile"]["theme"] == "system"

    r = await client.patch("/api/v1/users/me", headers={"X-CSRF-Token": csrf},
                           json={"full_name": "Johnny Doe", "theme": "dark", "timezone": "Asia/Kolkata"})
    assert r.status_code == 200, r.text
    assert r.json()["full_name"] == "Johnny Doe"
    assert r.json()["profile"] == {"display_name": "John Doe", "timezone": "Asia/Kolkata", "language": "en",
                                   "theme": "dark", "density": "default",
                                   "signature_html": None, "page_size": 50}


async def test_profile_rejects_bad_values_and_protected_fields(client: AsyncClient, outbox: FakeOutbox) -> None:
    await create_user(client, outbox)
    csrf = await login(client)
    for body in ({"timezone": "Mars/Base"}, {"theme": "neon"}, {"role": "super_admin"}, {"email": "x@y.z"}):
        r = await client.patch("/api/v1/users/me", headers={"X-CSRF-Token": csrf}, json=body)
        assert r.status_code == 422, body


async def test_change_password_signs_out_other_devices(client: AsyncClient, outbox: FakeOutbox) -> None:
    await create_user(client, outbox)
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test",
                           headers={"X-Requested-With": "Techomato Email"}) as other:
        await login(other)
        csrf = await login(client)
        r = await client.post("/api/v1/auth/change-password", headers={"X-CSRF-Token": csrf},
                              json={"current_password": PASSWORD, "new_password": NEW_PASSWORD})
        assert r.status_code == 200, r.text
        assert (await other.get("/api/v1/users/me")).status_code == 401
    assert (await client.get("/api/v1/users/me")).status_code == 200
    assert outbox.sent[-1]["template"] == "password_changed"
    await login(client, password=NEW_PASSWORD)


async def test_change_password_checks_current_and_policy(client: AsyncClient, outbox: FakeOutbox) -> None:
    await create_user(client, outbox)
    csrf = await login(client)
    r = await client.post("/api/v1/auth/change-password", headers={"X-CSRF-Token": csrf},
                          json={"current_password": "nope-nope-1", "new_password": NEW_PASSWORD})
    assert r.json()["error"]["code"] == "invalid_credentials"
    r = await client.post("/api/v1/auth/change-password", headers={"X-CSRF-Token": csrf},
                          json={"current_password": PASSWORD, "new_password": "weak"})
    assert r.json()["error"]["code"] == "weak_password"


async def test_password_reset_flow(client: AsyncClient, outbox: FakeOutbox) -> None:
    await create_user(client, outbox)
    await login(client)
    r = await client.post("/api/v1/auth/forgot-password", json={"identifier": "john.doe@techomato.com"})
    assert r.status_code == 202
    assert outbox.sent[-1]["to"] == "john@example.org"
    token = outbox.token("password_reset")

    r = await client.post("/api/v1/auth/reset-password",
                          json={"token": token, "password": NEW_PASSWORD, "confirm_password": NEW_PASSWORD})
    assert r.status_code == 200, r.text
    assert (await client.get("/api/v1/users/me")).status_code == 401  # all sessions revoked
    r = await client.post("/api/v1/auth/login", json={"identifier": "john.doe", "password": PASSWORD})
    assert r.status_code == 401
    await login(client, password=NEW_PASSWORD)
    # single use
    r = await client.post("/api/v1/auth/reset-password",
                          json={"token": token, "password": "Another-pass-88", "confirm_password": "Another-pass-88"})
    assert r.json()["error"]["code"] == "invalid_token"


async def test_forgot_password_does_not_reveal_accounts(client: AsyncClient, outbox: FakeOutbox) -> None:
    r = await client.post("/api/v1/auth/forgot-password", json={"identifier": "ghost"})
    assert r.status_code == 202
    assert outbox.sent == []


async def test_delete_account(client: AsyncClient, outbox: FakeOutbox) -> None:
    await create_user(client, outbox)
    csrf = await login(client)
    r = await client.request("DELETE", "/api/v1/users/me", headers={"X-CSRF-Token": csrf},
                             json={"password": "wrong-pass-1"})
    assert r.status_code == 400
    for _ in range(4):  # five wrong guesses in all, as for changing the password
        await client.request("DELETE", "/api/v1/users/me", headers={"X-CSRF-Token": csrf},
                             json={"password": "wrong-pass-1"})
    r = await client.request("DELETE", "/api/v1/users/me", headers={"X-CSRF-Token": csrf}, json={"password": PASSWORD})
    assert r.status_code == 429  # the guessing budget is spent, even for the right password
    from app.api.deps import get_redis  # noqa: PLC0415
    await get_redis().flushdb()
    r = await client.request("DELETE", "/api/v1/users/me", headers={"X-CSRF-Token": csrf},
                             json={"password": PASSWORD})
    assert r.status_code == 204
    assert (await client.post("/api/v1/auth/login",
                              json={"identifier": "john.doe", "password": PASSWORD})).status_code == 401
    # the address is never released: an admin can't create it again
    with pytest.raises(Conflict):
        await create_user(client, outbox)
