"""IMAP IDLE on INBOX while a user has the app open, so new mail appears without polling.

One thread per (user, API process), reference-counted by that user's open WebSockets. Each holds one Dovecot
connection (master-user login, read-only SELECT), so a user with the app open costs pool + 1 connections.
Events go out through the Redis bus (app.realtime), so every tab in every process hears them."""

import logging
import socket
import threading
import time
import uuid

from app.core.config import get_settings
from app.provisioning.imap import master_login
from app.realtime import publish

log = logging.getLogger(__name__)

IDLE_RENEW_SECONDS = 25 * 60  # RFC 2177: servers may drop IDLE after 30 min
_CHANGES = (b" EXISTS", b" EXPUNGE", b" FETCH ")


class _Watcher(threading.Thread):
    def __init__(self, user_id: uuid.UUID, email: str) -> None:
        super().__init__(daemon=True, name=f"imap-idle:{email}")
        self.user_id, self.email, self.refs = user_id, email, 1
        self._stop = threading.Event()
        self._sock: socket.socket | None = None
        self._last_publish = 0.0

    def stop(self) -> None:
        self._stop.set()
        sock = self._sock
        if sock is not None:
            try:
                sock.shutdown(socket.SHUT_RDWR)  # unblocks readline() in run()
            except OSError:
                pass

    def run(self) -> None:
        backoff = 5
        while not self._stop.is_set():
            try:
                self._session()
                backoff = 5
            except Exception as exc:  # noqa: BLE001 - reconnect on anything; the app still works without IDLE
                if self._stop.is_set():
                    break
                log.info("IDLE connection lost; reconnecting", extra={"error": type(exc).__name__})
                self._stop.wait(backoff)
                backoff = min(backoff * 2, 300)

    def _changed(self, new_mail: bool) -> None:
        # shortcut: at most one event per second; the browser refetches anyway. Upgrade to a trailing-edge
        # debounce if bursts ever leave the list stale.
        now = time.monotonic()
        if now - self._last_publish >= 1:
            self._last_publish = now
            publish(self.user_id, {"type": "mailbox_changed", "folder": "INBOX"})
        if new_mail:  # reading, starring or deleting is not new mail: only an arrival can need sorting
            from app.worker.tasks import apply_rules  # noqa: PLC0415 - the worker imports this module's package

            try:
                apply_rules.delay(str(self.user_id))  # a no-op for users without rules; the lock stops pile-ups
            except Exception:  # noqa: BLE001 - the once-a-minute run catches up
                log.info("could not queue the rules run")

    def _session(self) -> None:
        conn = master_login(get_settings(), self.email)
        self._sock = conn.socket()
        try:
            typ, data = conn.select("INBOX", readonly=True)
            if typ != "OK":
                raise RuntimeError("SELECT INBOX failed")
            while not self._stop.is_set():
                tag = conn._new_tag()
                conn.send(tag + b" IDLE\r\n")
                if not conn.readline().startswith(b"+"):
                    raise RuntimeError("server refused IDLE")
                renew = threading.Timer(IDLE_RENEW_SECONDS, lambda: _send_quietly(conn, b"DONE\r\n"))
                renew.daemon = True
                renew.start()
                try:
                    while True:
                        line = conn.readline()
                        if not line:
                            raise ConnectionError("connection closed")
                        if line.startswith(tag):
                            break  # IDLE ended by our DONE: issue a fresh one
                        if line.startswith(b"* ") and any(c in line.upper() for c in _CHANGES):
                            self._changed(b" EXISTS" in line.upper())
                finally:
                    renew.cancel()
        finally:
            self._sock = None
            try:
                conn.shutdown()
            except OSError:
                pass


def _send_quietly(conn, data: bytes) -> None:  # noqa: ANN001
    try:
        conn.send(data)
    except OSError:
        pass


_lock = threading.Lock()
_watchers: dict[uuid.UUID, _Watcher] = {}


def watch(user_id: uuid.UUID, email: str) -> None:
    if not get_settings().imap_idle_enabled:
        return
    with _lock:
        w = _watchers.get(user_id)
        if w is not None and w.is_alive():
            w.refs += 1
            return
        w = _watchers[user_id] = _Watcher(user_id, email)
        w.start()


def unwatch(user_id: uuid.UUID) -> None:
    with _lock:
        w = _watchers.get(user_id)
        if w is None:
            return
        w.refs -= 1
        if w.refs <= 0:
            del _watchers[user_id]
            w.stop()


def stop_all() -> None:
    with _lock:
        for w in _watchers.values():
            w.stop()
        _watchers.clear()
