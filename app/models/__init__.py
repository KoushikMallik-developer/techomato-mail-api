"""PostgreSQL models. Mail content never lives here — Dovecot/Maildir is the source of truth."""

import uuid
from datetime import datetime
from enum import StrEnum
from typing import Any

from sqlalchemy import (
    BigInteger,
    Boolean,
    CheckConstraint,
    DateTime,
    ForeignKey,
    Index,
    Integer,
    LargeBinary,
    String,
    Text,
    UniqueConstraint,
    func,
)
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.db.base import Base, Timestamps, UUIDPk


class Role(StrEnum):
    USER = "user"
    ADMIN = "admin"
    SUPER_ADMIN = "super_admin"


class UserStatus(StrEnum):
    PENDING_VERIFICATION = "pending_verification"
    ACTIVE = "active"
    SUSPENDED = "suspended"
    DELETED = "deleted"


class MailboxStatus(StrEnum):
    NOT_PROVISIONED = "not_provisioned"
    PENDING = "pending"
    READY = "ready"
    FAILED = "failed"
    DISABLED = "disabled"  # account deleted: login blocked, Maildir kept


class SendStatus(StrEnum):
    QUEUED = "queued"  # waiting out the undo window / for the worker
    ACCEPTED = "accepted"  # Postfix answered 250: queued there for delivery via Brevo, not "delivered"
    FAILED = "failed"
    CANCELLED = "cancelled"  # undone by the user before submission


class TokenPurpose(StrEnum):
    VERIFY_EMAIL = "verify_email"
    RESET_PASSWORD = "reset_password"


def _in(col: str, enum: type[StrEnum]) -> CheckConstraint:
    values = ", ".join(f"'{v.value}'" for v in enum)
    return CheckConstraint(f"{col} IN ({values})", name=f"{col}_valid")


class User(UUIDPk, Timestamps, Base):
    __tablename__ = "users"
    __table_args__ = (
        _in("role", Role), _in("status", UserStatus), _in("mailbox_status", MailboxStatus),
        Index("ix_users_recovery_email", "recovery_email"),
    )

    username: Mapped[str] = mapped_column(String(64), unique=True)  # local part, lowercase
    email: Mapped[str] = mapped_column(String(255), unique=True)  # username@MAIL_DOMAIN
    password_hash: Mapped[str] = mapped_column(Text)
    full_name: Mapped[str] = mapped_column(String(120))
    recovery_email: Mapped[str] = mapped_column(String(255))
    recovery_email_verified_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    phone: Mapped[str | None] = mapped_column(String(32))
    role: Mapped[str] = mapped_column(String(20), default=Role.USER, server_default=Role.USER)
    status: Mapped[str] = mapped_column(String(32), default=UserStatus.PENDING_VERIFICATION)
    mailbox_status: Mapped[str] = mapped_column(String(32), default=MailboxStatus.NOT_PROVISIONED)
    # Dovecot-format hash ("{SCHEME}...") of the same password, written to MariaDB virtual_users.password.
    # PostgreSQL is its source of truth; MariaDB is synced from here.
    mailbox_password_hash: Mapped[str | None] = mapped_column(Text)
    # virtual_users.id of the row this app created — the only row it may ever update or delete.
    mailbox_external_id: Mapped[int | None] = mapped_column(Integer)
    # The row existed before Techomato Email (linked at first sign-in): Techomato Email never deletes or disables it.
    mailbox_preexisting: Mapped[bool] = mapped_column(Boolean, default=False, server_default="false")
    mailbox_error: Mapped[str | None] = mapped_column(String(64))
    mailbox_provisioned_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    mailbox_quota_mb: Mapped[int | None] = mapped_column(Integer)
    daily_send_limit: Mapped[int | None] = mapped_column(Integer)  # recipients/day; None = DAILY_SEND_LIMIT
    sending_disabled: Mapped[bool] = mapped_column(Boolean, default=False, server_default="false")
    terms_accepted_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    last_login_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    deleted_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))

    profile: Mapped["UserProfile"] = relationship(back_populates="user", lazy="joined",
                                                  cascade="all, delete-orphan", uselist=False)


class UserProfile(Timestamps, Base):
    __tablename__ = "user_profiles"
    __table_args__ = (
        CheckConstraint("theme IN ('system', 'light', 'dark')", name="theme_valid"),
        CheckConstraint("density IN ('default', 'comfortable', 'compact')", name="density_valid"),
    )

    user_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"), primary_key=True)
    display_name: Mapped[str | None] = mapped_column(String(120))
    timezone: Mapped[str] = mapped_column(String(64), default="UTC")
    language: Mapped[str] = mapped_column(String(16), default="en")
    theme: Mapped[str] = mapped_column(String(16), default="system")
    density: Mapped[str] = mapped_column(String(16), default="default")
    signature_html: Mapped[str | None] = mapped_column(Text)
    page_size: Mapped[int] = mapped_column(Integer, default=50, server_default="50")

    user: Mapped[User] = relationship(back_populates="profile")


class UserSession(UUIDPk, Base):
    """One row per signed-in device. Revoking it kills both access and refresh tokens."""
    __tablename__ = "user_sessions"
    __table_args__ = (Index("ix_user_sessions_user_active", "user_id", "revoked_at"),)

    user_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"))
    ip: Mapped[str | None] = mapped_column(String(64))
    user_agent: Mapped[str | None] = mapped_column(String(512))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    last_seen_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    revoked_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    revoke_reason: Mapped[str | None] = mapped_column(String(64))


class RefreshToken(UUIDPk, Base):
    __tablename__ = "refresh_tokens"

    session_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("user_sessions.id", ondelete="CASCADE"), index=True)
    token_hash: Mapped[str] = mapped_column(String(64), unique=True)
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    used_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())


class ActionToken(UUIDPk, Base):
    """Single-use email verification and password reset tokens (stored hashed)."""
    __tablename__ = "action_tokens"
    __table_args__ = (_in("purpose", TokenPurpose), Index("ix_action_tokens_user_purpose", "user_id", "purpose"))

    user_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"))
    purpose: Mapped[str] = mapped_column(String(32))
    token_hash: Mapped[str] = mapped_column(String(64), unique=True)
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    used_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())


class AuditLog(Base):
    """Append-only security log; also backs the user's login history."""
    __tablename__ = "audit_logs"
    __table_args__ = (Index("ix_audit_logs_actor_created", "actor_user_id", "created_at"),
                      Index("ix_audit_logs_action_created", "action", "created_at"))

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True, autoincrement=True)
    actor_user_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("users.id", ondelete="SET NULL"))
    action: Mapped[str] = mapped_column(String(64))
    target_type: Mapped[str | None] = mapped_column(String(32))
    target_id: Mapped[str | None] = mapped_column(String(64))
    ip: Mapped[str | None] = mapped_column(String(64))
    user_agent: Mapped[str | None] = mapped_column(String(512))
    meta: Mapped[dict[str, Any]] = mapped_column("metadata", JSONB, default=dict, server_default="{}")
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())


class OutgoingMessage(UUIDPk, Base):
    """One send. The raw MIME is kept only until Postfix accepts it (or it finally fails)."""
    __tablename__ = "outgoing_messages"
    __table_args__ = (_in("status", SendStatus), Index("ix_outgoing_messages_user_created", "user_id", "created_at"))

    user_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"))
    status: Mapped[str] = mapped_column(String(16), default=SendStatus.QUEUED)
    raw: Mapped[bytes | None] = mapped_column(LargeBinary)
    sender: Mapped[str] = mapped_column(String(255))
    recipients: Mapped[list[str]] = mapped_column(JSONB)
    subject: Mapped[str] = mapped_column(String(255), default="")
    message_id: Mapped[str] = mapped_column(String(255))
    meta: Mapped[dict[str, Any]] = mapped_column(JSONB, default=dict, server_default="{}")  # reply/draft refs
    error: Mapped[str | None] = mapped_column(String(255))
    send_after: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    sent_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())


class Upload(UUIDPk, Base):
    """A composer attachment between upload and send; purged after a day."""
    __tablename__ = "uploads"

    user_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"), index=True)
    filename: Mapped[str] = mapped_column(String(255))
    content_type: Mapped[str] = mapped_column(String(127))
    size: Mapped[int] = mapped_column(Integer)
    data: Mapped[bytes] = mapped_column(LargeBinary)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())


class Contact(UUIDPk, Base):
    """Address book; filled automatically from sent mail, used for recipient autocomplete."""
    __tablename__ = "contacts"
    __table_args__ = (UniqueConstraint("user_id", "email"),)

    user_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"), index=True)
    email: Mapped[str] = mapped_column(String(255))
    name: Mapped[str] = mapped_column(String(255), default="")
    times_used: Mapped[int] = mapped_column(Integer, default=0, server_default="0")
    last_used_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())


class MailRule(UUIDPk, Base):
    """An inbox rule (Outlook-style): when a new message matches the conditions, do the actions. Applied by the
    worker (app.services.rules); nothing about the mail server changes."""
    __tablename__ = "mail_rules"
    __table_args__ = (Index("ix_mail_rules_user_position", "user_id", "position"),)

    user_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"))
    name: Mapped[str] = mapped_column(String(100))
    enabled: Mapped[bool] = mapped_column(Boolean, default=True, server_default="true")
    position: Mapped[int] = mapped_column(Integer, default=0, server_default="0")
    match_any: Mapped[bool] = mapped_column(Boolean, default=False, server_default="false")  # any / all conditions
    stop: Mapped[bool] = mapped_column(Boolean, default=False, server_default="false")  # no later rule runs
    conditions: Mapped[list[dict[str, Any]]] = mapped_column(JSONB)
    actions: Mapped[list[dict[str, Any]]] = mapped_column(JSONB)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())


class RuleCursor(Base):
    """How far into the Inbox the rules have run, so each message is handled once."""
    __tablename__ = "rule_cursors"

    user_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"), primary_key=True)
    uidvalidity: Mapped[int] = mapped_column(BigInteger)
    last_uid: Mapped[int] = mapped_column(BigInteger)


class Invite(UUIDPk, Base):
    """Retired: invite-based sign-up was removed (admins create accounts). The table is kept until a migration
    drops it, so existing rows are not lost by accident."""
    __tablename__ = "invites"

    token_hash: Mapped[str] = mapped_column(String(64), unique=True)
    note: Mapped[str] = mapped_column(String(120), default="", server_default="")
    created_by: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("users.id", ondelete="SET NULL"))
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    used_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    used_by: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("users.id", ondelete="SET NULL"))
    revoked_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())


class SiteSetting(Base):
    """Retired with self sign-up (its only key was registration_mode). Kept until a migration drops it."""
    __tablename__ = "site_settings"

    key: Mapped[str] = mapped_column(String(64), primary_key=True)
    value: Mapped[str] = mapped_column(String(255))
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now(),
                                                 onupdate=func.now())
