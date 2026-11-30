import uuid
from datetime import timedelta

from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.security import hash_token, new_opaque_token
from app.db.base import utcnow
from app.models import ActionToken, TokenPurpose


class ActionTokenRepository:
    def __init__(self, db: AsyncSession) -> None:
        self.db = db

    async def issue(self, user_id: uuid.UUID, purpose: TokenPurpose, ttl: timedelta) -> str:
        """Invalidate older tokens of the same purpose and return a fresh raw token."""
        await self.db.execute(update(ActionToken)
                              .where(ActionToken.user_id == user_id, ActionToken.purpose == purpose,
                                     ActionToken.used_at.is_(None))
                              .values(used_at=utcnow()))
        raw = new_opaque_token()
        self.db.add(ActionToken(user_id=user_id, purpose=purpose, token_hash=hash_token(raw),
                                expires_at=utcnow() + ttl))
        return raw

    async def consume(self, raw: str, purpose: TokenPurpose) -> uuid.UUID | None:
        """Mark a valid token used and return its user id; None if invalid, used or expired."""
        stmt = (select(ActionToken)
                .where(ActionToken.token_hash == hash_token(raw), ActionToken.purpose == purpose)
                .with_for_update())
        token = (await self.db.execute(stmt)).scalar_one_or_none()
        if not token or token.used_at or token.expires_at <= utcnow():
            return None
        token.used_at = utcnow()
        return token.user_id
