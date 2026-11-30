"""Runtime settings changed from the Admin console. A missing row means the .env value applies."""

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models import SiteSetting

REGISTRATION_MODE = "registration_mode"


async def get(db: AsyncSession, key: str, default: str) -> str:
    return await db.scalar(select(SiteSetting.value).where(SiteSetting.key == key)) or default


async def put(db: AsyncSession, key: str, value: str) -> None:
    await db.merge(SiteSetting(key=key, value=value))
