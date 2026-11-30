"""Per-user pool of IMAP connections, logged in as the Dovecot master user.

imaplib is blocking, so each operation runs in a worker thread while holding one connection
exclusively. Idle connections are reused for IMAP_POOL_IDLE_SECONDS, then logged out.
"""

import asyncio
import imaplib
import time
from collections.abc import Callable
from functools import lru_cache
from typing import TypeVar

from app.core.config import Settings, get_settings
from app.provisioning.imap import master_login

T = TypeVar("T")


def _close(conn: imaplib.IMAP4) -> None:
    try:
        conn.logout()
    except Exception:  # noqa: BLE001, S110 - already broken; nothing else to do
        pass


class ImapPool:
    def __init__(self, settings: Settings) -> None:
        self.settings = settings
        self._idle: dict[str, list[tuple[float, imaplib.IMAP4]]] = {}
        self._slots: dict[str, asyncio.Semaphore] = {}
        self._busy: dict[str, int] = {}

    async def run(self, email: str, op: Callable[[imaplib.IMAP4], T]) -> T:
        """Runs `op(conn)` in a thread. A reused connection that turns out dead is replaced once."""
        slot = self._slots.setdefault(email, asyncio.Semaphore(self.settings.imap_pool_per_user))
        self._busy[email] = self._busy.get(email, 0) + 1
        try:
            async with slot:
                for attempt in range(2):
                    conn = self._take(email)
                    reused = conn is not None
                    if conn is None:
                        conn = await asyncio.to_thread(master_login, self.settings, email)
                    try:
                        result = await asyncio.to_thread(op, conn)
                    except (imaplib.IMAP4.abort, OSError):
                        await asyncio.to_thread(_close, conn)
                        if reused and attempt == 0:
                            continue
                        raise
                    except Exception:  # NO/BAD or our own errors after a complete exchange: connection is fine
                        self._give_back(email, conn)
                        raise
                    except BaseException:  # incl. cancellation: the thread may still be using it
                        await asyncio.to_thread(_close, conn)
                        raise
                    self._give_back(email, conn)
                    return result
                raise AssertionError("unreachable")
        finally:
            self._busy[email] -= 1
            await self._sweep()

    def _take(self, email: str) -> imaplib.IMAP4 | None:
        idle = self._idle.get(email)
        return idle.pop()[1] if idle else None

    def _give_back(self, email: str, conn: imaplib.IMAP4) -> None:
        self._idle.setdefault(email, []).append((time.monotonic(), conn))

    async def _sweep(self) -> None:
        cutoff = time.monotonic() - self.settings.imap_pool_idle_seconds
        stale = []
        for email in list(self._idle):
            keep = [(t, c) for t, c in self._idle[email] if t >= cutoff]
            stale += [c for t, c in self._idle[email] if t < cutoff]
            if keep:
                self._idle[email] = keep
            else:
                del self._idle[email]
        for email in [e for e, n in self._busy.items() if n == 0 and e not in self._idle]:
            del self._busy[email]
            self._slots.pop(email, None)
        for conn in stale:
            await asyncio.to_thread(_close, conn)

    def close_all(self) -> None:
        """On shutdown: log out idle connections so Dovecot doesn't hold them until its autologout."""
        for conns in self._idle.values():
            for _, conn in conns:
                _close(conn)
        self._idle.clear()


@lru_cache
def get_imap_pool() -> ImapPool:
    return ImapPool(get_settings())
