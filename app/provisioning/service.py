"""Mailbox provisioning saga across PostgreSQL (app) and MariaDB (Dovecot), which share no transaction.

    not_provisioned/failed ──▶ pending ──(insert row, record id)──▶ (IMAP prepare) ──▶ ready
                                  └─ retries exhausted ──▶ compensate (delete OUR row only) ──▶ failed

Rules that make it safe to re-run at any point:
* A MariaDB row is "ours" only if its id is the one recorded in PostgreSQL, or its password equals
  our stored salted hash (covers a crash between INSERT and recording the id). Salted hashes are unique.
* A row that is not ours is never updated or deleted — the address is reported as a conflict.
* Mail data (Maildir) is never touched by any step, including compensation.
"""

import asyncio
import logging
import uuid

from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import Settings
from app.db.base import utcnow
from app.models import MailboxStatus, User, UserStatus
from app.provisioning.directory import MailboxDirectory, MailboxRow
from app.provisioning.hashing import DISABLED_HASH
from app.provisioning.imap import MailboxPreparer
from app.repositories.audit import AuditRepository

log = logging.getLogger(__name__)


class RetryLater(Exception):
    """Raised when a step must be retried by the task layer."""


class ProvisioningService:
    def __init__(self, db: AsyncSession, directory: MailboxDirectory, preparer: MailboxPreparer,
                 settings: Settings) -> None:
        self.db, self.directory, self.preparer, self.settings = db, directory, preparer, settings
        self.audit = AuditRepository(db)

    @staticmethod
    def _owns(user: User, row: MailboxRow) -> bool:
        return row.id == user.mailbox_external_id or row.password == user.mailbox_password_hash

    async def _fail(self, user: User, reason: str) -> str:
        user.mailbox_status, user.mailbox_error = MailboxStatus.FAILED, reason
        self.audit.record("mailbox.provisioning_failed", actor=user.id, target_type="mailbox",
                          target_id=user.email, reason=reason)
        await self.db.commit()
        log.error("mailbox provisioning failed", extra={"user_id": str(user.id), "reason": reason})
        return "failed"

    async def provision(self, user_id: uuid.UUID) -> str:
        user = await self.db.get(User, user_id)
        if not user or user.status != UserStatus.ACTIVE:
            return "skipped"
        if user.mailbox_status in (MailboxStatus.READY, MailboxStatus.DISABLED):
            return "noop"
        if not user.mailbox_password_hash:
            # Accounts created before Phase 2 have no mailbox hash; a password reset/change creates one.
            return await self._fail(user, "password_hash_missing")

        user.mailbox_status, user.mailbox_error = MailboxStatus.PENDING, None
        await self.db.commit()

        row = await self.directory.find(user.email)
        if row is None:
            domain_id = await self.directory.domain_id(self.settings.mail_domain)
            if domain_id is None:
                return await self._fail(user, "domain_missing")
            try:
                row_id = await self.directory.create(domain_id, user.email, user.mailbox_password_hash)
                row = MailboxRow(row_id, user.email, user.mailbox_password_hash)
            except IntegrityError:  # created concurrently — fall through to the ownership check
                row = await self.directory.find(user.email)
                if row is None:
                    raise RetryLater("insert conflicted but row vanished") from None
        if not self._owns(user, row):
            return await self._fail(user, "address_conflict")

        if user.mailbox_external_id != row.id:
            user.mailbox_external_id = row.id
            await self.db.commit()
        if row.password != user.mailbox_password_hash:  # password changed while the saga was running
            await self.directory.set_password(row.id, user.email, user.mailbox_password_hash)

        await asyncio.to_thread(self.preparer.prepare, user.email, self.settings.mailbox_default_folders)

        user.mailbox_status = MailboxStatus.READY
        user.mailbox_provisioned_at = utcnow()
        user.mailbox_quota_mb = user.mailbox_quota_mb or self.settings.default_mailbox_quota_mb
        self.audit.record("mailbox.provisioned", actor=user.id, target_type="mailbox", target_id=user.email,
                          virtual_user_id=row.id)
        await self.db.commit()
        log.info("mailbox provisioned", extra={"user_id": str(user.id), "virtual_user_id": row.id})
        return "ready"

    async def compensate(self, user_id: uuid.UUID, reason: str) -> None:
        """After the last retry: remove the half-created row (if it is ours) and mark the mailbox failed."""
        user = await self.db.get(User, user_id)
        if not user or user.mailbox_status in (MailboxStatus.READY, MailboxStatus.DISABLED):
            return
        row = await self.directory.find(user.email)
        if row and self._owns(user, row) and not user.mailbox_preexisting:
            await self.directory.delete(row.id, user.email)
            log.warning("compensation removed virtual_users row", extra={"virtual_user_id": row.id})
        user.mailbox_external_id = None
        await self._fail(user, reason[:64])

    async def sync_password(self, user_id: uuid.UUID) -> str:
        """Copies the current mailbox hash from PostgreSQL to MariaDB (idempotent)."""
        user = await self.db.get(User, user_id)
        if not user or not user.mailbox_password_hash or user.mailbox_status == MailboxStatus.DISABLED:
            return "skipped"
        if user.mailbox_external_id is None:
            if user.mailbox_status == MailboxStatus.PENDING:
                raise RetryLater("provisioning in progress")  # it will write the latest hash itself
            return "skipped"
        if not await self.directory.set_password(user.mailbox_external_id, user.email, user.mailbox_password_hash):
            raise RetryLater("virtual_users row not found")
        return "synced"

    async def enable(self, user_id: uuid.UUID) -> str:
        """Undoes disable() for an un-suspended account: restores the stored hash."""
        user = await self.db.get(User, user_id)
        if (not user or user.mailbox_status != MailboxStatus.DISABLED or user.mailbox_external_id is None
                or not user.mailbox_password_hash):
            return "skipped"
        # disable() never touched a pre-existing row; writing our hash back could undo a password reset there.
        if not user.mailbox_preexisting and not await self.directory.set_password(
                user.mailbox_external_id, user.email, user.mailbox_password_hash):
            raise RetryLater("virtual_users row not found")
        user.mailbox_status = MailboxStatus.READY
        self.audit.record("mailbox.enabled", actor=user.id, target_type="mailbox", target_id=user.email)
        await self.db.commit()
        return "enabled"

    async def disable(self, user_id: uuid.UUID) -> str:
        """Blocks IMAP/SMTP logins for a deleted account. The row and Maildir are kept."""
        user = await self.db.get(User, user_id)
        if not user:
            return "skipped"
        if user.mailbox_external_id is not None and not user.mailbox_preexisting:  # theirs before this app: keep it
            await self.directory.set_password(user.mailbox_external_id, user.email, DISABLED_HASH)
        user.mailbox_status = MailboxStatus.DISABLED
        self.audit.record("mailbox.disabled", actor=user.id, target_type="mailbox", target_id=user.email)
        await self.db.commit()
        return "disabled"
