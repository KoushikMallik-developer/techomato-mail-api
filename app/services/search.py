"""Mail search over IMAP SEARCH (Dovecot's own index). Gmail-style operators:

    from:ana  to:bob  subject:"q4 plan"  is:unread  is:read  is:starred  has:attachment
    in:inbox|sent|drafts|archive|spam|trash|<label>  after:2026/01/31  before:2026/12/01  plain words

Without in:, Trash and Spam are left out (as in Gmail). Swap this module for a full-text engine later
(Dovecot FTS or a separate index) without touching the API: it only exposes search(conn, query, limit).
"""

import imaplib
import re
from datetime import datetime
from typing import Any

from app.core.errors import AppError
from app.imap.protocol import page_desc, parse_seq_set, quote
from app.services.mail import _ok, _select, _summaries, list_folders

_TOKEN = re.compile(r'(\w+):("[^"]*"|\S+)|"([^"]*)"|(\S+)')
_ROLES = {"inbox": "inbox", "sent": "sent", "drafts": "drafts", "archive": "archive", "spam": "junk",
          "junk": "junk", "trash": "trash"}
_FIELDS = {"from": "FROM", "to": "TO", "cc": "CC", "subject": "SUBJECT"}
_FLAGS = {("is", "unread"): "UNSEEN", ("is", "read"): "SEEN", ("is", "starred"): "FLAGGED",
          ("has", "attachment"): 'HEADER Content-Type "multipart/mixed"'}  # shortcut: approximates attachments


class Query:
    def __init__(self, criteria: list[str], literal: str | None, folder: str | None) -> None:
        self.criteria, self.literal, self.folder = criteria, literal, folder


def parse_query(q: str) -> Query:
    criteria: list[str] = []
    literal: str | None = None
    folder: str | None = None

    def term(key: str, value: str) -> None:
        nonlocal literal
        if value.isascii():
            criteria.append(f"{key} {quote(value)}")
        elif literal is None:  # imaplib can send exactly one literal, and only as the last argument
            literal = value
            criteria.append(key)
        else:
            raise AppError("Only one non-English search term is supported at a time.", code="search_unsupported")

    for m in _TOKEN.finditer(q):
        op, value, phrase, word = m.group(1), m.group(2), m.group(3), m.group(4)
        if op:
            op, value = op.lower(), value.strip('"')
            if (op, value.lower()) in _FLAGS:
                criteria.append(_FLAGS[(op, value.lower())])
            elif op in _FIELDS:
                term(_FIELDS[op], value)
            elif op == "in":
                folder = value
            elif op in ("after", "before"):
                try:
                    day = datetime.strptime(value.replace("-", "/"), "%Y/%m/%d")
                except ValueError:
                    raise AppError(f"Dates look like {op}:2026/01/31.", code="search_bad_date") from None
                criteria.append(f"{'SINCE' if op == 'after' else 'BEFORE'} {day.strftime('%d-%b-%Y')}")
            else:
                term("TEXT", m.group(0))
        elif phrase is not None or word:
            term("TEXT", phrase if phrase is not None else word)
    # IMAP needs the literal-carrying key last
    if literal is not None:
        key = next(c for c in criteria if " " not in c and c in ("TEXT", "FROM", "TO", "CC", "SUBJECT"))
        criteria.remove(key)
        criteria.append(key)
    return Query(criteria or ["ALL"], literal, folder)


def search(conn: imaplib.IMAP4, q: str, limit: int) -> dict[str, Any]:
    query = parse_query(q)
    folders = list_folders(conn, with_counts=False)
    if query.folder:
        wanted = query.folder.lower()
        targets = [f for f in folders if f["role"] == _ROLES.get(wanted) or f["name"].lower() == wanted]
    else:
        targets = [f for f in folders if f["role"] not in ("trash", "junk")]
    found, total = [], 0
    for folder in targets:
        _select(conn, folder["name"], readonly=True)
        if query.literal is not None:
            conn.literal = query.literal.encode()
        typ, data = conn.uid("SEARCH", "RETURN", "(ALL)", "CHARSET", "UTF-8", *query.criteria)
        _ok(typ, data, "SEARCH")
        esearch = b" ".join(d for d in conn.response("ESEARCH")[1] if d)
        hit = re.search(rb"\bALL (\S+)", esearch)
        uids, _, count, _ = page_desc(parse_seq_set(hit.group(1).decode()) if hit else [], None, limit)
        total += count
        found += [{**m, "folder": folder["name"]} for m in _summaries(conn, uids)]
    found.sort(key=lambda m: m["date"] or "", reverse=True)
    return {"messages": found[:limit], "total": total}

