"""Registration, verification, login, refresh-token rotation and password flows."""

import logging
import uuid
from dataclasses import dataclass
from datetime import timedelta

from redis.asyncio import Redis
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.core import rate_limit
from app.core.config import Settings
from app.core.errors import AppError, Conflict, Forbidden, Unauthorized
from app.core.security import (
    create_access_token,
    hash_password,
    hash_token,
    needs_rehash,
    new_opaque_token,
    verify_password,
)
from app.db.base import utcnow
from app.models import MailboxStatus, Role, TokenPurpose, User, UserProfile, UserSession, UserStatus
from app.provisioning.directory import MailboxDirectory
from app.provisioning.hashing import mailbox_password_hash, verify_mailbox_hash
from app.repositories import site_settings
from app.repositories.audit import AuditRepository
from app.repositories.invites import InviteRepository
from app.repositories.sessions import SessionRepository
from app.repositories.tokens import ActionTokenRepository
from app.repositories.users import UserRepository
from app.schemas.auth import BUILTIN_RESERVED, USERNAME_RE, RegisterIn, normalize_username, password_problems
from app.services.jobs import JobQueue
from app.services.notifications import EmailOutbox

log = logging.getLogger(__name__)
LOGIN_WINDOW = 900  # seconds
OPEN_SIGNUPS_PER_HOUR = 20  # site-wide while sign-up is open: there is no CAPTCHA


@dataclass(frozen=True)
class Client:
    ip: str | None
    user_agent: str | None


@dataclass(frozen=True)
class IssuedSession:
    user: User
    session: UserSession
    access_token: str
    refresh_token: str


class AuthService:
    def __init__(self, db: AsyncSession, redis: Redis, settings: Settings, outbox: EmailOutbox,
                 jobs: JobQueue, directory: MailboxDirectory | None) -> None:
        self.db, self.redis, self.settings, self.outbox = db, redis, settings, outbox
        self.jobs, self.directory = jobs, directory
        self.users = UserRepository(db)
        self.sessions = SessionRepository(db)
        self.tokens = ActionTokenRepository(db)
        self.audit = AuditRepository(db)
        self.invites = InviteRepository(db)

    # ---------- registration ----------

    def address_for(self, username: str) -> str:
        return f"{username}@{self.settings.mail_domain}"

    async def username_unavailable_reason(self, username: str) -> str | None:
        if not USERNAME_RE.fullmatch(username):
            return "invalid"
        reserved = BUILTIN_RESERVED | {r.lower() for r in self.settings.reserved_usernames}
        if username in reserved or username.replace(".", "") in reserved:
            return "reserved"
        if await self.users.username_taken(username):
            return "taken"
        # Mailboxes and aliases that already exist on the mail server (e.g. created outside TMail).
        if self.directory and await self.directory.address_in_use(self.address_for(username)):
            return "taken"
        return None

    async def check_availability(self, raw_username: str, client: Client) -> tuple[str, str | None]:
        await rate_limit.hit(self.redis, f"avail:{client.ip}", 60, 60)
        username = normalize_username(raw_username)
        return username, await self.username_unavailable_reason(username)

    async def registration_mode(self) -> str:
        """The Admin console's choice, else REGISTRATION_MODE from .env. closed in .env always wins: it is the
        emergency stop during an abuse incident."""
        if self.settings.registration_mode == "closed":
            return "closed"
        return await site_settings.get(self.db, site_settings.REGISTRATION_MODE, self.settings.registration_mode)

    async def registration_status(self, invite_token: str | None, client: Client) -> tuple[str, bool | None]:
        mode = await self.registration_mode()
        if mode != "invite" or invite_token is None:
            return mode, None
        await rate_limit.hit(self.redis, f"avail:{client.ip}", 60, 60)  # same budget as the availability check
        return mode, await self.invites.usable(invite_token) is not None

    async def register(self, data: RegisterIn, client: Client) -> User:
        await rate_limit.hit(self.redis, f"register:{client.ip}", self.settings.register_rate_limit, 3600)
        mode = await self.registration_mode()
        if mode == "closed":
            raise Forbidden("Sign-up is closed.", code="registration_closed")
        if mode == "open":  # no CAPTCHA, so the per-IP limit becomes per day instead of per hour
            await rate_limit.hit(self.redis, f"register:open:{client.ip}", self.settings.register_rate_limit, 86400)
        invite = None
        if mode == "invite":
            # Locked until commit, so two sign-ups can't share one invite.
            invite = await self.invites.usable(data.invite_token, lock=True)
            if invite is None:
                raise Forbidden("This invite link is invalid, used or expired.", code="invite_invalid")

        reason = await self.username_unavailable_reason(data.username)
        if reason:
            raise Conflict("That username is not available.", code=f"username_{reason}")
        in_use = await self.users.count_by_recovery_email(data.recovery_email)
        if in_use >= self.settings.max_accounts_per_recovery_email:
            raise Conflict("This recovery email is already used by another account.", code="recovery_email_limit")
        if mode == "open":  # counted only for sign-ups that would succeed, so typos don't use it up
            await rate_limit.hit(self.redis, "register:open:all", OPEN_SIGNUPS_PER_HOUR, 3600)

        user = User(username=data.username, email=self.address_for(data.username),
                    password_hash="", full_name=data.full_name,
                    recovery_email=data.recovery_email, phone=data.phone, role=Role.USER,
                    status=UserStatus.PENDING_VERIFICATION, mailbox_status=MailboxStatus.NOT_PROVISIONED,
                    terms_accepted_at=utcnow(), profile=UserProfile(display_name=data.full_name))
        self._set_password(user, data.password)
        self.users.add(user)
        try:
            await self.db.flush()
        except IntegrityError:  # lost a race with a concurrent registration
            await self.db.rollback()
            raise Conflict("That username is not available.", code="username_taken") from None
        if invite is not None:
            invite.used_at, invite.used_by = utcnow(), user.id
        raw = await self.tokens.issue(user.id, TokenPurpose.VERIFY_EMAIL,
                                      timedelta(hours=self.settings.email_verification_ttl_hours))
        self.audit.record("account.registered", actor=user.id, ip=client.ip, user_agent=client.user_agent)
        await self.db.commit()
        self._send_verification(user, raw)
        return user

    def _set_password(self, user: User, plain: str) -> None:
        """Sets the app hash and the Dovecot mailbox hash together; plaintext is never stored."""
        user.password_hash = hash_password(plain)
        user.mailbox_password_hash = mailbox_password_hash(plain, self.settings.mailbox_password_scheme,
                                                           user.password_hash)

    def _after_password_change(self, user: User) -> None:
        """Propagate a new password to the mailbox server (after the PostgreSQL commit)."""
        if user.mailbox_external_id is not None or user.mailbox_status == MailboxStatus.PENDING:
            self.jobs.sync_mailbox_password(user.id)
        elif user.mailbox_status in (MailboxStatus.NOT_PROVISIONED, MailboxStatus.FAILED):
            self.jobs.provision_mailbox(user.id)  # e.g. pre-Phase-2 accounts that had no mailbox hash

    def _send_verification(self, user: User, raw_token: str) -> None:
        self.outbox.send("verify_email", user.recovery_email, {
            "name": user.full_name, "address": user.email,
            "link": f"{self.settings.frontend_url}/verify-email?token={raw_token}",
            "hours": self.settings.email_verification_ttl_hours})

    async def verify_email(self, raw_token: str, client: Client) -> None:
        user_id = await self.tokens.consume(raw_token, TokenPurpose.VERIFY_EMAIL)
        user = await self.users.get(user_id) if user_id else None
        if not user:
            raise AppError("This verification link is invalid or has expired.", code="invalid_token")
        if user.status == UserStatus.PENDING_VERIFICATION:
            user.status = UserStatus.ACTIVE
        user.recovery_email_verified_at = utcnow()
        self.audit.record("account.email_verified", actor=user.id, ip=client.ip, user_agent=client.user_agent)
        await self.db.commit()
        if user.mailbox_status in (MailboxStatus.NOT_PROVISIONED, MailboxStatus.FAILED):
            self.jobs.provision_mailbox(user.id)
        self.outbox.send("welcome", user.recovery_email, {
            "name": user.full_name, "address": user.email, "link": f"{self.settings.frontend_url}/login"})

    async def resend_verification(self, identifier: str, client: Client) -> None:
        await rate_limit.hit(self.redis, f"resend:{client.ip}", 5, 3600)
        user = await self.users.get_by_login(identifier)
        # Same response whether or not the account exists.
        if not user or user.status != UserStatus.PENDING_VERIFICATION:
            return
        await rate_limit.hit(self.redis, f"resend:user:{user.id}", 3, 3600)
        raw = await self.tokens.issue(user.id, TokenPurpose.VERIFY_EMAIL,
                                      timedelta(hours=self.settings.email_verification_ttl_hours))
        await self.db.commit()
        self._send_verification(user, raw)

    # ---------- login / sessions ----------

    async def login(self, identifier: str, password: str, client: Client) -> IssuedSession:
        await rate_limit.hit(self.redis, f"login:ip:{client.ip}", self.settings.login_rate_limit_ip, LOGIN_WINDOW)
        user = await self.users.get_by_login(identifier)
        # Keyed by account, so "john" and "john@domain" share one failure counter.
        fail_key = f"login:fail:{user.id if user else identifier}"
        if await rate_limit.count(self.redis, fail_key) >= self.settings.login_max_failures_account:
            raise AppError("Too many failed attempts. Try again in 15 minutes or reset your password.",
                           code="account_locked", status_code=429)
        claimed = user is None and (user := await self._claim_mailbox(identifier, password)) is not None

        ok = verify_password(password, user.password_hash if user else None)
        if not ok or not user or user.status == UserStatus.DELETED:
            await rate_limit.hit(self.redis, fail_key, 10**6, LOGIN_WINDOW)
            self.audit.record("login.failed", actor=user.id if user else None, ip=client.ip,
                              user_agent=client.user_agent, identifier=identifier[:255])
            await self.db.commit()
            raise Unauthorized("Wrong username or password.", code="invalid_credentials")

        if user.status == UserStatus.PENDING_VERIFICATION:
            raise Forbidden("Verify your recovery email before signing in.", code="email_not_verified")
        if user.status == UserStatus.SUSPENDED:
            raise Forbidden("This account has been suspended.", code="account_suspended")

        await rate_limit.reset(self.redis, fail_key)
        if needs_rehash(user.password_hash):
            user.password_hash = hash_password(password)
        user.last_login_at = utcnow()
        session = UserSession(user_id=user.id, ip=client.ip, user_agent=(client.user_agent or "")[:512] or None,
                              expires_at=utcnow() + timedelta(days=self.settings.refresh_token_ttl_days))
        self.db.add(session)
        await self.db.flush()
        self.audit.record("login.succeeded", actor=user.id, ip=client.ip, user_agent=client.user_agent,
                          target_type="session", target_id=str(session.id))
        issued = await self._issue(user, session)
        if claimed:
            self.jobs.provision_mailbox(user.id)  # row is ours by id: only adds missing default folders
        return issued

    async def _claim_mailbox(self, identifier: str, password: str) -> User | None:
        """First TMail sign-in of a mailbox made on the mail server: the password is checked against its
        stored Dovecot hash (read-only) and a TMail account is linked to that virtual_users row."""
        local, _, domain = identifier.partition("@")
        if not self.directory or not local or domain not in ("", self.settings.mail_domain):
            return None
        row = await self.directory.find(f"{local}@{self.settings.mail_domain}")
        if row is None or not verify_mailbox_hash(password, row.password):
            return None
        user = User(username=local, email=row.email, password_hash=hash_password(password), full_name=local,
                    recovery_email="", role=Role.USER, status=UserStatus.ACTIVE,
                    mailbox_status=MailboxStatus.PENDING, mailbox_password_hash=row.password,
                    mailbox_external_id=row.id, mailbox_preexisting=True, terms_accepted_at=utcnow(),
                    profile=UserProfile(display_name=local))
        self.users.add(user)
        try:
            await self.db.flush()
        except IntegrityError:  # the same mailbox signed in twice at once
            await self.db.rollback()
            return await self.users.get_by_login(row.email)
        self.audit.record("account.mailbox_claimed", actor=user.id, target_type="mailbox", target_id=row.email,
                          virtual_user_id=row.id)
        return user

    async def _issue(self, user: User, session: UserSession) -> IssuedSession:
        refresh = new_opaque_token()
        self.sessions.add_refresh(session.id, hash_token(refresh), session.expires_at)
        await self.db.commit()
        return IssuedSession(user, session, create_access_token(user.id, session.id, user.role), refresh)

    async def refresh(self, raw_refresh: str | None, client: Client) -> IssuedSession:
        if not raw_refresh:
            raise Unauthorized("Session expired. Please sign in again.", code="session_expired")
        token = await self.sessions.refresh_token_for_update(hash_token(raw_refresh))
        session = await self.sessions.get(token.session_id) if token else None
        now = utcnow()
        if not token or not session or session.revoked_at or session.expires_at <= now or token.expires_at <= now:
            raise Unauthorized("Session expired. Please sign in again.", code="session_expired")

        if token.used_at:
            if (now - token.used_at).total_seconds() <= self.settings.refresh_reuse_grace_seconds:
                # Another tab refreshed a moment ago; the browser already holds the new cookie.
                raise Unauthorized("Session refreshed elsewhere; retry.", code="refresh_raced")
            await self.sessions.revoke(session.id, "refresh_token_reuse")
            self.audit.record("session.refresh_reuse_detected", actor=session.user_id, ip=client.ip,
                              user_agent=client.user_agent, target_type="session", target_id=str(session.id))
            await self.db.commit()
            log.warning("refresh token reuse; session revoked", extra={"session_id": str(session.id)})
            raise Unauthorized("Session expired. Please sign in again.", code="session_expired")

        user = await self.users.get(session.user_id)
        if not user or user.status != UserStatus.ACTIVE:
            await self.sessions.revoke(session.id, "user_inactive")
            await self.db.commit()
            raise Unauthorized("Session expired. Please sign in again.", code="session_expired")

        token.used_at = now
        session.last_seen_at = now
        session.ip = client.ip
        session.expires_at = now + timedelta(days=self.settings.refresh_token_ttl_days)
        return await self._issue(user, session)

    async def logout(self, session_id: uuid.UUID, user_id: uuid.UUID, client: Client) -> None:
        await self.sessions.revoke(session_id, "logout")
        self.audit.record("logout", actor=user_id, ip=client.ip, user_agent=client.user_agent,
                          target_type="session", target_id=str(session_id))
        await self.db.commit()

    # ---------- passwords ----------

    async def forgot_password(self, identifier: str, client: Client) -> None:
        await rate_limit.hit(self.redis, f"forgot:{client.ip}", 5, 3600)
        user = await self.users.get_by_login(identifier)
        if not user or user.status != UserStatus.ACTIVE or not user.recovery_email_verified_at:
            return  # same response either way: no account enumeration
        await rate_limit.hit(self.redis, f"forgot:user:{user.id}", 3, 3600)
        raw = await self.tokens.issue(user.id, TokenPurpose.RESET_PASSWORD,
                                      timedelta(minutes=self.settings.password_reset_ttl_minutes))
        self.audit.record("password.reset_requested", actor=user.id, ip=client.ip, user_agent=client.user_agent)
        await self.db.commit()
        self.outbox.send("password_reset", user.recovery_email, {
            "name": user.full_name, "address": user.email,
            "link": f"{self.settings.frontend_url}/reset-password?token={raw}",
            "minutes": self.settings.password_reset_ttl_minutes})

    async def reset_password(self, raw_token: str, new_password: str, client: Client) -> None:
        user_id = await self.tokens.consume(raw_token, TokenPurpose.RESET_PASSWORD)
        user = await self.users.get(user_id) if user_id else None
        if not user or user.status != UserStatus.ACTIVE:
            raise AppError("This reset link is invalid or has expired.", code="invalid_token")
        if problems := password_problems(new_password, user.username):
            raise AppError(" ".join(problems), code="weak_password", status_code=422)
        self._set_password(user, new_password)
        await self.sessions.revoke_all(user.id, "password_reset")
        self.audit.record("password.reset", actor=user.id, ip=client.ip, user_agent=client.user_agent)
        await self.db.commit()
        await rate_limit.reset(self.redis, f"login:fail:{user.id}")
        self._after_password_change(user)
        self._send_password_changed(user)

    async def change_password(self, user: User, session_id: uuid.UUID, current: str, new: str,
                              sign_out_others: bool, client: Client) -> None:
        await rate_limit.hit(self.redis, f"chpw:user:{user.id}", 5, LOGIN_WINDOW)
        if not verify_password(current, user.password_hash):
            raise AppError("Your current password is incorrect.", code="invalid_credentials")
        if problems := password_problems(new, user.username):
            raise AppError(" ".join(problems), code="weak_password", status_code=422)
        self._set_password(user, new)
        if sign_out_others:
            await self.sessions.revoke_all(user.id, "password_changed", except_id=session_id)
        self.audit.record("password.changed", actor=user.id, ip=client.ip, user_agent=client.user_agent)
        await self.db.commit()
        self._after_password_change(user)
        self._send_password_changed(user)

    def _send_password_changed(self, user: User) -> None:
        self.outbox.send("password_changed", user.recovery_email, {
            "name": user.full_name, "address": user.email,
            "link": f"{self.settings.frontend_url}/forgot-password"})
