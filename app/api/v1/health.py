import asyncio
from typing import Annotated

from fastapi import APIRouter, Depends
from fastapi.responses import JSONResponse
from sqlalchemy import text

from app.api.deps import DB, RedisDep, SettingsDep
from app.provisioning.directory import MailboxDirectory, get_mailbox_directory

router = APIRouter(tags=["health"])


@router.get("/health/live")
async def live() -> dict[str, str]:
    return {"status": "ok"}


async def _check(name: str, checks: dict[str, str], probe) -> None:  # noqa: ANN001
    try:
        await asyncio.wait_for(probe(), timeout=3)
        checks[name] = "ok"
    except Exception:  # noqa: BLE001 - report, don't raise; details stay in the server logs
        checks[name] = "down"


@router.get("/health/ready")
async def ready(db: DB, redis: RedisDep, settings: SettingsDep,
                directory: Annotated[MailboxDirectory | None, Depends(get_mailbox_directory)]) -> JSONResponse:
    """Every dependency the app needs. IMAP is a TCP connect only: no login, so probes never touch a mailbox."""
    checks: dict[str, str] = {}

    async def imap() -> None:
        _, writer = await asyncio.open_connection(settings.imap_host, settings.imap_port)
        writer.close()
        await writer.wait_closed()

    async def mariadb() -> None:
        async with directory.engine.connect() as conn:  # type: ignore[union-attr]
            await conn.execute(text("SELECT 1"))

    await _check("postgres", checks, lambda: db.execute(text("SELECT 1")))
    await _check("redis", checks, redis.ping)
    await _check("imap", checks, imap)
    if directory is not None:
        await _check("mariadb", checks, mariadb)
    healthy = all(v == "ok" for v in checks.values())
    return JSONResponse({"status": "ok" if healthy else "degraded", "checks": checks}, 200 if healthy else 503)
