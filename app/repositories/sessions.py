import uuid
from collections.abc import Sequence
from datetime import datetime

from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.db.base import utcnow
from app.models import RefreshToken, UserSession


class SessionRepository:
    def __init__(self, db: AsyncSession) -> None:
        self.db = db

    async def get(self, session_id: uuid.UUID) -> UserSession | None:
        return await self.db.get(UserSession, session_id)

    async def list_active(self, user_id: uuid.UUID) -> Sequence[UserSession]:
        stmt = (select(UserSession)
                .where(UserSession.user_id == user_id, UserSession.revoked_at.is_(None),
                       UserSession.expires_at > utcnow())
                .order_by(UserSession.last_seen_at.desc()))
        return (await self.db.execute(stmt)).scalars().all()

    async def refresh_token_for_update(self, token_hash: str) -> RefreshToken | None:
        stmt = select(RefreshToken).where(RefreshToken.token_hash == token_hash).with_for_update()
        return (await self.db.execute(stmt)).scalar_one_or_none()

    async def revoke(self, session_id: uuid.UUID, reason: str) -> None:
        await self.db.execute(update(UserSession)
                              .where(UserSession.id == session_id, UserSession.revoked_at.is_(None))
                              .values(revoked_at=utcnow(), revoke_reason=reason))

    async def revoke_all(self, user_id: uuid.UUID, reason: str, except_id: uuid.UUID | None = None) -> None:
        stmt = update(UserSession).where(UserSession.user_id == user_id, UserSession.revoked_at.is_(None))
        if except_id:
            stmt = stmt.where(UserSession.id != except_id)
        await self.db.execute(stmt.values(revoked_at=utcnow(), revoke_reason=reason))

    def add_refresh(self, session_id: uuid.UUID, token_hash: str, expires_at: datetime) -> None:
        self.db.add(RefreshToken(session_id=session_id, token_hash=token_hash, expires_at=expires_at))
