"""Mailbox provisioning against a MariaDB copy of the production schema (with production grants).
IMAP is faked: logging in to the real Dovecot is covered by the post-deploy smoke check."""

import asyncio
import concurrent.futures
import os
import uuid
from collections.abc import AsyncIterator
from unittest.mock import patch

import pytest
import pytest_asyncio
from httpx import AsyncClient
from sqlalchemy import select

from app.core.config import get_settings
from app.db.session import SessionLocal
from app.models import AuditLog, MailboxStatus, User
from app.provisioning.directory import MailboxDirectory, create_mailbox_engine
from app.provisioning.hashing import DISABLED_HASH, mailbox_password_hash, verify_mailbox_hash
from app.provisioning.imap import ImapError
from app.provisioning.service import ProvisioningService, RetryLater
from app.worker import tasks
from tests.conftest import EXISTING_HASH, EXISTING_MAILBOX, PASSWORD, FakeJobs, FakeOutbox, create_user, login

ADDRESS = "john.doe@techomato.com"


class FakePreparer:
    def __init__(self, fail: bool = False) -> None:
        self.fail, self.calls = fail, []

    def prepare(self, email: str, folders: list[str]) -> None:
        self.calls.append((email, folders))
        if self.fail:
            raise ImapError("master login failed")


@pytest_asyncio.fixture
async def directory() -> AsyncIterator[MailboxDirectory]:
    engine = create_mailbox_engine(os.environ["MARIADB_URL"], pooled=False)
    yield MailboxDirectory(engine)
    await engine.dispose()


async def run(directory: MailboxDirectory, method: str, user_id: uuid.UUID, *args, preparer=None):  # noqa: ANN001,ANN201
    async with SessionLocal() as db:
        svc = ProvisioningService(db, directory, preparer or FakePreparer(), get_settings())
        return await getattr(svc, method)(user_id, *args)


async def load(user_id: uuid.UUID) -> User:
    async with SessionLocal() as db:
        return await db.get(User, user_id)


async def verified_user(client: AsyncClient, outbox: FakeOutbox) -> uuid.UUID:
    await create_user(client, outbox)
    async with SessionLocal() as db:
        return (await db.execute(select(User.id).where(User.email == ADDRESS))).scalar_one()


# ---------- hashing ----------

@pytest.mark.parametrize("scheme", ["SHA512-CRYPT", "ARGON2ID"])
def test_mailbox_hash_is_dovecot_format_and_verifies(scheme: str) -> None:
    h = mailbox_password_hash(PASSWORD, scheme)
    assert h.startswith("{" + scheme + "}")
    assert verify_mailbox_hash(PASSWORD, h)
    assert not verify_mailbox_hash("wrong-password-1", h)
    assert mailbox_password_hash(PASSWORD, scheme) != h  # salted


def test_sha512_crypt_uses_strong_rounds() -> None:
    assert mailbox_password_hash(PASSWORD, "SHA512-CRYPT").startswith("{SHA512-CRYPT}$6$rounds=100000$")


def test_disabled_hash_never_verifies() -> None:
    assert not verify_mailbox_hash("", DISABLED_HASH)
    assert not verify_mailbox_hash("!disabled-by-tmail", DISABLED_HASH)


# ---------- availability against the existing mail server ----------

@pytest.mark.parametrize("username", ["koushik.mallik", "hello"])
async def test_existing_mailboxes_and_aliases_are_taken(client: AsyncClient, outbox: FakeOutbox, username: str) -> None:
    r = await client.get("/api/v1/auth/availability", params={"username": username})
    assert (r.json()["available"], r.json()["reason"]) == (False, "taken")
    r = await client.post("/api/v1/auth/register", json={
        "full_name": "X", "username": username, "password": PASSWORD, "confirm_password": PASSWORD,
        "recovery_email": "x@example.org", "accept_terms": True})
    assert r.status_code == 409


# ---------- registration → verification → provisioning ----------

async def test_registration_stores_only_hashes_and_verification_enqueues_provisioning(
        client: AsyncClient, outbox: FakeOutbox, jobs: FakeJobs) -> None:
    uid = await verified_user(client, outbox)
    user = await load(uid)
    assert verify_mailbox_hash(PASSWORD, user.mailbox_password_hash)
    assert PASSWORD not in (user.password_hash + user.mailbox_password_hash)
    assert jobs.calls == [("provision", str(uid))]


async def test_provision_creates_mailbox(client: AsyncClient, outbox: FakeOutbox, directory: MailboxDirectory) -> None:
    uid = await verified_user(client, outbox)
    preparer = FakePreparer()
    assert await run(directory, "provision", uid, preparer=preparer) == "ready"

    user = await load(uid)
    row = await directory.find(ADDRESS)
    assert row and row.id == user.mailbox_external_id
    assert row.password == user.mailbox_password_hash and verify_mailbox_hash(PASSWORD, row.password)
    assert user.mailbox_status == MailboxStatus.READY and user.mailbox_provisioned_at
    assert user.mailbox_quota_mb == get_settings().default_mailbox_quota_mb
    assert preparer.calls == [(ADDRESS, ["Drafts", "Sent", "Junk", "Trash", "Archive"])]
    # the pre-existing mailbox is untouched
    assert (await directory.find(EXISTING_MAILBOX)).password == EXISTING_HASH


async def test_provision_is_idempotent(client: AsyncClient, outbox: FakeOutbox, directory: MailboxDirectory) -> None:
    uid = await verified_user(client, outbox)
    await run(directory, "provision", uid)
    first = (await directory.find(ADDRESS)).id
    assert await run(directory, "provision", uid) == "noop"
    assert (await directory.find(ADDRESS)).id == first


async def test_resumes_after_crash_between_insert_and_recording_id(
        client: AsyncClient, outbox: FakeOutbox, directory: MailboxDirectory) -> None:
    uid = await verified_user(client, outbox)
    user = await load(uid)
    # The row exists with our salted hash, but PostgreSQL never learned its id.
    row_id = await directory.create(1, ADDRESS, user.mailbox_password_hash)
    assert await run(directory, "provision", uid) == "ready"
    assert (await load(uid)).mailbox_external_id == row_id


async def test_never_takes_over_someone_elses_mailbox(
        client: AsyncClient, outbox: FakeOutbox, directory: MailboxDirectory) -> None:
    uid = await verified_user(client, outbox)
    foreign_id = await directory.create(1, ADDRESS, "{SHA512-CRYPT}$6$foreign$hash")  # created outside TMail
    assert await run(directory, "provision", uid) == "failed"
    user = await load(uid)
    assert (user.mailbox_status, user.mailbox_error, user.mailbox_external_id) == ("failed", "address_conflict", None)
    # compensation must not delete it either
    await run(directory, "compensate", uid, "test")
    row = await directory.find(ADDRESS)
    assert row and row.id == foreign_id and row.password == "{SHA512-CRYPT}$6$foreign$hash"


async def test_imap_failure_then_compensation_rolls_back_only_our_row(
        client: AsyncClient, outbox: FakeOutbox, directory: MailboxDirectory) -> None:
    uid = await verified_user(client, outbox)
    with pytest.raises(ImapError):
        await run(directory, "provision", uid, preparer=FakePreparer(fail=True))
    assert await directory.find(ADDRESS)  # half-created: row exists, not ready
    assert (await load(uid)).mailbox_status == MailboxStatus.PENDING

    await run(directory, "compensate", uid, "ImapError")
    assert await directory.find(ADDRESS) is None
    assert await directory.find(EXISTING_MAILBOX)
    user = await load(uid)
    assert (user.mailbox_status, user.mailbox_error, user.mailbox_external_id) == ("failed", "ImapError", None)
    # a later retry (e.g. after an admin fixes Dovecot) starts cleanly
    assert await run(directory, "provision", uid) == "ready"


async def test_compensation_never_undoes_a_ready_mailbox(
        client: AsyncClient, outbox: FakeOutbox, directory: MailboxDirectory) -> None:
    uid = await verified_user(client, outbox)
    await run(directory, "provision", uid)
    await run(directory, "compensate", uid, "late")
    assert await directory.find(ADDRESS)
    assert (await load(uid)).mailbox_status == MailboxStatus.READY


async def test_missing_domain_fails_permanently(
        client: AsyncClient, outbox: FakeOutbox, directory: MailboxDirectory, monkeypatch: pytest.MonkeyPatch) -> None:
    uid = await verified_user(client, outbox)
    monkeypatch.setattr(get_settings(), "mail_domain", "not-hosted.example")
    assert await run(directory, "provision", uid) == "failed"
    assert (await load(uid)).mailbox_error == "domain_missing"


async def test_account_without_mailbox_hash_fails_until_password_reset(
        client: AsyncClient, outbox: FakeOutbox, jobs: FakeJobs, directory: MailboxDirectory) -> None:
    uid = await verified_user(client, outbox)
    async with SessionLocal() as db:  # simulate an account created before Phase 2
        (await db.get(User, uid)).mailbox_password_hash = None
        await db.commit()
    assert await run(directory, "provision", uid) == "failed"
    assert (await load(uid)).mailbox_error == "password_hash_missing"

    await client.post("/api/v1/auth/forgot-password", json={"identifier": "john.doe"})
    new = "Brand-new-pass-77"
    r = await client.post("/api/v1/auth/reset-password", json={
        "token": outbox.token("password_reset"), "password": new, "confirm_password": new})
    assert r.status_code == 200
    assert jobs.calls[-1] == ("provision", str(uid))
    assert await run(directory, "provision", uid) == "ready"


# ---------- password sync and account deletion ----------

async def test_password_change_syncs_mailbox_hash(
        client: AsyncClient, outbox: FakeOutbox, jobs: FakeJobs, directory: MailboxDirectory) -> None:
    uid = await verified_user(client, outbox)
    await run(directory, "provision", uid)
    csrf = await login(client)
    r = await client.post("/api/v1/auth/change-password", headers={"X-CSRF-Token": csrf},
                          json={"current_password": PASSWORD, "new_password": "Brand-new-pass-77"})
    assert r.status_code == 200
    assert jobs.calls[-1] == ("sync_password", str(uid))

    assert await run(directory, "sync_password", uid) == "synced"
    row = await directory.find(ADDRESS)
    assert verify_mailbox_hash("Brand-new-pass-77", row.password)
    assert not verify_mailbox_hash(PASSWORD, row.password)


async def test_sync_waits_for_running_provisioning(
        client: AsyncClient, outbox: FakeOutbox, directory: MailboxDirectory) -> None:
    uid = await verified_user(client, outbox)
    async with SessionLocal() as db:
        (await db.get(User, uid)).mailbox_status = MailboxStatus.PENDING
        await db.commit()
    with pytest.raises(RetryLater):
        await run(directory, "sync_password", uid)


async def test_delete_account_disables_mailbox_but_keeps_it(
        client: AsyncClient, outbox: FakeOutbox, jobs: FakeJobs, directory: MailboxDirectory) -> None:
    uid = await verified_user(client, outbox)
    await run(directory, "provision", uid)
    csrf = await login(client)
    r = await client.request("DELETE", "/api/v1/users/me", headers={"X-CSRF-Token": csrf}, json={"password": PASSWORD})
    assert r.status_code == 204
    assert jobs.calls[-1] == ("disable", str(uid))

    assert await run(directory, "disable", uid) == "disabled"
    row = await directory.find(ADDRESS)
    assert row.password == DISABLED_HASH and not verify_mailbox_hash(PASSWORD, row.password)
    assert (await load(uid)).mailbox_status == MailboxStatus.DISABLED
    assert await run(directory, "provision", uid) == "skipped"  # deleted users are never re-provisioned


async def test_provisioning_is_audited(client: AsyncClient, outbox: FakeOutbox, directory: MailboxDirectory) -> None:
    uid = await verified_user(client, outbox)
    await run(directory, "provision", uid)
    async with SessionLocal() as db:
        actions = (await db.execute(select(AuditLog.action).where(AuditLog.actor_user_id == uid))).scalars().all()
    assert "mailbox.provisioned" in actions


# ---------- task layer: retries exhausted → compensation ----------

async def test_task_compensates_after_last_retry(
        client: AsyncClient, outbox: FakeOutbox, monkeypatch: pytest.MonkeyPatch) -> None:
    uid = await verified_user(client, outbox)
    monkeypatch.setattr(get_settings(), "provisioning_max_retries", 0)
    calls: list[str] = []

    async def fake_run(fn):  # noqa: ANN001,ANN202
        class Svc:
            async def provision(self, _: uuid.UUID) -> str:
                calls.append("provision")
                raise ImapError("dovecot down")

            async def compensate(self, _: uuid.UUID, reason: str) -> None:
                calls.append(f"compensate:{reason}")
        return await fn(Svc())

    real_run = asyncio.run

    def run_sync(coro):  # noqa: ANN001,ANN202 - the task calls asyncio.run; we're already inside a loop
        with concurrent.futures.ThreadPoolExecutor(1) as ex:
            return ex.submit(real_run, coro).result()

    with patch.object(tasks, "_run_provisioning", fake_run), patch.object(tasks.asyncio, "run", run_sync):
        result = tasks.provision_mailbox.apply(args=(str(uid),)).get()
    assert result == "failed"
    assert calls == ["provision", "compensate:ImapError"]


async def test_existing_mailbox_signs_in_with_its_mailbox_password(
        client: AsyncClient, jobs: FakeJobs, directory: MailboxDirectory) -> None:
    row = await directory.find(EXISTING_MAILBOX)
    server_hash = mailbox_password_hash(PASSWORD, "SHA512-CRYPT")  # as the runbook creates mailboxes
    assert await directory.set_password(row.id, EXISTING_MAILBOX, server_hash)

    for identifier, password in (("koushik.mallik", "Wrong-password-42"), ("koushik.mallik@evil.example", PASSWORD)):
        r = await client.post("/api/v1/auth/login", json={"identifier": identifier, "password": password})
        assert r.status_code == 401
    assert jobs.calls == []

    await login(client, identifier="koushik.mallik")
    async with SessionLocal() as db:
        user = (await db.execute(select(User).where(User.email == EXISTING_MAILBOX))).unique().scalar_one()
    assert (user.status, user.mailbox_external_id, user.mailbox_password_hash) == ("active", row.id, server_hash)
    assert jobs.calls == [("provision", str(user.id))]

    # Setup gave up (e.g. Dovecot down on deploy day): the row existed before TMail, so it is never deleted.
    await run(directory, "compensate", user.id, "ImapError")
    assert (await directory.find(EXISTING_MAILBOX)).password == server_hash

    preparer = FakePreparer()
    assert await run(directory, "provision", user.id, preparer=preparer) == "ready"
    assert preparer.calls and (await directory.find(EXISTING_MAILBOX)).password == server_hash  # row untouched

    csrf = await login(client, identifier=EXISTING_MAILBOX)  # from now on, an ordinary TMail account
    assert len(jobs.calls) == 1
    r = await client.request("DELETE", "/api/v1/users/me", headers={"X-CSRF-Token": csrf}, json={"password": PASSWORD})
    assert (r.status_code, r.json()["error"]["code"]) == (409, "mailbox_managed")  # can't lock themselves out of TMail
    assert (await load(user.id)).status == "active"

    # Suspending/deleting in TMail leaves the mailbox usable from Thunderbird.
    assert await run(directory, "disable", user.id) == "disabled"
    assert (await directory.find(EXISTING_MAILBOX)).password == server_hash
    # The admin resets the password in MariaDB, then unsuspends: the reset must stick.
    reset_hash = mailbox_password_hash("Brand-new-pass-42", "SHA512-CRYPT")
    assert await directory.set_password(row.id, EXISTING_MAILBOX, reset_hash)
    assert await run(directory, "enable", user.id) == "enabled"
    assert (await directory.find(EXISTING_MAILBOX)).password == reset_hash
