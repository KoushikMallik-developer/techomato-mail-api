import pytest
from httpx import ASGITransport, AsyncClient
from sqlalchemy import update

from app.core.config import get_settings
from app.db.session import SessionLocal
from app.main import app
from app.models import User, UserStatus
from tests.conftest import PASSWORD, FakeOutbox, create_user, login

API = "/api/v1/auth"


async def raw_client(cookie: str) -> AsyncClient:
    """A client without a cookie jar, to replay a specific cookie value."""
    return AsyncClient(transport=ASGITransport(app=app), base_url="http://test",
                       headers={"X-Requested-With": "Techomato Email", "Cookie": cookie})


@pytest.mark.parametrize("identifier", ["john.doe", "JOHN.DOE@techomato.com"])
async def test_login_sets_httponly_cookies(client: AsyncClient, outbox: FakeOutbox, identifier: str) -> None:
    await create_user(client, outbox)
    r = await client.post(f"{API}/login", json={"identifier": identifier, "password": PASSWORD})
    assert r.status_code == 200, r.text
    assert r.json()["user"]["email"] == "john.doe@techomato.com"
    assert "password_hash" not in r.json()["user"]
    cookies = r.headers.get_list("set-cookie")
    access = next(c for c in cookies if c.startswith("techomato_access="))
    refresh = next(c for c in cookies if c.startswith("techomato_refresh="))
    assert "HttpOnly" in access and "SameSite=lax" in access
    assert "Path=/api/v1/auth" in refresh and "HttpOnly" in refresh
    assert (await client.get("/api/v1/users/me")).status_code == 200


async def test_wrong_password_and_unknown_user_look_the_same(client: AsyncClient, outbox: FakeOutbox) -> None:
    await create_user(client, outbox)
    a = await client.post(f"{API}/login", json={"identifier": "john.doe", "password": "Wrong-pass-123"})
    b = await client.post(f"{API}/login", json={"identifier": "ghost", "password": "Wrong-pass-123"})
    assert a.status_code == b.status_code == 401
    assert a.json() == b.json()


async def test_account_locks_after_repeated_failures(client: AsyncClient, outbox: FakeOutbox) -> None:
    await create_user(client, outbox)
    for i in range(5):
        # alternate login forms: they must share one counter
        ident = "john.doe" if i % 2 else "john.doe@techomato.com"
        await client.post(f"{API}/login", json={"identifier": ident, "password": "Wrong-pass-123"})
    r = await client.post(f"{API}/login", json={"identifier": "john.doe", "password": PASSWORD})
    assert r.status_code == 429
    assert r.json()["error"]["code"] == "account_locked"


async def test_one_address_cannot_lock_the_owner_out_but_many_can_stop_guessing(
        client: AsyncClient, outbox: FakeOutbox, monkeypatch: pytest.MonkeyPatch) -> None:
    await create_user(client, outbox)
    monkeypatch.setattr(get_settings(), "login_max_failures_account", 1)  # per address 1, account-wide 20

    async def attempt(ip: str, password: str):  # noqa: ANN202
        async with AsyncClient(transport=ASGITransport(app=app, client=(ip, 1)), base_url="http://test",
                               headers={"X-Requested-With": "Techomato Email"}) as c:
            return await c.post(f"{API}/login", json={"identifier": "john.doe", "password": password})

    assert (await attempt("10.1.0.1", "Wrong-pass-123")).status_code == 401
    assert (await attempt("10.1.0.1", PASSWORD)).status_code == 429  # that address is locked
    assert (await attempt("10.1.0.2", PASSWORD)).status_code == 200  # the owner, elsewhere, is not
    for i in range(3, 22):
        await attempt(f"10.1.0.{i}", "Wrong-pass-123")
    r = await attempt("10.1.0.99", PASSWORD)  # 20 addresses guessed: the account is shut for everyone
    assert r.status_code == 429 and r.json()["error"]["code"] == "account_locked"


async def test_ip_login_rate_limit(client: AsyncClient, outbox: FakeOutbox, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(get_settings(), "login_rate_limit_ip", 3)
    for _ in range(3):
        await client.post(f"{API}/login", json={"identifier": "x", "password": "y"})
    r = await client.post(f"{API}/login", json={"identifier": "x", "password": "y"})
    assert r.status_code == 429


async def test_suspended_user_cannot_log_in_and_loses_access(client: AsyncClient, outbox: FakeOutbox) -> None:
    await create_user(client, outbox)
    await login(client)
    async with SessionLocal() as db:
        await db.execute(update(User).values(status=UserStatus.SUSPENDED))
        await db.commit()
    assert (await client.get("/api/v1/users/me")).status_code == 401
    r = await client.post(f"{API}/login", json={"identifier": "john.doe", "password": PASSWORD})
    assert r.status_code == 403
    assert r.json()["error"]["code"] == "account_suspended"


async def test_refresh_rotates_token(client: AsyncClient, outbox: FakeOutbox) -> None:
    await create_user(client, outbox)
    await login(client)
    old = client.cookies.get("techomato_refresh")
    r = await client.post(f"{API}/refresh")
    assert r.status_code == 200, r.text
    assert client.cookies.get("techomato_refresh") != old
    assert r.json()["csrf_token"]


async def test_refresh_reuse_after_grace_revokes_session(client: AsyncClient, outbox: FakeOutbox,
                                                         monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(get_settings(), "refresh_reuse_grace_seconds", 0)
    await create_user(client, outbox)
    await login(client)
    stolen = client.cookies.get("techomato_refresh")
    assert (await client.post(f"{API}/refresh")).status_code == 200

    async with await raw_client(f"techomato_refresh={stolen}") as attacker:
        r = await attacker.post(f"{API}/refresh")
    assert r.json()["error"]["code"] == "session_expired"
    # the legitimate holder is signed out too — the whole session is burned
    assert (await client.post(f"{API}/refresh")).status_code == 401
    assert (await client.get("/api/v1/users/me")).status_code == 401


async def test_refresh_race_within_grace_keeps_session(client: AsyncClient, outbox: FakeOutbox) -> None:
    await create_user(client, outbox)
    await login(client)
    old = client.cookies.get("techomato_refresh")
    assert (await client.post(f"{API}/refresh")).status_code == 200
    async with await raw_client(f"techomato_refresh={old}") as other_tab:
        r = await other_tab.post(f"{API}/refresh")
    assert r.json()["error"]["code"] == "refresh_raced"
    assert (await client.get("/api/v1/users/me")).status_code == 200


async def test_refresh_without_cookie(client: AsyncClient) -> None:
    r = await client.post(f"{API}/refresh")
    assert r.status_code == 401


async def test_logout_revokes_session(client: AsyncClient, outbox: FakeOutbox) -> None:
    await create_user(client, outbox)
    csrf = await login(client)
    access = client.cookies.get("techomato_access")
    r = await client.post(f"{API}/logout", headers={"X-CSRF-Token": csrf})
    assert r.status_code == 204
    # even a copy of the still-unexpired JWT no longer works
    async with await raw_client(f"techomato_access={access}") as c:
        assert (await c.get("/api/v1/users/me")).status_code == 401


async def test_session_listing_and_remote_revoke(client: AsyncClient, outbox: FakeOutbox) -> None:
    await create_user(client, outbox)
    await login(client)  # device A
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test",
                           headers={"X-Requested-With": "Techomato Email", "User-Agent": "phone"}) as phone:
        await login(phone)  # device B
        csrf = (await client.get(f"{API}/session")).json()["csrf_token"]
        sessions = (await client.get(f"{API}/sessions")).json()
        assert len(sessions) == 2
        other = next(s for s in sessions if not s["current"])
        r = await client.delete(f"{API}/sessions/{other['id']}", headers={"X-CSRF-Token": csrf})
        assert r.status_code == 204
        assert (await phone.get("/api/v1/users/me")).status_code == 401
    assert (await client.get("/api/v1/users/me")).status_code == 200


async def test_cannot_revoke_someone_elses_session(client: AsyncClient, outbox: FakeOutbox) -> None:
    await create_user(client, outbox)
    await create_user(client, outbox, username="mary.major", recovery_email="mary@example.org")
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test",
                           headers={"X-Requested-With": "Techomato Email"}) as mary:
        await login(mary, "mary.major")
        mary_session = (await mary.get(f"{API}/sessions")).json()[0]["id"]
        csrf = await login(client)
        r = await client.delete(f"{API}/sessions/{mary_session}", headers={"X-CSRF-Token": csrf})
        assert r.status_code == 404
        assert (await mary.get("/api/v1/users/me")).status_code == 200


async def test_login_history(client: AsyncClient, outbox: FakeOutbox) -> None:
    await create_user(client, outbox)
    await client.post(f"{API}/login", json={"identifier": "john.doe", "password": "Wrong-pass-123"})
    await login(client)
    history = (await client.get(f"{API}/login-history")).json()
    assert [h["action"] for h in history] == ["login.succeeded", "login.failed"]
    assert history[0]["ip"] == "10.0.0.1"
