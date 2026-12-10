import uuid
from dataclasses import dataclass
from datetime import timedelta
from typing import Annotated

from fastapi import Depends, Request
from redis.asyncio import Redis
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import Settings, get_settings
from app.core.errors import Forbidden, Unauthorized
from app.core.security import csrf_token_valid, decode_access_token
from app.db.base import utcnow
from app.db.session import get_db
from app.models import Role, User, UserSession, UserStatus
from app.provisioning.directory import MailboxDirectory, get_mailbox_directory
from app.services.auth import AuthService, Client
from app.services.jobs import JobQueue, get_jobs
from app.services.notifications import EmailOutbox, get_outbox
from app.services.users import UserService

ACCESS_COOKIE = "techomato_access"
REFRESH_COOKIE = "techomato_refresh"
SAFE_METHODS = {"GET", "HEAD", "OPTIONS"}

_redis: Redis | None = None


def get_redis() -> Redis:
    global _redis
    if _redis is None:
        _redis = Redis.from_url(get_settings().redis_url, decode_responses=True)
    return _redis


DB = Annotated[AsyncSession, Depends(get_db)]
SettingsDep = Annotated[Settings, Depends(get_settings)]
RedisDep = Annotated[Redis, Depends(get_redis)]


def get_client(request: Request) -> Client:
    # request.client is the real peer once uvicorn runs with --proxy-headers behind Nginx
    return Client(ip=request.client.host if request.client else None,
                  user_agent=request.headers.get("user-agent"))


ClientDep = Annotated[Client, Depends(get_client)]


JobsDep = Annotated[JobQueue, Depends(get_jobs)]


def get_auth_service(db: DB, redis: RedisDep, settings: SettingsDep, jobs: JobsDep,
                     outbox: Annotated[EmailOutbox, Depends(get_outbox)],
                     directory: Annotated[MailboxDirectory | None, Depends(get_mailbox_directory)]) -> AuthService:
    return AuthService(db, redis, settings, outbox, jobs, directory)


def get_user_service(db: DB, jobs: JobsDep, redis: RedisDep) -> UserService:
    return UserService(db, jobs, redis)


AuthServiceDep = Annotated[AuthService, Depends(get_auth_service)]
UserServiceDep = Annotated[UserService, Depends(get_user_service)]


@dataclass
class Principal:
    user: User
    session: UserSession

    @property
    def session_id(self) -> uuid.UUID:
        return self.session.id


async def authenticate(access_token: str, db: AsyncSession) -> Principal:
    """Shared by HTTP routes and the WebSocket: a valid access token for a live session of an active user."""
    claims = decode_access_token(access_token)
    if not claims:
        raise Unauthorized("Please sign in.", code="not_authenticated")
    try:
        session = await db.get(UserSession, uuid.UUID(claims["sid"]))
    except ValueError:
        session = None
    if not session or session.revoked_at or session.expires_at <= utcnow() or str(session.user_id) != claims["sub"]:
        raise Unauthorized("Your session has ended. Please sign in again.", code="session_revoked")
    user = await db.get(User, session.user_id)
    if not user or user.status != UserStatus.ACTIVE:
        raise Unauthorized("Your session has ended. Please sign in again.", code="session_revoked")
    return Principal(user, session)


async def get_principal(request: Request, db: DB) -> Principal:
    principal = await authenticate(request.cookies.get(ACCESS_COOKIE, ""), db)
    session, now = principal.session, utcnow()
    if request.method not in SAFE_METHODS and not csrf_token_valid(session.id, request.headers.get("x-csrf-token")):
        raise Forbidden("Missing or invalid CSRF token.", code="csrf_failed")
    if now - session.last_seen_at > timedelta(minutes=5):  # throttled so reads stay cheap
        session.last_seen_at = now
        await db.commit()
    return principal


PrincipalDep = Annotated[Principal, Depends(get_principal)]


def require_role(*roles: Role):  # noqa: ANN201 - returns a FastAPI dependency
    async def _check(principal: PrincipalDep) -> Principal:
        if principal.user.role not in roles:
            raise Forbidden("You don't have permission to do that.")
        return principal
    return _check
