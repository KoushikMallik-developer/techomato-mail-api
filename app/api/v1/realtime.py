"""WebSocket /ws: pushes this user's events (new mail, send status) to the browser.

Auth is the same HttpOnly access cookie as the REST API. The Origin check stands in for CSRF, because browsers
send cookies on cross-site WebSocket handshakes and CORS does not apply. The session is re-checked every
minute, so signing out elsewhere, a password change or a suspension closes the socket."""

import asyncio
import contextlib
import json
import time
import uuid

from fastapi import APIRouter, WebSocket

from app.api.deps import ACCESS_COOKIE, authenticate, get_redis
from app.core.config import get_settings
from app.core.errors import AppError
from app.db.base import utcnow
from app.db.session import SessionLocal
from app.imap import idle
from app.models import MailboxStatus, User, UserSession, UserStatus
from app.realtime import channel

router = APIRouter(tags=["realtime"])

HEARTBEAT_SECONDS = 30
RECHECK_SECONDS = 60
CLOSE_UNAUTHORIZED = 4401
CLOSE_FORBIDDEN = 4403


async def _session_alive(session_id: uuid.UUID, user_id: uuid.UUID) -> bool:
    async with SessionLocal() as db:
        session = await db.get(UserSession, session_id)
        user = await db.get(User, user_id)
        return bool(session and not session.revoked_at and session.expires_at > utcnow()
                    and user and user.status == UserStatus.ACTIVE)


@router.websocket("/ws")
async def events(websocket: WebSocket) -> None:
    if websocket.headers.get("origin") not in get_settings().cors_origins:
        await websocket.close(code=CLOSE_FORBIDDEN)
        return
    try:
        async with SessionLocal() as db:
            p = await authenticate(websocket.cookies.get(ACCESS_COOKIE, ""), db)
    except AppError:
        await websocket.close(code=CLOSE_UNAUTHORIZED)
        return
    user_id, session_id, email = p.user.id, p.session.id, p.user.email
    watching = p.user.mailbox_status == MailboxStatus.READY

    pubsub = get_redis().pubsub()
    await pubsub.subscribe(channel(user_id))  # before accept, so nothing published after the handshake is missed
    await websocket.accept()
    if watching:
        idle.watch(user_id, email)

    async def relay() -> None:
        async for msg in pubsub.listen():
            if msg["type"] == "message":
                await websocket.send_text(msg["data"])

    async def receive() -> None:
        while True:  # the client sends nothing meaningful; this just notices the disconnect
            await websocket.receive_text()

    async def guard() -> None:
        checked = time.monotonic()
        while True:
            await asyncio.sleep(HEARTBEAT_SECONDS)
            if time.monotonic() - checked >= RECHECK_SECONDS:
                checked = time.monotonic()
                if not await _session_alive(session_id, user_id):
                    await websocket.close(code=CLOSE_UNAUTHORIZED)
                    return
            await websocket.send_text(json.dumps({"type": "ping"}))

    tasks = [asyncio.create_task(t()) for t in (relay, receive, guard)]
    try:
        await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
    finally:
        for t in tasks:
            t.cancel()
        for t in tasks:
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await t
        with contextlib.suppress(Exception):
            await pubsub.unsubscribe()
            await pubsub.aclose()
        if watching:
            idle.unwatch(user_id)
