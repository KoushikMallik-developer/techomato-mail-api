import uuid
from datetime import timedelta

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.security import hash_token, new_opaque_token
from app.db.base import utcnow
from app.models import Invite


def invite_state(invite: Invite) -> str:
    if invite.used_at:
        return "used"
    if invite.revoked_at:
        return "revoked"
    return "expired" if invite.expires_at <= utcnow() else "active"


class InviteRepository:
    def __init__(self, db: AsyncSession) -> None:
        self.db = db

    def create(self, created_by: uuid.UUID | None, note: str, ttl: timedelta) -> tuple[Invite, str]:
        raw = new_opaque_token()
        invite = Invite(token_hash=hash_token(raw), note=note, created_by=created_by, expires_at=utcnow() + ttl)
        self.db.add(invite)
        return invite, raw

    async def usable(self, raw: str | None, *, lock: bool = False) -> Invite | None:
        """The active invite for this raw token, or None. lock=True holds it until the transaction ends."""
        if not raw:
            return None
        stmt = select(Invite).where(Invite.token_hash == hash_token(raw))
        if lock:
            stmt = stmt.with_for_update()
        invite = (await self.db.execute(stmt)).scalar_one_or_none()
        return invite if invite and invite_state(invite) == "active" else None
