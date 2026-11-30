import uuid
from collections.abc import Sequence
from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models import AuditLog


class AuditRepository:
    def __init__(self, db: AsyncSession) -> None:
        self.db = db

    def record(self, action: str, *, actor: uuid.UUID | None = None, ip: str | None = None,
               user_agent: str | None = None, target_type: str | None = None, target_id: str | None = None,
               **meta: Any) -> None:
        self.db.add(AuditLog(action=action, actor_user_id=actor, ip=ip, user_agent=(user_agent or "")[:512] or None,
                             target_type=target_type, target_id=target_id, meta=meta))

    async def for_user(self, user_id: uuid.UUID, action_prefix: str, limit: int = 50) -> Sequence[AuditLog]:
        stmt = (select(AuditLog)
                .where(AuditLog.actor_user_id == user_id, AuditLog.action.startswith(action_prefix))
                .order_by(AuditLog.created_at.desc(), AuditLog.id.desc()).limit(limit))
        return (await self.db.execute(stmt)).scalars().all()
