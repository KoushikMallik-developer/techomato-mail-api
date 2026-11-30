import uuid
from collections.abc import Sequence

from sqlalchemy import func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models import User, UserStatus


class UserRepository:
    def __init__(self, db: AsyncSession) -> None:
        self.db = db

    async def get(self, user_id: uuid.UUID) -> User | None:
        return await self.db.get(User, user_id)

    async def get_by_login(self, identifier: str) -> User | None:
        """`identifier` is a username or a full address (already lowercased)."""
        stmt = select(User).where(or_(User.username == identifier, User.email == identifier))
        return (await self.db.execute(stmt)).unique().scalar_one_or_none()

    async def username_taken(self, username: str) -> bool:
        stmt = select(func.count()).select_from(User).where(User.username == username)
        return (await self.db.scalar(stmt) or 0) > 0

    async def count_by_recovery_email(self, email: str) -> int:
        stmt = select(func.count()).select_from(User).where(
            User.recovery_email == email, User.status != UserStatus.DELETED)
        return await self.db.scalar(stmt) or 0

    async def search(self, query: str | None, limit: int, offset: int) -> tuple[Sequence[User], int]:
        stmt = select(User)
        if query:
            like = f"%{query.lower()}%"
            stmt = stmt.where(or_(User.email.ilike(like), User.full_name.ilike(like)))
        total = await self.db.scalar(select(func.count()).select_from(stmt.subquery())) or 0
        rows = (await self.db.execute(stmt.order_by(User.created_at.desc()).limit(limit).offset(offset))).unique()
        return rows.scalars().all(), total

    def add(self, user: User) -> None:
        self.db.add(user)
