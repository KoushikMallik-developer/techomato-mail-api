"""Mailbox reading against a real Dovecot 2.3.21 (dovecot-test): provisioning with the real IMAP preparer,
messages appended over IMAP (nothing is ever sent), then the API reads and changes them."""

import base64
import socket
import uuid
from email.message import EmailMessage
from email.utils import formatdate

import pytest
from httpx import AsyncClient
from sqlalchemy import select

from app.core.config import get_settings
from app.db.session import SessionLocal
from app.imap.message import sanitize_html
from app.imap.pool import get_imap_pool
from app.imap.protocol import decode_mailbox, encode_mailbox, mailbox_arg, page_desc, parse_fetch, parse_seq_set, quote
from app.models import MailboxStatus, User
from app.provisioning.imap import master_login
from tests.conftest import FakeOutbox, create_user, login

PNG = base64.b64decode("iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mP8z8BQDwAEhQGAhKmMIQAA"
                       "AABJRU5ErkJggg==")


def make(subject: str = "Hello", sender: str = "Alice Example <alice@example.org>", text: str = "Hi there",
         html: str | None = None, attachments: tuple = (), inline_png: str | None = None) -> bytes:
    m = EmailMessage()
    m["From"], m["To"], m["Subject"], m["Date"] = sender, "you@techomato.com", subject, formatdate()
    m["Message-ID"] = f"<{uuid.uuid4().hex}@example.org>"
    m.set_content(text)
    if html:
        m.add_alternative(html, subtype="html")
        if inline_png:
            m.get_payload()[1].add_related(PNG, "image", "png", cid=f"<{inline_png}>")
    for name, data, ctype in attachments:
        maintype, subtype = ctype.split("/")
        m.add_attachment(data, maintype=maintype, subtype=subtype, filename=name)
    return m.as_bytes()


def append(email: str, folder: str, raw: bytes, flags: str = "") -> None:
    conn = master_login(get_settings(), email)
    try:
        typ, data = conn.append(mailbox_arg(folder), f"({flags})" if flags else None, None, raw)
        assert typ == "OK", data
    finally:
        conn.logout()


async def page(client: AsyncClient, folder: str = "INBOX", **params) -> dict:  # noqa: ANN003
    r = await client.get("/api/v1/mail/messages", params={"folder": folder, **params})
    assert r.status_code == 200, r.text
    return r.json()


# ---------- protocol helpers ----------

@pytest.mark.parametrize("name", ["Reçus", "Tom & Jerry", "日本語", "Emoji 📬", "plain"])
def test_mailbox_names_roundtrip_modified_utf7(name: str) -> None:
    encoded = encode_mailbox(name)
    assert encoded.isascii() and decode_mailbox(encoded) == name


def test_known_modified_utf7_vectors() -> None:
    assert encode_mailbox("Tom & Jerry") == "Tom &- Jerry"
    assert encode_mailbox("Reçus") == "Re&AOc-us"


def test_mailbox_quoting_rejects_injection() -> None:
    assert mailbox_arg('a"b\\c') == '"a\\"b\\\\c"'
    # modified UTF-7 encodes control characters, so a name can never smuggle in a second command
    assert not any(c in mailbox_arg("INBOX\r\nA1 DELETE INBOX") for c in "\r\n")
    with pytest.raises(ValueError):
        quote("INBOX\r\nA1 DELETE INBOX")


def test_fetch_parser_handles_literals_quoted_and_nested() -> None:
    data = [(b'1 (UID 7 FLAGS (\\Seen \\Flagged) BODY[HEADER.FIELDS (SUBJECT)] {12}', b"Subject: x\r\n"),
            b' PREVIEW "say \\"hi\\"" BODYSTRUCTURE ("TEXT" "PLAIN" NIL))']
    [m] = parse_fetch(data)
    assert m["UID"] == b"7" and m["FLAGS"] == [b"\\Seen", b"\\Flagged"]
    assert m["BODY[HEADER.FIELDS (SUBJECT)]"] == b"Subject: x\r\n"
    assert m["PREVIEW"] == b'say "hi"' and m["BODYSTRUCTURE"] == [b"TEXT", b"PLAIN", None]


def test_paging_over_compact_uid_sets() -> None:
    ranges = parse_seq_set("1:3,7,10:12")
    assert page_desc(ranges, None, 4) == ([12, 11, 10, 7], 0, 7, True)
    assert page_desc(ranges, 7, 4) == ([3, 2, 1], 4, 7, False)
    assert page_desc([], None, 50) == ([], 0, 0, False)


def test_sanitizer_strips_active_content_but_keeps_layout() -> None:
    out = sanitize_html('<style>p{color:red}</style><table bgcolor="#fff"><tr><td style="padding:4px">'
                        '<a href="javascript:alert(1)" onclick="x()">a</a><a href="https://x.org">b</a>'
                        '<img src="cid:logo" onerror="x()"><script>alert(1)</script><iframe src="//x"></iframe>'
                        '<form action="//x"><input name="p"></form></td></tr></table>')
    for bad in ("javascript:", "onclick", "onerror", "<script", "alert(1)", "<iframe", "<form", "<input"):
        assert bad not in out
    for good in ("<style>p{color:red}</style>", 'bgcolor="#fff"', 'style="padding:4px"', 'src="cid:logo"',
                 'target="_blank"', "noopener"):
        assert good in out


# ---------- API ----------

async def test_folders_have_roles_and_counts(client: AsyncClient, mailbox: str) -> None:
    append(mailbox, "INBOX", make("one"))
    append(mailbox, "INBOX", make("two"), "\\Seen")
    r = await client.get("/api/v1/mail/folders")
    assert r.status_code == 200
    folders = {f["name"]: f for f in r.json()["folders"]}
    assert {n: f["role"] for n, f in folders.items()} == {
        "INBOX": "inbox", "Drafts": "drafts", "Sent": "sent", "Junk": "junk", "Trash": "trash", "Archive": "archive"}
    assert (folders["INBOX"]["total"], folders["INBOX"]["unread"]) == (2, 1)


async def test_message_list_pages_newest_first(client: AsyncClient, mailbox: str) -> None:
    for i in range(5):
        append(mailbox, "INBOX", make(f"msg {i}"))
    first = await page(client, limit=2)
    assert [m["subject"] for m in first["messages"]] == ["msg 4", "msg 3"]
    assert (first["total"], first["offset"]) == (5, 0) and first["next_cursor"]
    second = await page(client, limit=2, before=first["next_cursor"])
    assert [m["subject"] for m in second["messages"]] == ["msg 2", "msg 1"] and second["offset"] == 2
    last = await page(client, limit=2, before=second["next_cursor"])
    assert [m["subject"] for m in last["messages"]] == ["msg 0"] and last["next_cursor"] is None


async def test_summary_fields(client: AsyncClient, mailbox: str) -> None:
    pdf = (("a.pdf", b"%PDF-1.4", "application/pdf"),)
    append(mailbox, "INBOX", make("=?utf-8?q?Caf=C3=A9_menu?=", sender="=?utf-8?q?Ren=C3=A9?= <rene@example.org>",
                                  text="Today's special is soup.", attachments=pdf))
    [m] = (await page(client))["messages"]
    assert m["subject"] == "Café menu" and m["from"] == [{"name": "René", "email": "rene@example.org"}]
    assert m["snippet"].startswith("Today's special is soup")
    assert m["has_attachments"] and not m["seen"] and not m["flagged"] and m["date"]


async def test_open_message_sanitises_marks_read_and_inlines_cid_images(client: AsyncClient, mailbox: str) -> None:
    html = ('<p onclick="steal()">Hello <b>there</b></p><img src="cid:logo@x"><img src="https://tracker.example/p.gif">'
            '<script>alert(1)</script>')
    append(mailbox, "INBOX", make("Rich", html=html, inline_png="logo@x",
                                  attachments=(("report.csv", b"a,b\n1,2\n", "text/csv"),)))
    uid = (await page(client))["messages"][0]["uid"]
    r = await client.get(f"/api/v1/mail/messages/{uid}", params={"folder": "INBOX"})
    assert r.status_code == 200, r.text
    m = r.json()
    assert "<b>there</b>" in m["html"] and "steal" not in m["html"] and "<script" not in m["html"]
    assert "data:image/png;base64," in m["html"] and "cid:" not in m["html"]
    assert m["has_remote_content"]
    assert [(a["filename"], a["content_type"], a["size"]) for a in m["attachments"]] == [("report.csv", "text/csv", 8)]
    assert (await page(client))["messages"][0]["seen"]

    r = await client.get(f"/api/v1/mail/messages/{uid}/attachments/0", params={"folder": "INBOX"})
    assert r.status_code == 200 and r.content == b"a,b\n1,2\n"
    assert r.headers["content-type"] == "application/octet-stream"
    assert r.headers["content-disposition"] == "attachment; filename*=UTF-8''report.csv"
    r = await client.get(f"/api/v1/mail/messages/{uid}/attachments/1", params={"folder": "INBOX"})
    assert r.status_code == 404


async def test_message_source_is_plain_text_and_stays_unread(client: AsyncClient, mailbox: str) -> None:
    append(mailbox, "INBOX", make("Raw", text="hello"))
    uid = (await page(client))["messages"][0]["uid"]
    r = await client.get(f"/api/v1/mail/messages/{uid}/source", params={"folder": "INBOX"})
    assert r.status_code == 200 and b"Subject: Raw" in r.content and r.headers["content-type"].startswith("text/plain")
    assert not (await page(client))["messages"][0]["seen"]
    assert (await client.get("/api/v1/mail/messages/999/source", params={"folder": "INBOX"})).status_code == 404


async def test_plain_text_message_is_escaped_and_linkified(client: AsyncClient, mailbox: str) -> None:
    append(mailbox, "INBOX", make("Plain", text="<b>not bold</b>\nsee https://example.org/x?a=1&b=2."))
    uid = (await page(client))["messages"][0]["uid"]
    m = (await client.get(f"/api/v1/mail/messages/{uid}", params={"folder": "INBOX"})).json()
    assert "&lt;b&gt;not bold&lt;/b&gt;" in m["html"]
    assert '<a href="https://example.org/x?a=1&amp;b=2"' in m["html"] and not m["has_remote_content"]


async def test_flags_and_starred_filter(client: AsyncClient, mailbox: str) -> None:
    append(mailbox, "INBOX", make("a"))
    append(mailbox, "INBOX", make("b"))
    uids = [m["uid"] for m in (await page(client))["messages"]]
    r = await client.post("/api/v1/mail/messages/flags",
                          json={"folder": "INBOX", "uids": [uids[0]], "flagged": True, "seen": True})
    assert r.status_code == 204
    starred = await page(client, flagged="true")
    assert [m["uid"] for m in starred["messages"]] == [uids[0]] and starred["total"] == 1
    assert starred["messages"][0]["seen"]
    await client.post("/api/v1/mail/messages/flags", json={"folder": "INBOX", "uids": [uids[0]], "seen": False})
    assert not (await page(client))["messages"][0]["seen"]


async def test_archive_delete_and_delete_forever(client: AsyncClient, mailbox: str) -> None:
    append(mailbox, "INBOX", make("keep"))
    append(mailbox, "INBOX", make("bin"))
    keep, binned = [m["uid"] for m in (await page(client))["messages"]][::-1]
    r = await client.post("/api/v1/mail/messages/move", json={"folder": "INBOX", "uids": [keep], "to": "Archive"})
    archived = (await page(client, "Archive"))["messages"]
    assert [m["subject"] for m in archived] == ["keep"]
    assert r.json() == {"uids": [archived[0]["uid"]]}  # the new UID, so Undo can move it back
    r = await client.post("/api/v1/mail/messages/delete", json={"folder": "INBOX", "uids": [binned]})
    trash_uid = (await page(client, "Trash"))["messages"][0]["uid"]
    assert r.json() == {"result": "trashed", "folder": "Trash", "uids": [trash_uid]}
    assert (await page(client))["total"] == 0
    # Undo: move the reported UID back, and it is in the Inbox again
    await client.post("/api/v1/mail/messages/move", json={"folder": "Trash", "uids": [trash_uid], "to": "INBOX"})
    back = (await page(client))["messages"]
    assert [m["subject"] for m in back] == ["bin"]
    await client.post("/api/v1/mail/messages/delete", json={"folder": "INBOX", "uids": [back[0]["uid"]]})
    trash_uid = (await page(client, "Trash"))["messages"][0]["uid"]
    r = await client.post("/api/v1/mail/messages/delete", json={"folder": "Trash", "uids": [trash_uid]})
    assert r.json() == {"result": "deleted", "folder": None, "uids": []}
    assert (await page(client, "Trash"))["total"] == 0


async def test_unicode_folder_names(client: AsyncClient, mailbox: str) -> None:
    conn = master_login(get_settings(), mailbox)
    conn.create(mailbox_arg("Reçus & Factures"))
    conn.logout()
    append(mailbox, "Reçus & Factures", make("invoice"))
    folders = {f["name"]: f for f in (await client.get("/api/v1/mail/folders")).json()["folders"]}
    assert folders["Reçus & Factures"]["role"] is None and folders["Reçus & Factures"]["total"] == 1
    assert (await page(client, "Reçus & Factures"))["messages"][0]["subject"] == "invoice"


async def test_errors(client: AsyncClient, mailbox: str) -> None:
    r = await client.get("/api/v1/mail/messages", params={"folder": "Nope"})
    assert (r.status_code, r.json()["error"]["code"]) == (404, "folder_not_found")
    r = await client.get("/api/v1/mail/messages/999", params={"folder": "INBOX"})
    assert (r.status_code, r.json()["error"]["code"]) == (404, "message_not_found")
    r = await client.post("/api/v1/mail/messages/move", json={"folder": "INBOX", "uids": [1], "to": "Nope"})
    assert r.status_code == 404
    r = await client.get("/api/v1/mail/messages", params={"folder": "INBOX\r\nX"})
    assert r.status_code == 422
    r = await client.post("/api/v1/mail/messages/flags", json={"folder": "INBOX", "uids": []})
    assert r.status_code == 422


async def test_writes_need_csrf_and_reads_need_auth(client: AsyncClient, mailbox: str) -> None:
    csrf = client.headers.pop("X-CSRF-Token")
    r = await client.post("/api/v1/mail/messages/flags", json={"folder": "INBOX", "uids": [1], "seen": True})
    assert r.json()["error"]["code"] == "csrf_failed"
    client.headers["X-CSRF-Token"] = csrf
    client.cookies.clear()
    assert (await client.get("/api/v1/mail/folders")).status_code == 401


async def test_mailbox_not_ready(client: AsyncClient, outbox: FakeOutbox) -> None:
    await create_user(client, outbox)
    await login(client)
    r = await client.get("/api/v1/mail/folders")
    assert (r.status_code, r.json()["error"]["code"]) == (409, "mailbox_not_ready")


async def test_pool_reuses_and_recovers_from_dead_connections(client: AsyncClient, mailbox: str) -> None:
    pool = get_imap_pool()
    await client.get("/api/v1/mail/folders")
    [(_, conn)] = pool._idle[mailbox]
    conn.sock.shutdown(socket.SHUT_RDWR)  # e.g. Dovecot restarted while the connection sat idle
    r = await client.get("/api/v1/mail/folders")
    assert r.status_code == 200
    [(_, fresh)] = pool._idle[mailbox]
    assert fresh is not conn


async def test_mailbox_is_derived_from_session_only(client: AsyncClient, mailbox: str, outbox: FakeOutbox) -> None:
    append(mailbox, "INBOX", make("private"))
    async with SessionLocal() as db:  # a second, ready user
        other = await create_user(client, outbox, username="mallory", recovery_email="m@example.org")
        user = (await db.execute(select(User).where(User.username == "mallory"))).scalar_one()
        user.mailbox_status = MailboxStatus.READY
        await db.commit()
    client.headers["X-CSRF-Token"] = await login(client, identifier="mallory", password=other["password"])
    r = await client.get("/api/v1/mail/messages", params={"folder": "INBOX"})
    # mallory has no mailbox in Dovecot: the API must fail rather than read anyone else's
    assert r.status_code == 503


def test_expand_uid_set_reads_ranges_and_lists() -> None:
    from app.services.mail import _expand_uid_set  # noqa: PLC0415

    assert _expand_uid_set("5:7,9") == [5, 6, 7, 9]
    assert _expand_uid_set("9:7") == [7, 8, 9]  # servers may send ranges high-to-low
