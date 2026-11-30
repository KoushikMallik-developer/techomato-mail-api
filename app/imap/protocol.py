"""The parts of IMAP that imaplib leaves raw: mailbox-name encoding, quoting, response parsing."""

import base64
import re
from collections.abc import Iterator
from typing import Any

# ---------- mailbox names: modified UTF-7 (RFC 3501 §5.1.3) ----------


def encode_mailbox(name: str) -> str:
    out: list[str] = []
    pending: list[str] = []

    def flush() -> None:
        if pending:
            b64 = base64.b64encode("".join(pending).encode("utf-16-be")).rstrip(b"=").replace(b"/", b",")
            out.append(f"&{b64.decode()}-")
            pending.clear()

    for ch in name:
        if 0x20 <= ord(ch) <= 0x7E:
            flush()
            out.append("&-" if ch == "&" else ch)
        else:
            pending.append(ch)
    flush()
    return "".join(out)


def decode_mailbox(raw: str) -> str:
    def _dec(m: re.Match[str]) -> str:
        s = m.group(1).replace(",", "/")
        return base64.b64decode(s + "=" * (-len(s) % 4)).decode("utf-16-be") if s else "&"
    return re.sub(r"&([^-]*)-", _dec, raw)


def quote(value: str) -> str:
    """An IMAP quoted string. imaplib sends arguments verbatim, so every mailbox name goes through this."""
    if any(c in value for c in "\r\n\0"):
        raise ValueError("control characters are not allowed")
    return '"' + value.replace("\\", "\\\\").replace('"', '\\"') + '"'


def mailbox_arg(name: str) -> str:
    return quote(encode_mailbox(name))


# ---------- response parsing ----------

_TOKEN = re.compile(rb"""
    \s*(?:
      (?P<open>\() | (?P<close>\)) |
      "(?P<quoted>(?:\\.|[^"\\])*)" |
      \{(?P<literal>\d+)\+?\}\s*\Z |
      (?P<atom>[^\s()"\[\]]+(?:\[[^\]]*\](?:<\d+>)?)?)
    )""", re.VERBOSE)


def _lex(chunk: bytes) -> Iterator[tuple[str, bytes]]:
    pos = 0
    while pos < len(chunk):
        if chunk[pos:].isspace():
            return
        m = _TOKEN.match(chunk, pos)
        if not m or m.end() == pos:
            raise ValueError(f"unparseable IMAP response near {chunk[pos:pos + 40]!r}")
        pos = m.end()
        kind = m.lastgroup
        if kind == "quoted":
            yield kind, re.sub(rb"\\(.)", rb"\1", m.group(kind))
        elif kind != "literal":  # the literal's bytes arrive as the next tuple element
            yield kind, m.group(kind) or b""


def _tokens(data: list[Any]) -> Iterator[tuple[str, bytes]]:
    # imaplib splits a response at each literal: (b'... {123}', b'<123 bytes>'), then the rest as bytes.
    for item in data:
        if isinstance(item, tuple):
            yield from _lex(item[0])
            yield "string", item[1]
        elif item:
            yield from _lex(item)


def parse(data: list[Any]) -> list[Any]:
    """imaplib response data → nested lists; strings and atoms as bytes, NIL as None."""
    stack: list[list[Any]] = [[]]
    for kind, value in _tokens(data):
        if kind == "open":
            stack.append([])
        elif kind == "close":
            if len(stack) == 1:
                raise ValueError("unbalanced parenthesis in IMAP response")
            done = stack.pop()
            stack[-1].append(done)
        elif kind == "atom" and value.upper() == b"NIL":
            stack[-1].append(None)
        else:
            stack[-1].append(value)
    if len(stack) != 1:
        raise ValueError("unbalanced parenthesis in IMAP response")
    return stack[0]


def parse_fetch(data: list[Any]) -> list[dict[str, Any]]:
    """FETCH data → one dict per message, keys upper-cased (e.g. "UID", "FLAGS", "BODY[]")."""
    if data == [None]:
        return []
    items = parse(data)
    out = []
    for i in range(1, len(items), 2):  # items alternate: sequence number, (key value key value ...)
        pairs = items[i]
        out.append({pairs[j].decode().upper(): pairs[j + 1] for j in range(0, len(pairs) - 1, 2)})
    return out


def parse_seq_set(value: str) -> list[tuple[int, int]]:
    """'1:3,7,12:10' → [(1, 3), (7, 7), (10, 12)]."""
    ranges = []
    for part in filter(None, value.split(",")):
        lo, _, hi = part.partition(":")
        a, b = int(lo), int(hi or lo)
        ranges.append((min(a, b), max(a, b)))
    return ranges


def page_desc(ranges: list[tuple[int, int]], before: int | None, limit: int) -> tuple[list[int], int, int, bool]:
    """Newest-first page of UIDs below `before` without expanding the whole set.
    Returns (uids, how many newer were skipped, total, more_after_this_page)."""
    total = sum(hi - lo + 1 for lo, hi in ranges)
    skipped, uids = 0, []
    for lo, hi in sorted(ranges, reverse=True):
        if before is not None:
            if lo >= before:
                skipped += hi - lo + 1
                continue
            if hi >= before:
                skipped += hi - before + 1
                hi = before - 1
        for uid in range(hi, lo - 1, -1):
            if len(uids) == limit:
                return uids, skipped, total, True
            uids.append(uid)
    return uids, skipped, total, False
