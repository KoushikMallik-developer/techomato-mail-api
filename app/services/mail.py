"""Mailbox operations over IMAP. The mailbox is always the signed-in user's own address; nothing in a
request can name another mailbox."""

import imaplib
import re
from datetime import datetime
from typing import Any

from app.core.errors import AppError, Conflict, NotFound
from app.imap import message as msgparse
from app.imap.pool import ImapPool
from app.imap.protocol import decode_mailbox, mailbox_arg, page_desc, parse, parse_fetch, parse_seq_set
from app.models import MailboxStatus, User
from app.provisioning.imap import ImapError

SPECIAL_USE = {"\\SENT": "sent", "\\DRAFTS": "drafts", "\\JUNK": "junk", "\\TRASH": "trash", "\\ARCHIVE": "archive"}
CANONICAL = {"inbox": "INBOX", "sent": "Sent", "drafts": "Drafts", "junk": "Junk", "trash": "Trash",
             "archive": "Archive"}
SUMMARY_HEADERS = "BODY.PEEK[HEADER.FIELDS (FROM TO CC SUBJECT)]"


class MailboxUnavailable(AppError):
    status_code, code = 503, "mailbox_unavailable"


def _ok(typ: str, data: Any, what: str) -> None:
    if typ != "OK":
        raise imaplib.IMAP4.error(f"{what} failed: {data!r}")


def _uid_set(uids: list[int]) -> str:
    return ",".join(str(u) for u in sorted(set(uids)))


def _internaldate(value: bytes | None) -> str | None:
    if not value:
        return None
    return datetime.strptime(value.decode().strip(), "%d-%b-%Y %H:%M:%S %z").isoformat()


def _flags(value: list[bytes] | None) -> set[str]:
    return {f.decode().upper() for f in value or []}


def _has_attachments(structure: Any) -> bool:
    # shortcut: looks for an "attachment" disposition anywhere in BODYSTRUCTURE; a parameter literally
    # named "attachment" would be a false positive. Walk the structure per RFC 3501 if that ever matters.
    if isinstance(structure, list):
        if len(structure) >= 2 and isinstance(structure[0], bytes) and structure[0].upper() == b"ATTACHMENT" \
                and (structure[1] is None or isinstance(structure[1], list)):
            return True
        return any(_has_attachments(s) for s in structure)
    return False


# ---------- synchronous operations, run on a pooled connection in a worker thread ----------

def list_folders(conn: imaplib.IMAP4, with_counts: bool = True) -> list[dict[str, Any]]:
    typ, data = conn.list()
    _ok(typ, data, "LIST")
    entries = parse(data)
    folders = []
    for i in range(0, len(entries) - 2, 3):
        flags, delim, raw = entries[i:i + 3]
        flags = _flags(flags)
        if flags & {"\\NOSELECT", "\\NONEXISTENT"}:
            continue
        name = decode_mailbox(raw.decode())
        role = "inbox" if name.upper() == "INBOX" else next((SPECIAL_USE[f] for f in flags if f in SPECIAL_USE), None)
        folders.append({"name": "INBOX" if role == "inbox" else name, "role": role,
                        "delimiter": delim.decode() if delim else None})
    if not any(f["role"] == "archive" for f in folders):  # the server has no \Archive folder configured
        for f in folders:
            if f["name"].lower() == "archive" and f["role"] is None:
                f["role"] = "archive"
    # one folder per role (production has both "Sent" and "Sent Messages" as \Sent): prefer the canonical name
    for role, canonical in CANONICAL.items():
        holders = [f for f in folders if f["role"] == role]
        keep = next((f for f in holders if f["name"] == canonical), holders[0] if holders else None)
        for f in holders:
            if f is not keep:
                f["role"] = None
    if with_counts:
        items = "(MESSAGES UNSEEN SIZE)" if "STATUS=SIZE" in conn.capabilities else "(MESSAGES UNSEEN)"
        for f in folders:
            typ, data = conn.status(mailbox_arg(f["name"]), items)
            _ok(typ, data, "STATUS")
            counts = parse(data)[1]
            values = {counts[j].decode().upper(): int(counts[j + 1]) for j in range(0, len(counts), 2)}
            f["total"], f["unread"] = values.get("MESSAGES", 0), values.get("UNSEEN", 0)
            f["size"] = values.get("SIZE", 0)
    return folders


def _select(conn: imaplib.IMAP4, folder: str, readonly: bool) -> int:
    typ, data = conn.select(mailbox_arg(folder), readonly)
    if typ != "OK":
        raise NotFound("That folder doesn't exist.", code="folder_not_found")
    return int(data[0] or 0)


def _summaries(conn: imaplib.IMAP4, uids: list[int]) -> list[dict[str, Any]]:
    if not uids:
        return []
    items = f"(UID FLAGS INTERNALDATE RFC822.SIZE BODYSTRUCTURE{' PREVIEW' if 'PREVIEW' in conn.capabilities else ''}" \
            f" {SUMMARY_HEADERS})"
    typ, data = conn.uid("FETCH", _uid_set(uids), items)
    _ok(typ, data, "FETCH")
    out = {}
    for m in parse_fetch(data):
        if "UID" not in m:  # unsolicited flag update for some other message
            continue
        uid = int(m["UID"])
        headers = msgparse.parse_headers(next((v for k, v in m.items() if k.startswith("BODY[")), None) or b"")
        flags = _flags(m.get("FLAGS"))
        out[uid] = {
            "uid": uid, "subject": msgparse.header(headers, "Subject"),
            "from": msgparse.addresses(headers, "From"), "to": msgparse.addresses(headers, "To"),
            "cc": msgparse.addresses(headers, "Cc"), "date": _internaldate(m.get("INTERNALDATE")),
            "size": int(m.get("RFC822.SIZE") or 0), "snippet": (m.get("PREVIEW") or b"").decode("utf-8", "replace"),
            "seen": "\\SEEN" in flags, "flagged": "\\FLAGGED" in flags, "answered": "\\ANSWERED" in flags,
            "has_attachments": _has_attachments(m.get("BODYSTRUCTURE")),
        }
    return [out[u] for u in uids if u in out]


def list_messages(conn: imaplib.IMAP4, folder: str, before: int | None, limit: int, flagged: bool) -> dict[str, Any]:
    _select(conn, folder, readonly=True)
    # ESEARCH answers with a compact UID set ("1:4000,4002"), so large folders stay cheap.
    typ, data = conn.uid("SEARCH", "RETURN", "(ALL)", "FLAGGED" if flagged else "ALL")
    _ok(typ, data, "SEARCH")
    esearch = b" ".join(d for d in conn.response("ESEARCH")[1] if d)
    found = re.search(rb"\bALL (\S+)", esearch)
    uids, skipped, total, more = page_desc(parse_seq_set(found.group(1).decode()) if found else [], before, limit)
    return {"messages": _summaries(conn, uids), "total": total, "offset": skipped,
            "next_cursor": uids[-1] if more else None}


def _fetch_raw(conn: imaplib.IMAP4, uid: int, peek: bool, limit: int | None = None) -> tuple[bytes, set[str]]:
    """The whole message, or only its first `limit` bytes."""
    part = f"<0.{limit}>" if limit else ""
    typ, data = conn.uid("FETCH", str(uid), f"(UID FLAGS BODY{'.PEEK' if peek else ''}[]{part})")
    _ok(typ, data, "FETCH")
    key = "BODY[]<0>" if limit else "BODY[]"
    for m in parse_fetch(data):
        if m.get("UID") is not None and int(m["UID"]) == uid and key in m:
            return m[key] or b"", _flags(m.get("FLAGS"))
    raise NotFound("That message doesn't exist anymore.", code="message_not_found")


def get_message(conn: imaplib.IMAP4, folder: str, uid: int) -> dict[str, Any]:
    _select(conn, folder, readonly=False)
    raw, flags = _fetch_raw(conn, uid, peek=False)  # opening a message marks it read, as in every client
    summary = _summaries(conn, [uid])
    p = msgparse.parse_message(raw)
    return {**(summary[0] if summary else {"uid": uid}), "seen": True, "flagged": "\\FLAGGED" in flags,
            "subject": p.subject, "from": p.sender, "to": p.to, "cc": p.cc, "bcc": p.bcc, "reply_to": p.reply_to,
            "message_id": p.message_id, "references": p.references, "html": p.html,
            "has_remote_content": p.has_remote_content, "attachments": p.attachments, "folder": folder}


def get_attachments(conn: imaplib.IMAP4, folder: str, uid: int, indexes: list[int]) -> list[tuple[str, bytes]]:
    """One download and one parse of the message, however many of its attachments are wanted."""
    _select(conn, folder, readonly=True)
    found = msgparse.attachments(_fetch_raw(conn, uid, peek=True)[0], indexes)
    if None in found:
        raise NotFound("That attachment doesn't exist.", code="attachment_not_found")
    return found  # type: ignore[return-value]


def get_source(conn: imaplib.IMAP4, folder: str, uid: int) -> bytes:
    """The raw RFC 822 message, read without marking it seen."""
    _select(conn, folder, readonly=True)
    return _fetch_raw(conn, uid, peek=True)[0]


def get_attachment(conn: imaplib.IMAP4, folder: str, uid: int, index: int) -> tuple[str, bytes]:
    return get_attachments(conn, folder, uid, [index])[0]


def set_flags(conn: imaplib.IMAP4, folder: str, uids: list[int], seen: bool | None, flagged: bool | None) -> None:
    _select(conn, folder, readonly=False)
    for flag, on in (("\\Seen", seen), ("\\Flagged", flagged)):
        if on is not None:
            typ, data = conn.uid("STORE", _uid_set(uids), "+FLAGS.SILENT" if on else "-FLAGS.SILENT", f"({flag})")
            _ok(typ, data, "STORE")


def _expand_uid_set(text: str) -> list[int]:
    out: list[int] = []
    for part in text.split(","):
        lo, _, hi = part.partition(":")
        a, b = int(lo), int(hi or lo)
        out.extend(range(min(a, b), max(a, b) + 1))
    return out


def _uid_move(conn: imaplib.IMAP4, uids: list[int], target: str) -> list[int]:
    """UID MOVE, returning the messages' new UIDs in `target` (UIDPLUS COPYUID), or [] if the server doesn't say."""
    conn.untagged_responses.pop("COPYUID", None)  # drop any stale code from an earlier command
    typ, data = conn.uid("MOVE", _uid_set(uids), mailbox_arg(target))
    _ok(typ, data, "MOVE")
    new: list[int] = []
    for code in conn.untagged_responses.pop("COPYUID", []):  # b"<uidvalidity> <source set> <target set>"
        fields = (code.decode() if isinstance(code, bytes) else str(code)).split()
        if len(fields) == 3:
            new.extend(_expand_uid_set(fields[2]))
    return new


def move(conn: imaplib.IMAP4, folder: str, uids: list[int], target: str) -> list[int]:
    """Returns the new UIDs in `target`, so the move can be undone."""
    if target == folder:
        return []
    if target not in {f["name"] for f in list_folders(conn, with_counts=False)}:
        raise NotFound("That folder doesn't exist.", code="folder_not_found")
    _select(conn, folder, readonly=False)
    return _uid_move(conn, uids, target)


def delete(conn: imaplib.IMAP4, folder: str, uids: list[int]) -> dict[str, Any]:
    """Moves to Trash; in Trash itself, deletes permanently. When trashed, also says where Undo moves them back from."""
    trash = next((f["name"] for f in list_folders(conn, with_counts=False) if f["role"] == "trash"), None)
    _select(conn, folder, readonly=False)
    if trash and folder != trash:
        return {"result": "trashed", "folder": trash, "uids": _uid_move(conn, uids, trash)}
    typ, data = conn.uid("STORE", _uid_set(uids), "+FLAGS.SILENT", "(\\Deleted)")
    _ok(typ, data, "STORE")
    typ, data = conn.uid("EXPUNGE", _uid_set(uids))  # UID EXPUNGE: only these, never others marked \Deleted
    _ok(typ, data, "EXPUNGE")
    return {"result": "deleted", "folder": None, "uids": []}


def append(conn: imaplib.IMAP4, folder: str, raw: bytes, flags: str) -> int | None:
    """APPENDs and returns the new UID (UIDPLUS APPENDUID), if the server reports it."""
    typ, data = conn.append(mailbox_arg(folder), f"({flags})", None, raw)
    _ok(typ, data, "APPEND")
    found = re.search(rb"APPENDUID \d+ (\d+)", b" ".join(d for d in data if isinstance(d, bytes)))
    return int(found.group(1)) if found else None


def expunge(conn: imaplib.IMAP4, folder: str, uids: list[int]) -> None:
    _select(conn, folder, readonly=False)
    typ, data = conn.uid("STORE", _uid_set(uids), "+FLAGS.SILENT", r"(\Deleted)")
    _ok(typ, data, "STORE")
    typ, data = conn.uid("EXPUNGE", _uid_set(uids))
    _ok(typ, data, "EXPUNGE")


def role_folder(conn: imaplib.IMAP4, role: str) -> str | None:
    return next((f["name"] for f in list_folders(conn, with_counts=False) if f["role"] == role), None)


def _custom(conn: imaplib.IMAP4, name: str) -> dict[str, Any]:
    folder = next((f for f in list_folders(conn, with_counts=False) if f["name"] == name), None)
    if folder is None:
        raise NotFound("That folder doesn't exist.", code="folder_not_found")
    if folder["role"]:
        raise Conflict("System folders can't be changed.", code="system_folder")
    return folder


def folder_delimiter(folders: list[dict[str, Any]]) -> str | None:
    return next((f["delimiter"] for f in folders if f["delimiter"]), None)


def _check_new_name(conn: imaplib.IMAP4, name: str, moving: str | None = None) -> None:
    """A folder may sit inside another of the user's own folders ("Clients/Acme"), never inside a system one."""
    folders = list_folders(conn, with_counts=False)
    delimiter = folder_delimiter(folders)
    by_name = {f["name"].lower(): f for f in folders}
    if name.upper() == "INBOX" or name.lower() in by_name:
        raise Conflict("A folder with that name already exists.", code="folder_exists")
    if not delimiter:
        return
    parts = name.split(delimiter)
    if any(not p.strip() for p in parts):
        raise AppError("Folder names can't be empty.", code="invalid_folder_name")
    parent = by_name.get(delimiter.join(parts[:-1]).lower()) if len(parts) > 1 else None
    if len(parts) > 1 and (parent is None or parent["role"]):
        raise AppError("Folders can only be created inside your own folders.", code="folder_not_found")
    if moving and name.lower().startswith(moving.lower() + delimiter):
        raise AppError("A folder can't be moved into itself.", code="invalid_folder_name")


def create_folder(conn: imaplib.IMAP4, name: str) -> None:
    _check_new_name(conn, name)
    typ, data = conn.create(mailbox_arg(name))
    _ok(typ, data, "CREATE")
    conn.subscribe(mailbox_arg(name))


def rename_folder(conn: imaplib.IMAP4, name: str, new_name: str) -> None:
    """Subfolders follow (IMAP RENAME moves the whole branch)."""
    _custom(conn, name)
    _check_new_name(conn, new_name, moving=name)
    typ, data = conn.rename(mailbox_arg(name), mailbox_arg(new_name))
    _ok(typ, data, "RENAME")
    conn.unsubscribe(mailbox_arg(name))
    conn.subscribe(mailbox_arg(new_name))


def delete_folder(conn: imaplib.IMAP4, name: str) -> None:
    """Like removing a Gmail label: the messages are kept (moved to Archive), only the folder goes.
    A folder that still has subfolders is refused, so a whole branch is never removed by one click."""
    _custom(conn, name)
    folders = list_folders(conn, with_counts=False)
    delimiter = folder_delimiter(folders)
    if delimiter and any(f["name"].startswith(name + delimiter) for f in folders):
        raise Conflict("This folder has subfolders. Delete or move them first.", code="folder_has_children")
    keep = role_folder(conn, "archive") or "INBOX"
    if _select(conn, name, readonly=False):
        typ, data = conn.uid("MOVE", "1:*", mailbox_arg(keep))
        _ok(typ, data, "MOVE")
    conn.unselect() if "UNSELECT" in conn.capabilities else conn.close()
    conn.unsubscribe(mailbox_arg(name))
    typ, data = conn.delete(mailbox_arg(name))
    _ok(typ, data, "DELETE")


def empty_folder(conn: imaplib.IMAP4, name: str) -> int:
    """Empty Trash / Spam. Refused for every other folder."""
    folder = next((f for f in list_folders(conn, with_counts=False) if f["name"] == name), None)
    if not folder or folder["role"] not in ("trash", "junk"):
        raise Conflict("Only Trash and Spam can be emptied.", code="not_emptiable")
    count = _select(conn, name, readonly=False)
    if count:
        typ, data = conn.uid("STORE", "1:*", "+FLAGS.SILENT", r"(\Deleted)")
        _ok(typ, data, "STORE")
        typ, data = conn.expunge()
        _ok(typ, data, "EXPUNGE")
    return count


# ---------- async facade used by the API ----------

class MailService:
    def __init__(self, pool: ImapPool, user: User) -> None:
        if user.mailbox_status != MailboxStatus.READY:
            raise Conflict("Your mailbox is still being set up.", code="mailbox_not_ready")
        self.pool, self.email = pool, user.email

    async def _run(self, op, *args):  # noqa: ANN001,ANN002,ANN202
        try:
            return await self.pool.run(self.email, lambda conn: op(conn, *args))
        except (ImapError, imaplib.IMAP4.abort, OSError) as exc:
            raise MailboxUnavailable("Can't reach your mailbox right now. Please try again.") from exc
        except imaplib.IMAP4.error as exc:
            raise MailboxUnavailable("Your mailbox couldn't complete that request.") from exc

    async def folders(self) -> list[dict[str, Any]]:
        return await self._run(list_folders)

    async def messages(self, folder: str, before: int | None, limit: int, flagged: bool) -> dict[str, Any]:
        return await self._run(list_messages, folder, before, limit, flagged)

    async def message(self, folder: str, uid: int) -> dict[str, Any]:
        return await self._run(get_message, folder, uid)

    async def attachment(self, folder: str, uid: int, index: int) -> tuple[str, bytes]:
        return await self._run(get_attachment, folder, uid, index)

    async def source(self, folder: str, uid: int) -> bytes:
        return await self._run(get_source, folder, uid)

    async def set_flags(self, folder: str, uids: list[int], seen: bool | None, flagged: bool | None) -> None:
        await self._run(set_flags, folder, uids, seen, flagged)

    async def move(self, folder: str, uids: list[int], target: str) -> list[int]:
        return await self._run(move, folder, uids, target)

    async def delete(self, folder: str, uids: list[int]) -> dict[str, Any]:
        return await self._run(delete, folder, uids)

    async def create_folder(self, name: str) -> None:
        await self._run(create_folder, name)

    async def rename_folder(self, name: str, new_name: str) -> None:
        await self._run(rename_folder, name, new_name)

    async def delete_folder(self, name: str) -> None:
        await self._run(delete_folder, name)

    async def empty_folder(self, name: str) -> int:
        return await self._run(empty_folder, name)

    async def search(self, query: str, limit: int) -> dict[str, Any]:
        from app.services.search import search  # noqa: PLC0415 - avoids an import cycle
        return await self._run(search, query, limit)

    async def run(self, op, *args):  # noqa: ANN001,ANN002,ANN201 - other services' IMAP work, same error mapping
        return await self._run(op, *args)
