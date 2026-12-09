"""The existing MariaDB `mailserver` schema (inspected 2026-11-30):

    virtual_domains(id, name UNIQUE)
    virtual_users(id, domain_id -> virtual_domains, email UNIQUE, password)
    virtual_aliases(id, domain_id, source, destination)

Dovecot authenticates against virtual_users (password_query on `email`). This module is the only
code that touches MariaDB, and every write is scoped to a row id the app created.
"""

from dataclasses import dataclass

from sqlalchemy import bindparam, text
from sqlalchemy.ext.asyncio import AsyncEngine, create_async_engine
from sqlalchemy.pool import NullPool

from app.core.config import get_settings


@dataclass(frozen=True)
class MailboxRow:
    id: int
    email: str
    password: str


def create_mailbox_engine(url: str, *, pooled: bool) -> AsyncEngine:
    kwargs = {"pool_size": 2, "max_overflow": 2, "pool_recycle": 1800, "pool_pre_ping": True} if pooled else {
        "poolclass": NullPool}
    return create_async_engine(url, **kwargs)


class MailboxDirectory:
    def __init__(self, engine: AsyncEngine) -> None:
        self.engine = engine

    async def find(self, email: str) -> MailboxRow | None:
        async with self.engine.connect() as conn:
            row = (await conn.execute(text("SELECT id, email, password FROM virtual_users WHERE email = :e"),
                                      {"e": email})).first()
        return MailboxRow(row.id, row.email, row.password) if row else None

    async def address_in_use(self, email: str) -> bool:
        """True if the address is a mailbox or an alias source (e.g. postmaster@)."""
        async with self.engine.connect() as conn:
            hit = (await conn.execute(text(
                "SELECT 1 FROM virtual_users WHERE email = :e "
                "UNION ALL SELECT 1 FROM virtual_aliases WHERE source = :e LIMIT 1"), {"e": email})).first()
        return hit is not None

    async def aliases(self, emails: list[str]) -> set[str]:
        """Which of these addresses are alias sources. An alias may forward anywhere, so it is not a mailbox."""
        if not emails:
            return set()
        async with self.engine.connect() as conn:
            rows = await conn.execute(text("SELECT source FROM virtual_aliases WHERE source IN :e")
                                      .bindparams(bindparam("e", expanding=True)), {"e": emails})
        return {r.source.lower() for r in rows}

    async def domain_id(self, name: str) -> int | None:
        async with self.engine.connect() as conn:
            return (await conn.execute(text("SELECT id FROM virtual_domains WHERE name = :n"), {"n": name})).scalar()

    async def create(self, domain_id: int, email: str, password_hash: str) -> int:
        """Raises IntegrityError if the address already exists (UNIQUE email)."""
        async with self.engine.begin() as conn:
            result = await conn.execute(
                text("INSERT INTO virtual_users (domain_id, email, password) VALUES (:d, :e, :p)"),
                {"d": domain_id, "e": email, "p": password_hash})
            return int(result.lastrowid)

    async def set_password(self, row_id: int, email: str, password_hash: str) -> bool:
        async with self.engine.begin() as conn:
            result = await conn.execute(
                text("UPDATE virtual_users SET password = :p WHERE id = :i AND email = :e"),
                {"p": password_hash, "i": row_id, "e": email})
        return result.rowcount == 1

    async def delete(self, row_id: int, email: str) -> bool:
        """Compensation only: removes a row the app created. Never touches Maildir data."""
        async with self.engine.begin() as conn:
            result = await conn.execute(text("DELETE FROM virtual_users WHERE id = :i AND email = :e"),
                                        {"i": row_id, "e": email})
        return result.rowcount == 1


_api_directory: MailboxDirectory | None = None


def get_mailbox_directory() -> MailboxDirectory | None:
    """Pooled directory for the API process; None when MARIADB_URL is not configured (UI-only dev)."""
    global _api_directory
    url = get_settings().mariadb_url
    if url and _api_directory is None:
        _api_directory = MailboxDirectory(create_mailbox_engine(url, pooled=True))
    return _api_directory
