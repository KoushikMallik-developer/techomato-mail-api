"""Test environment: separate Postgres and MariaDB test schemas, Redis DB 15, and fake
outbox/job queue — no real email is sent and the real mail server is never contacted."""

import os
import re
import uuid
from collections.abc import AsyncIterator
from typing import Any

import pytest
import pytest_asyncio

os.environ.update({
    "ENVIRONMENT": "test",
    "DATABASE_URL": os.environ.get("TEST_DATABASE_URL",
                                   "postgresql+asyncpg://email:email-dev-password@postgres:5432/email_test"),
    "REDIS_URL": os.environ.get("TEST_REDIS_URL", "redis://redis:6379/15"),
    "COOKIE_SECURE": "false",
    "SECRET_KEY": "test-secret-key-0123456789abcdefghijklmnopqrstuvwxyz",
    "FRONTEND_URL": "http://app.test",
    "CORS_ORIGINS": '["http://app.test"]',
    "MARIADB_URL": os.environ.get(
        "TEST_MARIADB_URL", "mysql+aiomysql://email_provisioner:email-dev-provisioner@mariadb-dev:3306/mailserver_test"),
    "MAILBOX_PASSWORD_SCHEME": "SHA512-CRYPT",
    # dovecot-test: Dovecot 2.3.21 reading mailserver_test, with the proposed master-user config
    "IMAP_HOST": os.environ.get("TEST_IMAP_HOST", "dovecot-test"),
    "IMAP_PORT": "143",
    "IMAP_SSL": "false",
    "SUBMISSION_HOST": os.environ.get("TEST_SUBMISSION_HOST", "mailpit"),  # Mailpit catches everything
    "SUBMISSION_PORT": "1025",
    "SUBMISSION_STARTTLS": "false",
})
MARIADB_ADMIN_URL = os.environ.get(
    "TEST_MARIADB_ADMIN_URL", "mysql+aiomysql://email_test_admin:email-dev-test-admin@mariadb-dev:3306/mailserver_test")
EXISTING_MAILBOX = "koushik.mallik@techomato.com"
EXISTING_HASH = "{SHA512-CRYPT}$6$existing$notarealhash"

from httpx import ASGITransport, AsyncClient  # noqa: E402
from sqlalchemy import select, text  # noqa: E402

from alembic import command  # noqa: E402
from alembic.config import Config  # noqa: E402
from app.api.deps import get_redis  # noqa: E402
from app.core.config import get_settings  # noqa: E402
from app.db.base import Base  # noqa: E402
from app.db.session import SessionLocal, engine  # noqa: E402
from app.main import app  # noqa: E402
from app.models import User  # noqa: E402
from app.provisioning.directory import MailboxDirectory, create_mailbox_engine  # noqa: E402
from app.provisioning.imap import ImapMailboxPreparer  # noqa: E402
from app.provisioning.service import ProvisioningService  # noqa: E402
from app.schemas.auth import CreateUserIn  # noqa: E402
from app.services.auth import AuthService, Client  # noqa: E402
from app.services.jobs import get_jobs  # noqa: E402
from app.services.notifications import get_outbox  # noqa: E402

PASSWORD = "Correct-horse-42"


def pytest_collection_modifyitems(items: list[pytest.Item]) -> None:
    marker = pytest.mark.asyncio(loop_scope="session")
    for item in items:
        if pytest_asyncio.is_async_test(item):
            item.add_marker(marker, append=False)


class FakeOutbox:
    def __init__(self) -> None:
        self.sent: list[dict[str, Any]] = []

    def send(self, template: str, to: str, context: dict[str, Any]) -> None:
        self.sent.append({"template": template, "to": to, "context": context})

    def token(self, template: str) -> str:
        link = next(m["context"]["link"] for m in reversed(self.sent) if m["template"] == template)
        return re.search(r"token=([\w-]+)", link).group(1)  # type: ignore[union-attr]


class FakeJobs:
    def __init__(self) -> None:
        self.calls: list[tuple[str, str]] = []

    def provision_mailbox(self, user_id: Any) -> None:
        self.calls.append(("provision", str(user_id)))

    def sync_mailbox_password(self, user_id: Any) -> None:
        self.calls.append(("sync_password", str(user_id)))

    def disable_mailbox(self, user_id: Any) -> None:
        self.calls.append(("disable", str(user_id)))

    def enable_mailbox(self, user_id: Any) -> None:
        self.calls.append(("enable", str(user_id)))

    def submit_message(self, message_id: Any, delay: int) -> None:
        self.calls.append(("submit", str(message_id)))

    def run_rules(self, user_id: Any) -> None:
        self.calls.append(("run_rules", str(user_id)))


@pytest.fixture(scope="session", autouse=True)
def migrated_db() -> None:
    """Runs the real migrations (down then up) so they are tested too."""
    cfg = Config("alembic.ini")
    command.downgrade(cfg, "base")
    command.upgrade(cfg, "head")


@pytest_asyncio.fixture(autouse=True)
async def clean_state() -> AsyncIterator[None]:
    tables = ", ".join(t.name for t in Base.metadata.sorted_tables)
    async with engine.begin() as conn:
        await conn.execute(text(f"TRUNCATE {tables} RESTART IDENTITY CASCADE"))
    await get_redis().flushdb()
    await reset_mailserver()
    yield


async def reset_mailserver() -> None:
    """Fresh copy of the production-like mailserver data: one domain, one pre-existing mailbox, one alias."""
    admin = create_mailbox_engine(MARIADB_ADMIN_URL, pooled=False)
    async with admin.begin() as conn:
        await conn.execute(text("SET FOREIGN_KEY_CHECKS = 0"))
        for table in ("virtual_aliases", "virtual_users", "virtual_domains"):
            await conn.execute(text(f"TRUNCATE {table}"))
        await conn.execute(text("SET FOREIGN_KEY_CHECKS = 1"))
        await conn.execute(text("INSERT INTO virtual_domains (id, name) VALUES (1, 'techomato.com')"))
        await conn.execute(text("INSERT INTO virtual_users (domain_id, email, password) VALUES (1, :e, :p)"),
                           {"e": EXISTING_MAILBOX, "p": EXISTING_HASH})
        await conn.execute(text("INSERT INTO virtual_aliases (domain_id, source, destination) "
                                "VALUES (1, 'hello@techomato.com', :e)"), {"e": EXISTING_MAILBOX})
    await admin.dispose()


@pytest.fixture(autouse=True)
def jobs() -> AsyncIterator[FakeJobs]:
    fake = FakeJobs()
    app.dependency_overrides[get_jobs] = lambda: fake
    yield fake
    app.dependency_overrides.pop(get_jobs, None)


@pytest.fixture
def outbox() -> AsyncIterator[FakeOutbox]:
    fake = FakeOutbox()
    app.dependency_overrides[get_outbox] = lambda: fake
    yield fake
    app.dependency_overrides.pop(get_outbox, None)


@pytest_asyncio.fixture
async def client(outbox: FakeOutbox) -> AsyncIterator[AsyncClient]:
    async with AsyncClient(transport=ASGITransport(app=app, client=("10.0.0.1", 1234)), base_url="http://test",
                           headers={"X-Requested-With": "Techomato Email", "User-Agent": "pytest"}) as c:
        yield c


async def create_user(client: AsyncClient, outbox: FakeOutbox, *, verify: bool = True, full_name: str = "John Doe",
                      username: str = "john.doe", recovery_email: str = "john@example.org",
                      password: str = PASSWORD) -> dict:
    """Creates the account as an admin does; verify=True then completes the emailed setup link."""
    async with SessionLocal() as db:
        svc = AuthService(db, get_redis(), get_settings(), outbox, FakeJobs(), None)
        await svc.create_account(CreateUserIn(full_name=full_name, username=username, recovery_email=recovery_email),
                                 None, Client(None, None))
    if verify:
        r = await client.post("/api/v1/auth/activate", json={
            "token": outbox.token("account_ready"), "password": password, "confirm_password": password})
        assert r.status_code == 200, r.text
    return {"full_name": full_name, "username": username, "recovery_email": recovery_email, "password": password}


async def login(client: AsyncClient, identifier: str = "john.doe", password: str = PASSWORD) -> str:
    """Signs in and returns the CSRF token."""
    r = await client.post("/api/v1/auth/login", json={"identifier": identifier, "password": password})
    assert r.status_code == 200, r.text
    return r.json()["csrf_token"]


@pytest_asyncio.fixture
async def mailbox(client: AsyncClient, outbox: FakeOutbox) -> str:
    """A signed-in user whose mailbox was provisioned in Dovecot for real. Unique per test → fresh Maildir."""
    username = f"t{uuid.uuid4().hex[:12]}"
    await create_user(client, outbox, username=username)
    engine = create_mailbox_engine(os.environ["MARIADB_URL"], pooled=False)
    async with SessionLocal() as db:
        user_id = (await db.execute(select(User.id).where(User.username == username))).scalar_one()
        svc = ProvisioningService(db, MailboxDirectory(engine), ImapMailboxPreparer(get_settings()), get_settings())
        assert await svc.provision(user_id) == "ready"
    await engine.dispose()
    client.headers["X-CSRF-Token"] = await login(client, identifier=username)
    return f"{username}@techomato.com"
