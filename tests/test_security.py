import uuid

import pytest
from httpx import ASGITransport, AsyncClient
from pydantic import ValidationError
from sqlalchemy import update

from app.core.config import Settings
from app.core.security import (
    create_access_token,
    csrf_token_for,
    csrf_token_valid,
    decode_access_token,
    hash_password,
    verify_password,
)
from app.db.session import SessionLocal
from app.main import app
from app.models import User
from app.schemas.auth import password_problems
from tests.conftest import FakeOutbox, create_user, login

# ---------- primitives ----------


def test_argon2id_hashing() -> None:
    h = hash_password("Correct-horse-42")
    assert h.startswith("$argon2id$")
    assert verify_password("Correct-horse-42", h)
    assert not verify_password("correct-horse-42", h)
    assert not verify_password("anything", None)
    assert not verify_password("anything", "not-a-hash")


def test_access_token_roundtrip_and_tampering() -> None:
    uid, sid = uuid.uuid4(), uuid.uuid4()
    token = create_access_token(uid, sid, "user")
    claims = decode_access_token(token)
    assert claims and claims["sub"] == str(uid) and claims["sid"] == str(sid)
    head, body, sig = token.split(".")
    assert decode_access_token(f"{head}.{body}.{sig[::-1]}") is None
    assert decode_access_token("garbage") is None


def test_csrf_token_bound_to_session() -> None:
    a, b = uuid.uuid4(), uuid.uuid4()
    assert csrf_token_valid(a, csrf_token_for(a))
    assert not csrf_token_valid(b, csrf_token_for(a))
    assert not csrf_token_valid(a, None)


def test_password_policy() -> None:
    assert password_problems("Correct-horse-42") == []
    assert password_problems("john.doe-1234567", "john.doe")


def test_production_config_refuses_unsafe_settings() -> None:
    base = {"secret_key": "x" * 40, "database_url": "postgresql+asyncpg://u:p@h/d", "environment": "production",
            "registration_mode": "invite", "cors_origins": ["https://tmail.techomato.com"],
            "cookie_secure": True, "smtp_starttls": True, "imap_ssl": True, "imap_verify_tls": True,
            "submission_starttls": True, "submission_verify_tls": True,
            "mariadb_url": "mysql+aiomysql://u:p@localhost/mailserver", "dovecot_master_user": "tmail",
            "dovecot_master_password": "m" * 32}
    Settings(**base)  # valid
    for bad in ({"registration_mode": "open"}, {"cookie_secure": False}, {"cors_origins": ["*"]},
                {"secret_key": "change-me" + "x" * 40}, {"smtp_starttls": False}, {"imap_ssl": False},
                {"mariadb_url": None},
                {"dovecot_master_user": None}, {"dovecot_master_password": None}):
        with pytest.raises(ValidationError):
            Settings(**(base | bad))


# ---------- HTTP-level protections ----------


async def test_unsafe_request_without_custom_header_is_rejected() -> None:
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as c:
        r = await c.post("/api/v1/auth/login", json={"identifier": "a", "password": "b"})
    assert r.status_code == 403
    assert r.json()["error"]["code"] == "csrf_failed"


async def test_authenticated_write_requires_csrf_token(client: AsyncClient, outbox: FakeOutbox) -> None:
    await create_user(client, outbox)
    csrf = await login(client)
    assert (await client.patch("/api/v1/users/me", json={"theme": "dark"})).status_code == 403
    r = await client.patch("/api/v1/users/me", json={"theme": "dark"}, headers={"X-CSRF-Token": "0" * 64})
    assert r.status_code == 403
    r = await client.patch("/api/v1/users/me", json={"theme": "dark"}, headers={"X-CSRF-Token": csrf})
    assert r.status_code == 200


async def test_cors_only_allows_configured_origin(client: AsyncClient) -> None:
    preflight = {"Access-Control-Request-Method": "POST", "Access-Control-Request-Headers": "x-requested-with"}
    good = await client.options("/api/v1/auth/login", headers={"Origin": "http://app.test", **preflight})
    bad = await client.options("/api/v1/auth/login", headers={"Origin": "https://evil.example", **preflight})
    assert good.headers.get("access-control-allow-origin") == "http://app.test"
    assert good.headers.get("access-control-allow-credentials") == "true"
    assert "access-control-allow-origin" not in bad.headers


async def test_security_headers(client: AsyncClient) -> None:
    r = await client.get("/api/v1/health/live")
    assert r.headers["x-content-type-options"] == "nosniff"
    assert r.headers["x-frame-options"] == "DENY"
    assert r.headers["cache-control"] == "no-store"


async def test_readiness_checks_dependencies(client: AsyncClient) -> None:
    r = await client.get("/api/v1/health/ready")
    assert r.status_code == 200
    assert r.json()["checks"] == {"postgres": "ok", "redis": "ok", "imap": "ok", "mariadb": "ok"}


async def test_readiness_reports_a_dependency_down(client: AsyncClient) -> None:
    from app.core.config import get_settings
    from app.main import app
    app.dependency_overrides[get_settings] = lambda: get_settings().model_copy(update={"imap_port": 1})
    try:
        r = await client.get("/api/v1/health/ready")
    finally:
        app.dependency_overrides.pop(get_settings, None)
    assert r.status_code == 503
    assert r.json() == {"status": "degraded",
                        "checks": {"postgres": "ok", "redis": "ok", "imap": "down", "mariadb": "ok"}}


async def test_errors_use_one_envelope(client: AsyncClient) -> None:
    r = await client.get("/api/v1/users/me")
    assert r.status_code == 401
    assert set(r.json()["error"]) == {"code", "message", "details"}


# ---------- RBAC ----------


async def test_admin_routes_require_admin_role(client: AsyncClient, outbox: FakeOutbox) -> None:
    assert (await client.get("/api/v1/admin/users")).status_code == 401
    await create_user(client, outbox)
    await login(client)
    assert (await client.get("/api/v1/admin/users")).status_code == 403

    async with SessionLocal() as db:
        await db.execute(update(User).values(role="admin"))
        await db.commit()
    r = await client.get("/api/v1/admin/users", params={"q": "JOHN"})
    assert r.status_code == 200
    assert r.json()["total"] == 1
    assert r.json()["items"][0]["email"] == "john.doe@techomato.com"


async def test_role_change_takes_effect_without_new_token(client: AsyncClient, outbox: FakeOutbox) -> None:
    """Role is read from the DB on every request, never trusted from the JWT."""
    await create_user(client, outbox)
    async with SessionLocal() as db:
        await db.execute(update(User).values(role="admin"))
        await db.commit()
    await login(client)
    assert (await client.get("/api/v1/admin/users")).status_code == 200
    async with SessionLocal() as db:
        await db.execute(update(User).values(role="user"))
        await db.commit()
    assert (await client.get("/api/v1/admin/users")).status_code == 403
