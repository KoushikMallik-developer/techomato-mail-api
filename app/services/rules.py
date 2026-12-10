"""Inbox rules, Outlook-style: conditions on a new message, then actions. The worker runs them on mail that
arrived since the last run (see app.worker.tasks.apply_rules); this module is the matching and the IMAP work.

Matching happens here in Python, not in IMAP SEARCH: it handles every language and "has attachment" exactly
(from BODYSTRUCTURE), and it can be tested without a mail server."""

import imaplib
import logging
from collections.abc import Callable, Iterator
from datetime import UTC, datetime, timedelta
from email import policy
from email.parser import BytesParser
from typing import Any

from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.errors import AppError
from app.imap.protocol import mailbox_arg, parse
from app.models import MailRule
from app.services.compose import html_to_text
from app.services.mail import _fetch_raw, _ok, _select, _summaries, _uid_move, list_folders, role_folder

BODY_LIMIT = 200_000  # characters of a message body that "body contains" looks at
BODY_FETCH = 400_000  # bytes fetched for it: enough for the text, never a 25 MB attachment
MAX_AGE = timedelta(days=1)  # new-mail runs skip older mail: it was moved back into the Inbox by hand
log = logging.getLogger(__name__)
CHUNK = 100


def _people(people: list[dict[str, str]]) -> str:
    return " ".join(f"{p['name']} {p['email']}" for p in people)


def _body_text(raw: bytes) -> str:
    msg = BytesParser(policy=policy.default).parsebytes(raw)
    part = msg.get_body(preferencelist=("plain", "html"))
    if part is None:
        return ""
    try:
        text = part.get_content()
    except (LookupError, UnicodeError, AssertionError):
        text = (part.get_payload(decode=True) or b"").decode("utf-8", "replace")
    return (html_to_text(text) if part.get_content_type() == "text/html" else text)[:BODY_LIMIT]


def condition_met(c: dict[str, Any], msg: dict[str, Any], body: Callable[[], str]) -> bool:
    field, value = c["field"], str(c.get("value", "")).casefold()
    if field == "has_attachment":
        hit = bool(msg["has_attachments"])
    elif field == "larger_than":
        hit = msg["size"] > int(value) * 1024
    elif field == "smaller_than":
        hit = msg["size"] < int(value) * 1024
    elif field == "body":
        hit = value in body().casefold()
    else:
        hit = value in (_people(msg[field]) if field in ("from", "to", "cc") else msg["subject"]).casefold()
    return hit != bool(c.get("negate"))


def matches(rule: MailRule, msg: dict[str, Any], body: Callable[[], str]) -> bool:
    results = (condition_met(c, msg, body) for c in rule.conditions)
    return any(results) if rule.match_any else all(results)


def inbox_state(conn: imaplib.IMAP4) -> tuple[int, int]:
    """(UIDVALIDITY, next UID) of the Inbox."""
    typ, data = conn.status("INBOX", "(UIDNEXT UIDVALIDITY)")
    _ok(typ, data, "STATUS")
    counts = parse(data)[1]
    values = {counts[j].decode().upper(): int(counts[j + 1]) for j in range(0, len(counts), 2)}
    return values["UIDVALIDITY"], values["UIDNEXT"]


def _apply_to(conn: imaplib.IMAP4, rules: list[MailRule], msg: dict[str, Any], folders: set[str],
              trash: str | None) -> bool:
    """Runs the rules on one message, in order. True if the message left the Inbox."""
    uid = str(msg["uid"])
    cache: list[str] = []

    def body() -> str:
        if not cache:
            cache.append(_body_text(_fetch_raw(conn, msg["uid"], peek=True, limit=BODY_FETCH)[0]))
        return cache[0]

    for rule in rules:
        if not matches(rule, msg, body):
            continue
        # Moving or deleting ends the message's stay in the Inbox, so it goes last.
        for a in sorted(rule.actions, key=lambda a: a["type"] in ("move", "delete")):
            kind, folder = a["type"], a.get("folder")
            if kind in ("mark_read", "flag"):
                flag = "\\Seen" if kind == "mark_read" else "\\Flagged"
                typ, data = conn.uid("STORE", uid, "+FLAGS.SILENT", f"({flag})")
                _ok(typ, data, "STORE")
            elif kind == "copy" and folder in folders:
                typ, data = conn.uid("COPY", uid, mailbox_arg(folder))
                _ok(typ, data, "COPY")
            elif kind == "move" and folder in folders:
                _uid_move(conn, [msg["uid"]], folder)
                return True
            elif kind == "delete" and trash:
                _uid_move(conn, [msg["uid"]], trash)
                return True
        if rule.stop:
            break
    return False


def run_rules(conn: imaplib.IMAP4, rules: list[MailRule], start_uid: int,
              everything: bool = True) -> Iterator[tuple[int, int]]:
    """Runs the rules on Inbox messages with UID >= start_uid. After every chunk of messages it yields
    (last UID handled, messages moved out of the Inbox), so the caller can save its place as it goes.
    Unless `everything`, mail older than MAX_AGE is left alone. One message that fails is logged and skipped,
    so it can't stop the rest or make the next run repeat the messages before it."""
    _select(conn, "INBOX", readonly=False)
    typ, data = conn.uid("SEARCH", "UID", f"{start_uid}:*")
    _ok(typ, data, "SEARCH")
    uids = sorted(u for u in map(int, (data[0] or b"").split()) if u >= start_uid)  # "n:*" always includes the last
    folders, trash = {f["name"] for f in list_folders(conn, with_counts=False)}, role_folder(conn, "trash")
    for i in range(0, len(uids), CHUNK):
        chunk = uids[i:i + CHUNK]
        moved = 0
        for msg in _summaries(conn, chunk):
            if not everything and msg["date"] and datetime.fromisoformat(msg["date"]) < datetime.now(UTC) - MAX_AGE:
                continue
            try:
                moved += _apply_to(conn, rules, msg, folders, trash)
            except imaplib.IMAP4.abort:  # connection died: fail the run, the cursor stays, the next run retries
                raise
            except (imaplib.IMAP4.error, AppError):  # AppError: the message was deleted while we looked at it
                log.warning("rules skipped a message", extra={"uid": msg["uid"]}, exc_info=True)
        yield chunk[-1], moved


async def retarget(db: AsyncSession, user_id: Any, old: str, new: str | None, delimiter: str | None) -> None:
    """A folder was renamed (new = its new name, subfolders follow) or deleted (new = None: rules that used it
    are switched off, because they would silently do nothing)."""
    rules = (await db.execute(select(MailRule).where(MailRule.user_id == user_id))).scalars().all()
    for rule in rules:
        changed, actions = False, []
        for a in rule.actions:
            f = a.get("folder")
            if f and (f == old or (delimiter and f.startswith(old + delimiter))):
                changed = True
                if new is not None:
                    a = {**a, "folder": new + f[len(old):]}
            actions.append(a)
        if changed:
            rule.actions = actions
            if new is None:
                rule.enabled = False
    await db.flush()


async def reorder(db: AsyncSession, user_id: Any, ids: list[Any]) -> None:
    for position, rule_id in enumerate(ids):
        await db.execute(update(MailRule).where(MailRule.id == rule_id, MailRule.user_id == user_id)
                         .values(position=position))


