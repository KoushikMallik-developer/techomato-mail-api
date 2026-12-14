"""Composing and sending. The SMTP leg goes to Mailpit (it catches everything; nothing leaves the machine);
drafts, Sent copies, folders and search run against the real Dovecot 2.3.21 test instance."""

import asyncio
import smtplib
import uuid
from datetime import timedelta

import httpx
import pytest
import redis.asyncio as redis_async
from httpx import AsyncClient
from sqlalchemy import update

from app.core.config import get_settings
from app.core.errors import AppError
from app.db.base import utcnow
from app.db.session import SessionLocal
from app.imap.message import _INLINE_BUDGET
from app.models import OutgoingMessage, User
from app.schemas.compose import ComposeIn
from app.services import mail as imap_ops
from app.services.compose import ComposeService, pasted_images
from app.worker.tasks import LOST_SEND_AFTER, _file_sent_copy, _lost_send_ids, _submit, _unsure_sends, _with_db
from tests.conftest import FakeJobs
from tests.test_mail import append, make, page

MAILPIT = "http://mailpit:8025/api/v1"


async def run_worker(message_id: str) -> str:
    """What the Celery worker does once the undo window has passed."""
    status = await _with_db(lambda db: _submit(db, uuid.UUID(message_id), False))
    if status == "accepted":
        await _with_db(lambda db: _file_sent_copy(db, uuid.UUID(message_id)))
    return status


async def mailpit(path: str, **params) -> dict:  # noqa: ANN003
    async with httpx.AsyncClient() as c:
        r = await c.get(f"{MAILPIT}{path}", params=params)
    r.raise_for_status()
    return r.json() if "json" in r.headers.get("content-type", "") else {"text": r.text}


async def mailpit_find(subject: str) -> list[dict]:
    return (await mailpit("/search", query=f'subject:"{subject}"'))["messages"]


async def send(client: AsyncClient, **body) -> httpx.Response:  # noqa: ANN003
    body = {"to": [{"name": "Bob", "email": "bob@example.org"}], "subject": "Hi", "html": "<p>Hello</p>"} | body
    return await client.post("/api/v1/mail/send", json=body)


async def set_user(email: str, **values) -> None:  # noqa: ANN003
    async with SessionLocal() as db:
        await db.execute(update(User).where(User.email == email).values(**values))
        await db.commit()


# ---------- sending ----------

async def test_send_goes_through_smtp_and_files_sent_copy(client: AsyncClient, mailbox: str, jobs: FakeJobs,
                                                          monkeypatch: pytest.MonkeyPatch) -> None:
    logins: list[str] = []
    real_login = smtplib.SMTP.login

    def spy(smtp: smtplib.SMTP, user: str, pw: str, **kw):  # noqa: ANN003, ANN202
        logins.append(user)
        return real_login(smtp, user, pw, **kw)

    monkeypatch.setattr(smtplib.SMTP, "login", spy)
    subject = f"Delivery {uuid.uuid4().hex[:8]}"
    r = await send(client, subject=subject, cc=[{"email": "carol@example.org"}],
                   bcc=[{"name": "Secret", "email": "dave@example.org"}],
                   html='<p>Hi <b>Bob</b><script>alert(1)</script></p>')
    assert r.status_code == 202, r.text
    out = r.json()
    assert out["status"] == "queued"
    assert ("submit", out["id"]) in jobs.calls
    assert sorted(out["recipients"]) == ["bob@example.org", "carol@example.org", "dave@example.org"]

    async with SessionLocal() as db:  # exactly what goes to Postfix (Mailpit adds its own Bcc header for display)
        submitted = (await db.get(OutgoingMessage, uuid.UUID(out["id"]))).raw
    head = submitted.split(b"\r\n\r\n", 1)[0].lower()
    assert b"bcc:" not in head and b"dave@" not in head  # recipients never see the Bcc list
    assert await run_worker(out["id"]) == "accepted"
    assert logins == [f"{mailbox}*email-master"]  # 587 authenticates the sender via Dovecot's master user

    [delivered] = await mailpit_find(subject)
    assert delivered["From"]["Address"] == mailbox
    assert {a["Address"] for a in delivered["Bcc"]} == {"dave@example.org"}  # envelope only
    raw = (await mailpit(f"/message/{delivered['ID']}/raw"))["text"]
    assert "<script>" not in raw and "<b>Bob</b>" in raw

    sent = await page(client, "Sent")
    assert [m["subject"] for m in sent["messages"]] == [subject]
    detail = (await client.get(f"/api/v1/mail/messages/{sent['messages'][0]['uid']}",
                               params={"folder": "Sent"})).json()
    assert [a["email"] for a in detail["bcc"]] == ["dave@example.org"]  # the sender's own copy keeps it
    assert detail["seen"] is True

    r = await client.get(f"/api/v1/mail/outbox/{out['id']}")
    assert r.json()["status"] == "accepted" and r.json()["sent_at"]


async def test_a_pasted_picture_is_sent_inline_and_shows_again(client: AsyncClient, mailbox: str) -> None:
    pixel = ("data:image/png;base64,iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwC"
             "AAAAC0lEQVR42mNk+A8AAQUBAScY42YAAAAASUVORK5CYII=")
    r = await send(client, subject="Picture", html=f'<p>Look</p><img src="{pixel}">')
    assert r.status_code == 202, r.text
    async with SessionLocal() as db:
        raw = (await db.get(OutgoingMessage, uuid.UUID(r.json()["id"]))).raw
    assert b"multipart/related" in raw and b"Content-ID:" in raw and b'src="data:' not in raw
    await run_worker(r.json()["id"])
    [sent] = (await page(client, "Sent"))["messages"]
    detail = (await client.get(f"/api/v1/mail/messages/{sent['uid']}", params={"folder": "Sent"})).json()
    assert pixel in detail["html"] and detail["attachments"] == []
    r = await send(client, html='<img src="data:image/png;base64,AAAA">' * 101)  # one logo, many times
    async with SessionLocal() as db:
        raw = (await db.get(OutgoingMessage, uuid.UUID(r.json()["id"]))).raw
    assert raw.count(b"Content-ID:") == 1
    distinct = "".join(f'<img src="data:image/png;base64,{n:04}">' for n in range(101))
    used = (await client.get("/api/v1/mail/limits")).json()["sent_today"]
    r = await send(client, html=distinct, to=[{"name": "", "email": "eve@gmail.com"}])
    assert r.json()["error"]["code"] == "too_many_pictures", r.text
    assert (await client.get("/api/v1/mail/limits")).json()["sent_today"] == used  # refused: not counted


def test_pictures_that_save_load_again_and_can_be_quoted() -> None:
    longest = next(m.max_length for m in ComposeIn.model_fields["html"].metadata if hasattr(m, "max_length"))
    assert longest > _INLINE_BUDGET * 4 // 3  # a reply quoting everything the reader showed fits
    over_half = "A" * (_INLINE_BUDGET * 2 // 3 + 4)
    with pytest.raises(AppError) as refused:  # the reader would not load both, so neither is saved
        pasted_images(f'<img src="data:image/png;base64,{over_half}">' * 2, "example.org")
    assert refused.value.code == "pictures_too_large"


async def test_from_cannot_be_chosen_by_the_client(client: AsyncClient, mailbox: str) -> None:
    r = await send(client, **{"from": [{"email": "ceo@techomato.com"}]})
    assert r.status_code == 422


async def test_header_injection_is_rejected(client: AsyncClient, mailbox: str) -> None:
    r = await send(client, subject="Hi\r\nBcc: victim@example.org")
    assert r.status_code == 422
    r = await send(client, to=[{"name": "x\r\nBcc: a@b.c", "email": "bob@example.org"}])
    assert r.status_code == 422


async def test_undo_send(client: AsyncClient, mailbox: str) -> None:
    subject = f"Undo {uuid.uuid4().hex[:8]}"
    out = (await send(client, subject=subject)).json()
    assert (await client.get("/api/v1/mail/limits")).json()["sent_today"] == 1
    r = await client.post(f"/api/v1/mail/outbox/{out['id']}/cancel")
    assert r.status_code == 200 and r.json()["status"] == "cancelled"
    assert (await client.get("/api/v1/mail/limits")).json()["sent_today"] == 0  # refunded
    assert await run_worker(out["id"]) == "cancelled"
    assert await mailpit_find(subject) == []
    r = await client.post(f"/api/v1/mail/outbox/{out['id']}/cancel")
    assert r.status_code == 409


async def test_too_late_to_undo(client: AsyncClient, mailbox: str) -> None:
    out = (await send(client, subject=f"Late {uuid.uuid4().hex[:8]}")).json()
    await run_worker(out["id"])
    r = await client.post(f"/api/v1/mail/outbox/{out['id']}/cancel")
    assert r.status_code == 409 and r.json()["error"]["code"] == "already_sent"


async def test_unknown_outgoing_is_404(client: AsyncClient, mailbox: str) -> None:
    assert (await client.get(f"/api/v1/mail/outbox/{uuid.uuid4()}")).status_code == 404


async def test_daily_limit(client: AsyncClient, mailbox: str) -> None:
    await set_user(mailbox, daily_send_limit=2)
    assert (await send(client, to=[{"email": "a@example.org"}])).status_code == 202
    r = await send(client, to=[{"email": "b@example.org"}, {"email": "c@example.org"}])
    assert r.status_code == 429 and r.json()["error"]["code"] == "daily_limit"
    assert (await client.get("/api/v1/mail/limits")).json()["sent_today"] == 1  # the refused send isn't counted


async def test_a_limit_of_zero_blocks_outside_mail(client: AsyncClient, mailbox: str) -> None:
    await set_user(mailbox, daily_send_limit=0)
    assert (await client.get("/api/v1/mail/limits")).json()["daily_limit"] == 0
    r = await send(client, to=[{"email": "a@example.org"}])
    assert r.status_code == 429 and r.json()["error"]["code"] == "daily_limit"


async def test_a_failed_send_gives_back_its_quota(client: AsyncClient, mailbox: str,
                                                  monkeypatch: pytest.MonkeyPatch) -> None:
    def refuse(*_a: object) -> None:
        raise smtplib.SMTPRecipientsRefused({"a@example.org": (550, b"no")})

    monkeypatch.setattr("app.worker.tasks._smtp_submit", refuse)
    out = (await send(client, to=[{"email": "a@example.org"}, {"email": "b@example.org"}])).json()
    assert (await client.get("/api/v1/mail/limits")).json()["sent_today"] == 2
    assert await run_worker(out["id"]) == "failed"
    assert (await client.get("/api/v1/mail/limits")).json()["sent_today"] == 0


async def test_a_send_the_worker_died_in_is_failed_not_repeated(client: AsyncClient, mailbox: str) -> None:
    out = (await send(client, to=[{"email": "a@example.org"}])).json()
    old = utcnow() - LOST_SEND_AFTER - timedelta(minutes=1)
    async with SessionLocal() as db:
        row = await db.get(OutgoingMessage, uuid.UUID(out["id"]))
        row.send_after, row.meta = old, {**row.meta, "submitting": True}
        await db.commit()
    assert [str(r.id) for r in await _with_db(_unsure_sends)] == [out["id"]]
    assert out["id"] not in await _with_db(_lost_send_ids)
    assert (await client.get(f"/api/v1/mail/outbox/{out['id']}")).json()["status"] == "failed"


async def test_undo_is_refused_while_the_worker_is_sending(client: AsyncClient, mailbox: str) -> None:
    out = (await send(client, to=[{"email": "a@example.org"}])).json()
    async with SessionLocal() as db:
        row = await db.get(OutgoingMessage, uuid.UUID(out["id"]))
        row.meta = {**row.meta, "submitting": True}
        await db.commit()
    r = await client.post(f"/api/v1/mail/outbox/{out['id']}/cancel")
    assert r.status_code == 409 and r.json()["error"]["code"] == "already_sent"


async def test_a_second_worker_does_not_send_the_same_message(client: AsyncClient, mailbox: str) -> None:
    out = (await send(client, to=[{"email": "a@example.org"}])).json()
    r = redis_async.Redis.from_url(get_settings().redis_url)
    await r.set(f"sendlock:{out['id']}", 1, ex=60)  # another worker is in the middle of it
    assert await run_worker(out["id"]) == "busy"
    await r.delete(f"sendlock:{out['id']}")
    await r.aclose()
    assert await run_worker(out["id"]) == "accepted"


async def test_mail_to_our_own_domain_is_unlimited(client: AsyncClient, mailbox: str) -> None:
    await set_user(mailbox, daily_send_limit=1)
    inside = [{"email": f"colleague{i}@techomato.com"} for i in range(5)]
    assert (await send(client, to=inside)).status_code == 202
    assert (await client.get("/api/v1/mail/limits")).json()["sent_today"] == 0
    # A mixed message counts only the outside address, and an uppercase domain is still ours.
    out = await send(client, to=[{"email": "Boss@TECHOMATO.COM"}, {"email": "a@example.org"}])
    assert out.status_code == 202
    assert (await client.get("/api/v1/mail/limits")).json()["sent_today"] == 1
    r = await send(client, to=[{"email": "b@example.org"}])
    assert r.status_code == 429 and r.json()["error"]["code"] == "daily_limit"
    assert (await send(client, to=inside)).status_code == 202  # still fine once the outside limit is used up
    # Undoing the mixed message gives back only what it counted.
    assert (await client.post(f"/api/v1/mail/outbox/{out.json()['id']}/cancel")).status_code == 200
    assert (await client.get("/api/v1/mail/limits")).json()["sent_today"] == 0


async def test_an_alias_counts_because_it_may_forward_outside(client: AsyncClient, mailbox: str) -> None:
    await set_user(mailbox, daily_send_limit=1)  # hello@techomato.com is an alias in the test mail server
    assert (await send(client, to=[{"email": "hello@techomato.com"}])).status_code == 202
    assert (await client.get("/api/v1/mail/limits")).json()["sent_today"] == 1
    r = await send(client, to=[{"email": "Hello@Techomato.com"}])
    assert r.status_code == 429 and r.json()["error"]["code"] == "daily_limit"


async def test_recipient_rules(client: AsyncClient, mailbox: str) -> None:
    r = await send(client, to=[])
    assert r.status_code == 400 and r.json()["error"]["code"] == "no_recipients"
    many = [{"email": f"u{i}@example.org"} for i in range(51)]
    r = await send(client, to=many)
    assert r.json()["error"]["code"] == "too_many_recipients"


async def test_sending_disabled(client: AsyncClient, mailbox: str) -> None:
    await set_user(mailbox, sending_disabled=True)
    r = await send(client)
    assert r.status_code == 403 and r.json()["error"]["code"] == "sending_disabled"


async def test_sending_disabled_during_undo_window_stops_queued_mail(client: AsyncClient, mailbox: str) -> None:
    subject = f"Blocked {uuid.uuid4().hex[:8]}"
    out = (await send(client, subject=subject)).json()
    await set_user(mailbox, sending_disabled=True)
    assert await run_worker(out["id"]) == "failed"
    assert await mailpit_find(subject) == []


async def test_lost_sends_are_found_only_after_the_retry_chain(client: AsyncClient, mailbox: str) -> None:
    fresh = (await send(client)).json()["id"]
    lost = (await send(client)).json()["id"]
    async with SessionLocal() as db:
        await db.execute(update(OutgoingMessage).where(OutgoingMessage.id == uuid.UUID(lost))
                         .values(send_after=utcnow() - LOST_SEND_AFTER - timedelta(minutes=1)))
        await db.commit()
    ids = await _with_db(_lost_send_ids)
    assert lost in ids and fresh not in ids
    # Still queued (its new retry chain is running), but the next sweep must not start another one.
    assert lost not in await _with_db(_lost_send_ids)


async def test_reply_marks_original_answered(client: AsyncClient, mailbox: str) -> None:
    append(mailbox, "INBOX", make(subject="Question"))
    original = (await page(client))["messages"][0]
    subject = f"Re: Question {uuid.uuid4().hex[:6]}"
    out = (await send(client, subject=subject, in_reply_to="<q@example.org>",
                      reply_ref={"folder": "INBOX", "uid": original["uid"]})).json()
    await run_worker(out["id"])
    assert (await page(client))["messages"][0]["answered"] is True
    [delivered] = await mailpit_find(subject)
    headers = await mailpit(f"/message/{delivered['ID']}/headers")
    assert headers["In-Reply-To"] == ["<q@example.org>"]


# ---------- attachments ----------

async def test_upload_and_send_attachment(client: AsyncClient, mailbox: str) -> None:
    r = await client.post("/api/v1/mail/attachments", params={"filename": "report.pdf"}, content=b"%PDF-1.4 data",
                          headers={"Content-Type": "application/pdf"})
    assert r.status_code == 201, r.text
    upload = r.json()
    assert upload["size"] == 13 and upload["content_type"] == "application/pdf"
    subject = f"Attached {uuid.uuid4().hex[:8]}"
    out = (await send(client, subject=subject, uploads=[upload["id"]])).json()
    await run_worker(out["id"])
    [delivered] = await mailpit_find(subject)
    detail = await mailpit(f"/message/{delivered['ID']}")
    assert [a["FileName"] for a in detail["Attachments"]] == ["report.pdf"]


async def test_dangerous_attachments_are_blocked(client: AsyncClient, mailbox: str) -> None:
    r = await client.post("/api/v1/mail/attachments", params={"filename": "invoice.pdf.exe"}, content=b"MZ")
    assert r.status_code == 400 and r.json()["error"]["code"] == "attachment_blocked"


async def test_uploads_belong_to_their_owner(client: AsyncClient, mailbox: str) -> None:
    r = await send(client, uploads=[str(uuid.uuid4())])
    assert r.status_code == 404 and r.json()["error"]["code"] == "upload_not_found"


async def test_forward_keeps_original_attachments(client: AsyncClient, mailbox: str) -> None:
    append(mailbox, "INBOX", make(subject="Specs", attachments=(("specs.txt", b"spec", "text/plain"),)))
    uid = (await page(client))["messages"][0]["uid"]
    subject = f"Fwd: Specs {uuid.uuid4().hex[:8]}"
    out = (await send(client, subject=subject,
                      forward_attachments=[{"folder": "INBOX", "uid": uid, "index": 0}])).json()
    await run_worker(out["id"])
    [delivered] = await mailpit_find(subject)
    detail = await mailpit(f"/message/{delivered['ID']}")
    assert [a["FileName"] for a in detail["Attachments"]] == ["specs.txt"]


async def test_attachments_of_one_message_are_fetched_once_in_order(client: AsyncClient, mailbox: str,
                                                                     monkeypatch: pytest.MonkeyPatch) -> None:
    files = tuple((f"f{i}.txt", f"body {i}".encode(), "text/plain") for i in range(3))
    append(mailbox, "INBOX", make(subject="Three", attachments=files))
    uid = (await page(client))["messages"][0]["uid"]
    real, fetches = imap_ops._fetch_raw, []

    def counting(*args, **kwargs):  # noqa: ANN002,ANN003,ANN202
        fetches.append(args[1])
        return real(*args, **kwargs)
    monkeypatch.setattr(imap_ops, "_fetch_raw", counting)
    subject = f"Fwd: Three {uuid.uuid4().hex[:8]}"
    out = (await send(client, subject=subject, forward_attachments=[
        {"folder": "INBOX", "uid": uid, "index": i} for i in (2, 0, 1)])).json()
    assert fetches == [uid]
    await run_worker(out["id"])
    detail = await mailpit(f"/message/{(await mailpit_find(subject))[0]['ID']}")
    assert [a["FileName"] for a in detail["Attachments"]] == ["f2.txt", "f0.txt", "f1.txt"]


async def test_uploads_are_processed_two_at_a_time(client: AsyncClient, mailbox: str,
                                                   monkeypatch: pytest.MonkeyPatch) -> None:
    from app.api.v1 import compose as compose_api  # noqa: PLC0415
    monkeypatch.setattr(compose_api, "UPLOAD_SLOTS", asyncio.Semaphore(2))  # bound to this test's event loop
    active = peak = 0
    real = ComposeService.upload

    async def tracked(self, *args):  # noqa: ANN001,ANN002,ANN202
        nonlocal active, peak
        active += 1
        peak = max(peak, active)
        try:
            await asyncio.sleep(0.05)
            return await real(self, *args)
        finally:
            active -= 1
    monkeypatch.setattr(ComposeService, "upload", tracked)
    results = await asyncio.gather(*(client.post("/api/v1/mail/attachments", params={"filename": f"{i}.txt"},
                                                 content=b"x", headers={"Content-Type": "text/plain"})
                                     for i in range(5)))
    assert [r.status_code for r in results] == [201] * 5 and peak == 2


# ---------- drafts ----------

async def test_drafts_save_replace_and_discard(client: AsyncClient, mailbox: str) -> None:
    r = await client.post("/api/v1/mail/drafts", json={"subject": "Plan", "html": "<p>v1</p>",
                                                       "bcc": [{"email": "boss@example.org"}]})
    assert r.status_code == 200, r.text
    first = r.json()
    assert first["folder"] == "Drafts" and first["uid"]
    r = await client.post("/api/v1/mail/drafts", json={"subject": "Plan", "html": "<p>v2</p>",
                                                       "bcc": [{"email": "boss@example.org"}], "draft_ref": first})
    second = r.json()
    drafts = (await page(client, "Drafts"))["messages"]
    assert [m["uid"] for m in drafts] == [second["uid"]]  # v1 replaced, not duplicated
    detail = (await client.get(f"/api/v1/mail/messages/{second['uid']}", params={"folder": "Drafts"})).json()
    assert "v2" in detail["html"] and [a["email"] for a in detail["bcc"]] == ["boss@example.org"]

    r = await client.delete(f"/api/v1/mail/drafts/{second['uid']}", params={"folder": "INBOX"})
    assert r.status_code == 409  # only drafts can be discarded this way
    r = await client.delete(f"/api/v1/mail/drafts/{second['uid']}", params={"folder": "Drafts"})
    assert r.status_code == 204
    assert (await page(client, "Drafts"))["messages"] == []


async def test_sending_a_draft_removes_it(client: AsyncClient, mailbox: str) -> None:
    draft = (await client.post("/api/v1/mail/drafts", json={"subject": "Ready", "html": "x"})).json()
    out = (await send(client, subject=f"Ready {uuid.uuid4().hex[:6]}", draft_ref=draft)).json()
    await run_worker(out["id"])
    assert (await page(client, "Drafts"))["messages"] == []


async def test_failed_draft_cleanup_still_files_sent_once(client: AsyncClient, mailbox: str,
                                                          monkeypatch: pytest.MonkeyPatch) -> None:
    draft = (await client.post("/api/v1/mail/drafts", json={"subject": "Flaky", "html": "x"})).json()
    subject = f"Flaky {uuid.uuid4().hex[:6]}"
    out = (await send(client, subject=subject, draft_ref=draft)).json()

    def broken(*_: object) -> None:
        raise OSError("connection dropped")
    monkeypatch.setattr("app.worker.tasks.imap_ops.expunge", broken)
    await run_worker(out["id"])  # would raise (and Celery would retry, filing Sent again) before the fix
    sent = [m["subject"] for m in (await page(client, "Sent"))["messages"]]
    assert sent.count(subject) == 1


async def test_daily_upload_cap(client: AsyncClient, mailbox: str, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("app.services.compose.UPLOAD_BYTES_PER_DAY", 20)
    up = {"params": {"filename": "a.txt"}, "headers": {"Content-Type": "text/plain"}}
    assert (await client.post("/api/v1/mail/attachments", content=b"x" * 15, **up)).status_code == 201
    r = await client.post("/api/v1/mail/attachments", content=b"x" * 10, **up)
    assert r.status_code == 413 and r.json()["error"]["code"] == "upload_quota"


async def test_search_rejects_control_characters(client: AsyncClient, mailbox: str) -> None:
    assert (await client.get("/api/v1/mail/search", params={"q": "a\x00b"})).status_code == 422


# ---------- search ----------

async def test_search_operators(client: AsyncClient, mailbox: str) -> None:
    append(mailbox, "INBOX", make(subject="Invoice March", sender="Alice <alice@example.org>", text="total due"))
    append(mailbox, "INBOX", make(subject="Lunch", sender="Bob <bob@example.org>", text="pizza"), r"\Seen \Flagged")
    append(mailbox, "Archive", make(subject="Old invoice", sender="Alice <alice@example.org>"), r"\Seen")
    append(mailbox, "Trash", make(subject="Deleted invoice", sender="Alice <alice@example.org>"))

    async def q(query: str) -> list[str]:
        r = await client.get("/api/v1/mail/search", params={"q": query})
        assert r.status_code == 200, r.text
        return sorted(m["subject"] for m in r.json()["messages"])

    assert await q("invoice") == ["Invoice March", "Old invoice"]  # Trash is left out
    assert await q("in:trash invoice") == ["Deleted invoice"]
    assert await q("from:alice is:unread") == ["Invoice March"]
    assert await q("is:starred") == ["Lunch"]
    assert await q("subject:lunch from:bob") == ["Lunch"]
    assert await q('subject:"invoice march"') == ["Invoice March"]
    assert await q("pizza") == ["Lunch"]
    assert await q("nothing-matches-this") == []
    r = await client.get("/api/v1/mail/search", params={"q": "invoice"})
    folders = {m["subject"]: m["folder"] for m in r.json()["messages"]}
    assert folders["Old invoice"] == "Archive"


# ---------- labels ----------

async def test_label_lifecycle(client: AsyncClient, mailbox: str) -> None:
    r = await client.post("/api/v1/mail/folders", json={"name": "Receipts"})
    assert r.status_code == 201, r.text
    assert (await client.post("/api/v1/mail/folders", json={"name": "Receipts"})).status_code == 409
    assert (await client.post("/api/v1/mail/folders", json={"name": "INBOX"})).status_code == 409
    append(mailbox, "Receipts", make(subject="Taxi"))
    r = await client.patch("/api/v1/mail/folders", json={"name": "Receipts", "new_name": "Expenses"})
    assert r.status_code == 204, r.text
    names = [f["name"] for f in (await client.get("/api/v1/mail/folders")).json()["folders"]]
    assert "Expenses" in names and "Receipts" not in names
    assert (await client.patch("/api/v1/mail/folders", json={"name": "Sent", "new_name": "X"})).status_code == 409

    r = await client.delete("/api/v1/mail/folders", params={"name": "Expenses"})
    assert r.status_code == 204, r.text
    # deleting a label never deletes mail: its messages move to Archive
    assert [m["subject"] for m in (await page(client, "Archive"))["messages"]] == ["Taxi"]
    assert (await client.delete("/api/v1/mail/folders", params={"name": "INBOX"})).status_code == 409


async def test_empty_trash_only(client: AsyncClient, mailbox: str) -> None:
    append(mailbox, "Trash", make(subject="a"))
    append(mailbox, "Trash", make(subject="b"))
    r = await client.post("/api/v1/mail/folders/empty", json={"name": "Trash"})
    assert r.status_code == 200 and r.json() == {"deleted": 2}
    assert (await page(client, "Trash"))["total"] == 0
    assert (await client.post("/api/v1/mail/folders/empty", json={"name": "INBOX"})).status_code == 409


# ---------- contacts & profile ----------

async def test_contacts_are_learned_and_editable(client: AsyncClient, mailbox: str) -> None:
    await send(client, to=[{"name": "Bob Builder", "email": "Bob@Example.org"}])
    await send(client, to=[{"email": "bob@example.org"}, {"email": "zoe@example.org"}])
    r = await client.get("/api/v1/contacts", params={"q": "bo"})
    [bob] = r.json()
    assert bob["email"] == "bob@example.org" and bob["name"] == "Bob Builder" and bob["times_used"] == 2
    r = await client.post("/api/v1/contacts", json={"email": "amy@example.org", "name": "Amy"})
    assert r.status_code == 201
    assert len((await client.get("/api/v1/contacts", params={"limit": 50})).json()) == 3
    assert (await client.delete(f"/api/v1/contacts/{r.json()['id']}")).status_code == 204
    assert (await client.delete(f"/api/v1/contacts/{r.json()['id']}")).status_code == 404


async def test_signature_is_sanitised(client: AsyncClient, mailbox: str) -> None:
    r = await client.patch("/api/v1/users/me", json={"signature_html": '<b>Me</b><img src=x onerror="alert(1)">',
                                                      "page_size": 100})
    assert r.status_code == 200, r.text
    profile = r.json()["profile"]
    assert "onerror" not in profile["signature_html"] and "<b>Me</b>" in profile["signature_html"]
    assert profile["page_size"] == 100
    assert (await client.patch("/api/v1/users/me", json={"page_size": 7})).status_code == 422
    assert (await client.patch("/api/v1/users/me", json={"page_size": None})).json()["profile"]["page_size"] == 100


@pytest.mark.parametrize("path", ["/api/v1/mail/send", "/api/v1/mail/drafts"])
async def test_compose_requires_sign_in(client: AsyncClient, path: str) -> None:
    assert (await client.post(path, json={})).status_code == 401


async def test_outgoing_raw_is_dropped_after_filing(client: AsyncClient, mailbox: str) -> None:
    out = (await send(client, subject=f"Cleanup {uuid.uuid4().hex[:6]}")).json()
    await run_worker(out["id"])
    async with SessionLocal() as db:
        row = await db.get(OutgoingMessage, uuid.UUID(out["id"]))
        assert row.raw is None
