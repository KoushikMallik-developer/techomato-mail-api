import uuid
from collections.abc import Sequence

from redis.asyncio import Redis
from sqlalchemy.ext.asyncio import AsyncSession

from app.core import rate_limit
from app.core.errors import AppError, Conflict, NotFound
from app.core.security import verify_password
from app.db.base import utcnow
from app.imap.message import sanitize_html
from app.models import AuditLog, User, UserSession, UserStatus
from app.repositories.audit import AuditRepository
from app.repositories.sessions import SessionRepository
from app.repositories.users import UserRepository
from app.schemas.user import UserUpdateIn
from app.services.auth import Client
from app.services.jobs import JobQueue

PROFILE_FIELDS = {"display_name", "timezone", "language", "theme", "density", "signature_html", "page_size"}
NULLABLE_PROFILE_FIELDS = {"display_name", "signature_html"}


class UserService:
    def __init__(self, db: AsyncSession, jobs: JobQueue, redis: Redis) -> None:
        self.db, self.jobs, self.redis = db, jobs, redis
        self.users = UserRepository(db)
        self.sessions = SessionRepository(db)
        self.audit = AuditRepository(db)

    async def update_me(self, user: User, data: UserUpdateIn) -> User:
        for field, value in data.model_dump(exclude_unset=True).items():
            if field in PROFILE_FIELDS:
                if value is None and field not in NULLABLE_PROFILE_FIELDS:
                    continue
                if field == "signature_html" and value:
                    value = sanitize_html(value)
                setattr(user.profile, field, value)
            elif value is not None or field == "phone":  # full_name can't be cleared; phone can
                setattr(user, field, value)
        await self.db.commit()
        await self.db.refresh(user)
        return user

    async def delete_me(self, user: User, password: str, client: Client) -> None:
        await rate_limit.hit(self.redis, f"chpw:user:{user.id}", 5, 900)  # the same guesses budget as changing it
        if not verify_password(password, user.password_hash):
            raise AppError("Your password is incorrect.", code="invalid_credentials")
        if user.mailbox_preexisting:  # deleting would lock them out of this app for good while the mailbox lives on
            raise Conflict("This mailbox is managed on the mail server. Ask your administrator.",
                           code="mailbox_managed")
        # Soft delete: the address stays reserved forever so nobody can inherit this person's mail.
        user.status = UserStatus.DELETED
        user.deleted_at = utcnow()
        await self.sessions.revoke_all(user.id, "account_deleted")
        self.audit.record("account.deleted", actor=user.id, ip=client.ip, user_agent=client.user_agent)
        await self.db.commit()
        self.jobs.disable_mailbox(user.id)  # blocks IMAP/SMTP logins; Maildir data is kept

    async def list_sessions(self, user_id: uuid.UUID) -> Sequence[UserSession]:
        return await self.sessions.list_active(user_id)

    async def revoke_session(self, user_id: uuid.UUID, session_id: uuid.UUID, client: Client) -> None:
        session = await self.sessions.get(session_id)
        if not session or session.user_id != user_id:  # never reveal other users' sessions
            raise NotFound("Session not found.")
        await self.sessions.revoke(session_id, "revoked_by_user")
        self.audit.record("session.revoked", actor=user_id, ip=client.ip, user_agent=client.user_agent,
                          target_type="session", target_id=str(session_id))
        await self.db.commit()

    async def revoke_other_sessions(self, user_id: uuid.UUID, current: uuid.UUID) -> None:
        await self.sessions.revoke_all(user_id, "revoked_by_user", except_id=current)
        await self.db.commit()

    async def login_history(self, user_id: uuid.UUID) -> Sequence[AuditLog]:
        return await self.audit.for_user(user_id, "login.")
