import pytest
from httpx import AsyncClient

from tests.conftest import FakeOutbox, create_user, register_payload

API = "/api/v1/auth"


@pytest.mark.parametrize(("username", "available", "reason"), [
    ("new.person", True, None),
    ("Admin", False, "reserved"),
    ("post.master", False, "reserved"),
    ("a..b", False, "invalid"),
    (".abc", False, "invalid"),
    ("ab", False, "invalid"),
])
async def test_availability(client: AsyncClient, username: str, available: bool, reason: str | None) -> None:
    r = await client.get(f"{API}/availability", params={"username": username})
    assert r.status_code == 200
    body = r.json()
    assert (body["available"], body["reason"]) == (available, reason)
    assert body["address"] == f"{username.lower()}@techomato.com"


async def test_availability_reports_taken(client: AsyncClient, outbox: FakeOutbox) -> None:
    await create_user(client, outbox, verify=False)
    r = await client.get(f"{API}/availability", params={"username": "John.Doe"})
    assert r.json() == {"username": "john.doe", "address": "john.doe@techomato.com", "available": False,
                        "reason": "taken"}


async def test_register_sends_verification_to_recovery_email(client: AsyncClient, outbox: FakeOutbox) -> None:
    payload = register_payload(username="Jane.Roe", recovery_email="JANE@Example.org")
    r = await client.post(f"{API}/register", json=payload)
    assert r.status_code == 201, r.text
    assert outbox.sent[-1]["template"] == "verify_email"
    assert outbox.sent[-1]["to"] == "jane@example.org"
    assert outbox.sent[-1]["context"]["address"] == "jane.roe@techomato.com"
    assert outbox.sent[-1]["context"]["link"].startswith("http://app.test/verify-email?token=")


@pytest.mark.parametrize("overrides", [
    {"confirm_password": "Something-else-9"},
    {"password": "short1A", "confirm_password": "short1A"},
    {"password": "onlyletters-here", "confirm_password": "onlyletters-here"},
    {"password": "johndoe-secret-1", "confirm_password": "johndoe-secret-1"},  # contains username
    {"password": "password123", "confirm_password": "password123"},
    {"accept_terms": False},
    {"username": "bad name"},
    {"recovery_email": "not-an-email"},
    {"phone": "call me"},
    {"role": "admin"},  # extra fields are rejected, so nobody can self-assign a role
])
async def test_register_validation(client: AsyncClient, overrides: dict) -> None:
    r = await client.post(f"{API}/register", json=register_payload(**overrides))
    assert r.status_code == 422, r.text
    assert r.json()["error"]["code"] == "validation_error"


async def test_duplicate_username_rejected(client: AsyncClient, outbox: FakeOutbox) -> None:
    await create_user(client, outbox, verify=False)
    r = await client.post(f"{API}/register", json=register_payload(recovery_email="other@example.org"))
    assert r.status_code == 409
    assert r.json()["error"]["code"] == "username_taken"


async def test_reserved_username_rejected(client: AsyncClient, outbox: FakeOutbox) -> None:
    r = await client.post(f"{API}/register", json=register_payload(username="postmaster"))
    assert r.status_code == 409
    assert r.json()["error"]["code"] == "username_reserved"


async def test_recovery_email_account_cap(client: AsyncClient, outbox: FakeOutbox) -> None:
    await create_user(client, outbox, verify=False)
    r = await client.post(f"{API}/register", json=register_payload(username="john.two"))
    assert r.status_code == 409
    assert r.json()["error"]["code"] == "recovery_email_limit"


async def test_registration_rate_limited_per_ip(client: AsyncClient, outbox: FakeOutbox) -> None:
    for i in range(5):
        r = await client.post(f"{API}/register", json=register_payload(username=f"user{i}x",
                                                                         recovery_email=f"u{i}@example.org"))
        assert r.status_code == 201, r.text
    r = await client.post(f"{API}/register", json=register_payload(username="user9x", recovery_email="u9@example.org"))
    assert r.status_code == 429
    assert "Retry-After" in r.headers


async def test_verify_email_activates_and_is_single_use(client: AsyncClient, outbox: FakeOutbox) -> None:
    await create_user(client, outbox, verify=False)
    token = outbox.token("verify_email")
    assert (await client.post(f"{API}/verify-email", json={"token": token})).status_code == 200
    assert outbox.sent[-1]["template"] == "welcome"
    r = await client.post(f"{API}/verify-email", json={"token": token})
    assert r.status_code == 400
    assert r.json()["error"]["code"] == "invalid_token"


async def test_unverified_user_cannot_log_in(client: AsyncClient, outbox: FakeOutbox) -> None:
    payload = await create_user(client, outbox, verify=False)
    r = await client.post(f"{API}/login", json={"identifier": "john.doe", "password": payload["password"]})
    assert r.status_code == 403
    assert r.json()["error"]["code"] == "email_not_verified"


async def test_resend_verification_replaces_old_token(client: AsyncClient, outbox: FakeOutbox) -> None:
    await create_user(client, outbox, verify=False)
    old = outbox.token("verify_email")
    r = await client.post(f"{API}/resend-verification", json={"identifier": "john.doe"})
    assert r.status_code == 202
    new = outbox.token("verify_email")
    assert new != old
    assert (await client.post(f"{API}/verify-email", json={"token": old})).status_code == 400
    assert (await client.post(f"{API}/verify-email", json={"token": new})).status_code == 200


async def test_resend_for_unknown_account_looks_identical(client: AsyncClient, outbox: FakeOutbox) -> None:
    r = await client.post(f"{API}/resend-verification", json={"identifier": "nobody"})
    assert r.status_code == 202
    assert outbox.sent == []
