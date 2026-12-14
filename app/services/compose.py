"""Composing: drafts, attachments, and queueing sends. The path is always API → Postfix → Brevo; the
actual SMTP submission happens in the worker (app.worker.tasks.submit_message) after the undo window."""

import asyncio
import binascii
import html as htmllib
import mimetypes
import re
import uuid
from datetime import UTC, datetime, timedelta
from email.headerregistry import Address
from email.message import EmailMessage
from email.utils import format_datetime, make_msgid
from typing import Any

import nh3
from redis.asyncio import Redis
from sqlalchemy import func, or_, select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import Settings
from app.core.errors import AppError, Conflict, Forbidden, NotFound, RateLimited
from app.imap.message import _INLINE_BUDGET, sanitize_html
from app.models import Contact, OutgoingMessage, SendStatus, Upload, User
from app.provisioning.directory import MailboxDirectory
from app.schemas.compose import ComposeIn, DraftOut, Recipient
from app.services import mail as imap_ops
from app.services.jobs import JobQueue
from app.services.mail import MailService

# Executables and scripts are refused, as Gmail does.
BLOCKED_EXTENSIONS = {"ade", "adp", "apk", "appx", "bat", "cab", "chm", "cmd", "com", "cpl", "dll", "dmg", "exe", "hta",
                      "ins", "isp", "iso", "jar", "js", "jse", "lib", "lnk", "mde", "msc", "msi", "msix", "msp", "mst",
                      "nsh", "pif", "ps1", "scr", "sct", "shb", "sys", "vb", "vbe", "vbs", "vxd", "wsc", "wsf", "wsh"}
# Uploads sit in Postgres for a day, on the same disk as /var/vmail: cap them per user so one account can't fill it.
UPLOAD_BYTES_PER_DAY = 250 * 1024 * 1024
_CTYPE = re.compile(r"^[a-z0-9][a-z0-9!#$&^_.+-]{0,63}/[a-z0-9][a-z0-9!#$&^_.+-]{0,63}$")


def external_recipients(recipients: list[str], domain: str) -> list[str]:
    """Recipients outside our own domain: only these leave through Brevo, so only these count against the limit."""
    return [r for r in recipients if r.rsplit("@", 1)[-1].lower() != domain.lower()]


def counted_recipients(recipients: list[str], meta: dict[str, Any], domain: str) -> int:
    """What a message used of the daily limit. Messages sent before it was recorded count their outside recipients."""
    return meta.get("counted", len(external_recipients(recipients, domain)))


def quota_key(user_id: uuid.UUID, day: datetime) -> str:
    return f"sendquota:{user_id}:{day.astimezone(UTC):%Y%m%d}"


def html_to_text(html: str) -> str:
    html = re.sub(r"(?i)<br\s*/?>|</(p|div|li|tr|h[1-6]|blockquote)>", "\n", html)
    text = htmllib.unescape(nh3.clean(html, tags=set()))
    return re.sub(r"\n{3,}", "\n\n", text).strip() + "\n"


MAX_PICTURES = 100
_PASTED = re.compile(r'(?<=src=")data:image/(png|jpeg|gif|webp);base64,([A-Za-z0-9+/=]+)(?=")')


def pasted_images(html: str, domain: str) -> tuple[str, dict[str, tuple[str, bytes]]]:
    """Gmail and Outlook don't show data: images: each becomes a cid: reference plus the bytes to attach for it."""
    images: dict[str, tuple[str, bytes]] = {}
    cids: dict[str, str] = {}  # a logo quoted all down a long thread travels once
    total = 0

    def swap(m: re.Match[str]) -> str:
        nonlocal total
        total += len(m.group(2)) * 3 // 4 - m.group(2)[-2:].count("=")  # every copy: the reader loads each
        if total > _INLINE_BUDGET:
            raise AppError(f"A message can show at most {_INLINE_BUDGET >> 20} MB of pictures. "
                           "Attach the rest as files.", code="pictures_too_large")
        if cid := cids.get(m.group(0)):
            return f"cid:{cid}"
        if len(images) == MAX_PICTURES:  # each one is a MIME part and a search of the whole message
            raise AppError(f"A message can show at most {MAX_PICTURES} pictures. Attach the rest as files.",
                           code="too_many_pictures")
        try:
            blob = binascii.a2b_base64(m.group(2))
        except binascii.Error:
            return m.group(0)  # not an image after all: the sanitiser drops it
        cid = cids[m.group(0)] = make_msgid(domain=domain)[1:-1]
        images[cid] = (m.group(1), blob)
        return f"cid:{cid}"

    return _PASTED.sub(swap, html), images


def clean_filename(name: str) -> str:
    name = re.sub(r"[\x00-\x1f\x7f/\\:*?\"<>|]+", "_", name).strip(" .")
    return name[:200] or "attachment"


def check_attachment(filename: str) -> None:
    ext = filename.rsplit(".", 1)[-1].lower() if "." in filename else ""
    if ext in BLOCKED_EXTENSIONS:
        raise AppError(f"“{filename}” was blocked because its file type could be a security risk.",
                       code="attachment_blocked")


def _addresses(people: list[Recipient]) -> list[Address]:
    return [Address(display_name=p.name, addr_spec=p.email) for p in people]


class ComposeService:
    def __init__(self, db: AsyncSession, redis: Redis, settings: Settings, jobs: JobQueue, mail: MailService,
                 user: User, directory: MailboxDirectory | None = None) -> None:
        self.db, self.redis, self.settings, self.jobs, self.mail, self.user = db, redis, settings, jobs, mail, user
        self.directory = directory

    # ---------- attachments ----------

    async def upload(self, filename: str, content_type: str, data: bytes) -> Upload:
        filename = clean_filename(filename)
        check_attachment(filename)
        if len(data) > self.settings.max_message_size_mb * 1024 * 1024:
            raise AppError(f"Attachments can be up to {self.settings.max_message_size_mb} MB.", code="too_large",
                           status_code=413)
        recent = await self.db.scalar(select(func.coalesce(func.sum(Upload.size), 0)).where(
            Upload.user_id == self.user.id, Upload.created_at > datetime.now(UTC) - timedelta(days=1)))
        if recent + len(data) > UPLOAD_BYTES_PER_DAY:
            raise AppError("You've uploaded too much today. Try again tomorrow.", code="upload_quota",
                           status_code=413)
        content_type = content_type.split(";")[0].strip().lower()
        if not _CTYPE.match(content_type):
            content_type = mimetypes.guess_type(filename)[0] or "application/octet-stream"
        upload = Upload(user_id=self.user.id, filename=filename, content_type=content_type, size=len(data), data=data)
        self.db.add(upload)
        await self.db.commit()
        return upload

    async def _attachments(self, data: ComposeIn) -> list[tuple[str, str, bytes]]:
        out = []
        if data.uploads:
            rows = (await self.db.execute(select(Upload).where(Upload.id.in_(data.uploads),
                                                               Upload.user_id == self.user.id))).scalars().all()
            by_id = {u.id: u for u in rows}
            for upload_id in data.uploads:
                if upload_id not in by_id:
                    raise NotFound("An attachment is no longer available. Please attach it again.",
                                   code="upload_not_found")
                u = by_id[upload_id]
                out.append((u.filename, u.content_type, u.data))
        # A re-saved draft refers to its own parts: fetch each message once, not once per attachment.
        wanted: dict[tuple[str, int], list[int]] = {}
        for ref in data.forward_attachments:
            wanted.setdefault((ref.folder, ref.uid), []).append(ref.index)
        parts = {}
        for (folder, uid), indexes in wanted.items():
            found = await self.mail.run(imap_ops.get_attachments, folder, uid, indexes)
            parts.update({(folder, uid, i): f for i, f in zip(indexes, found, strict=True)})
        for ref in data.forward_attachments:
            filename, blob = parts[(ref.folder, ref.uid, ref.index)]
            out.append((filename, mimetypes.guess_type(filename)[0] or "application/octet-stream", blob))
        if sum(len(b) for _, _, b in out) > self.settings.max_message_size_mb * 1024 * 1024:
            raise AppError(f"Messages can be up to {self.settings.max_message_size_mb} MB.", code="too_large",
                           status_code=413)
        return out

    # ---------- MIME ----------

    def build(self, data: ComposeIn, attachments: list[tuple[str, str, bytes]], *, include_bcc: bool) -> EmailMessage:
        msg = EmailMessage()
        name = self.user.profile.display_name or self.user.full_name
        # From is always the signed-in user's own mailbox: never taken from the request.
        msg["From"] = Address(display_name=name, addr_spec=self.user.email)
        if data.to:
            msg["To"] = _addresses(data.to)
        if data.cc:
            msg["Cc"] = _addresses(data.cc)
        if include_bcc and data.bcc:
            msg["Bcc"] = _addresses(data.bcc)
        msg["Subject"] = data.subject
        msg["Date"] = format_datetime(datetime.now(UTC))
        msg["Message-ID"] = make_msgid(domain=self.settings.mail_domain)
        if data.in_reply_to:
            msg["In-Reply-To"] = data.in_reply_to
            msg["References"] = f"{data.references or ''} {data.in_reply_to}".strip()
        msg["User-Agent"] = "Techomato Email"
        html, images = pasted_images(data.html, self.settings.mail_domain)
        body = sanitize_html(html)
        msg.set_content(html_to_text(body))
        msg.add_alternative(f"<!doctype html><html><body>{body}</body></html>", subtype="html")
        page = msg.get_payload()[1]
        for cid, (subtype, blob) in images.items():
            if f"cid:{cid}" in body:
                page.add_related(blob, maintype="image", subtype=subtype, cid=f"<{cid}>", disposition="inline")
        for filename, ctype, blob in attachments:
            maintype, _, subtype = ctype.partition("/")
            msg.add_attachment(blob, maintype=maintype, subtype=subtype or "octet-stream", filename=filename)
        return msg

    # ---------- drafts ----------

    async def save_draft(self, data: ComposeIn) -> DraftOut:
        attachments = await self._attachments(data)
        # In a thread: encoding big pictures and files would otherwise stall everyone else's requests.
        raw = await asyncio.to_thread(lambda: self.build(data, attachments, include_bcc=True).as_bytes())

        def op(conn: Any) -> DraftOut:
            drafts = imap_ops.role_folder(conn, "drafts") or "Drafts"
            uid = imap_ops.append(conn, drafts, raw, "\\Draft \\Seen")
            if data.draft_ref and data.draft_ref.folder == drafts:
                imap_ops.expunge(conn, drafts, [data.draft_ref.uid])
            return DraftOut(folder=drafts, uid=uid)
        return await self.mail.run(op)

    async def discard_draft(self, folder: str, uid: int) -> None:
        def op(conn: Any) -> None:
            if folder != imap_ops.role_folder(conn, "drafts"):
                raise Conflict("Only drafts can be discarded.", code="not_a_draft")
            imap_ops.expunge(conn, folder, [uid])
        await self.mail.run(op)

    # ---------- sending ----------

    def _quota_key(self) -> str:
        return quota_key(self.user.id, datetime.now(UTC))

    async def sent_today(self) -> int:
        return int(await self.redis.get(self._quota_key()) or 0)

    async def _outside(self, recipients: list[str]) -> int:
        """How many recipients leave through Brevo: other domains, and our own aliases (they may forward anywhere)."""
        outside = external_recipients(recipients, self.settings.mail_domain)
        ours = [r for r in recipients if r not in outside]
        forwarding = await self.directory.aliases(ours) if self.directory and ours else set()
        return len(outside) + len(forwarding)

    async def send(self, data: ComposeIn) -> OutgoingMessage:
        if self.user.sending_disabled:
            raise Forbidden("Sending is disabled for this account. Please contact support.", code="sending_disabled")
        recipients = list(dict.fromkeys(r.email.lower() for r in [*data.to, *data.cc, *data.bcc]))
        if not recipients:
            raise AppError("Please specify at least one recipient.", code="no_recipients")
        if len(recipients) > self.settings.max_recipients:
            raise AppError(f"A message can have at most {self.settings.max_recipients} recipients.",
                           code="too_many_recipients")
        attachments = await self._attachments(data)
        # Built before counting, so a refused message doesn't use up the daily limit.
        # Bcc never goes into the delivered headers
        msg = await asyncio.to_thread(self.build, data, attachments, include_bcc=False)
        raw = await asyncio.to_thread(msg.as_bytes)
        outside = await self._outside(recipients)
        if outside:  # mail to our own mailboxes never counts, so it is unlimited
            custom = self.user.daily_send_limit  # 0 is a real limit: it blocks outside mail
            limit = self.settings.daily_send_limit if custom is None else custom
            key = self._quota_key()
            used = await self.redis.incrby(key, outside)
            await self.redis.expire(key, 2 * 86400)
            if used > limit:
                await self.redis.decrby(key, outside)
                raise RateLimited(f"You've reached today's limit of {limit} recipients at other domains. "
                                  f"Mail to colleagues' mailboxes is unlimited. Try again tomorrow.",
                                  code="daily_limit")
        row = OutgoingMessage(
            user_id=self.user.id, status=SendStatus.QUEUED, raw=raw, sender=self.user.email,
            recipients=recipients, subject=data.subject[:255], message_id=msg["Message-ID"],
            send_after=datetime.now(UTC) + timedelta(seconds=self.settings.undo_send_seconds),
            meta={"counted": outside, "bcc": [r.email for r in data.bcc],
                  "reply_ref": data.reply_ref.model_dump() if data.reply_ref else None,
                  "draft_ref": data.draft_ref.model_dump() if data.draft_ref else None,
                  "uploads": [str(u) for u in data.uploads]})
        self.db.add(row)
        await self._remember_contacts([*data.to, *data.cc, *data.bcc])
        await self.db.commit()
        self.jobs.submit_message(row.id, self.settings.undo_send_seconds)
        return row

    async def get(self, message_id: uuid.UUID, *, lock: bool = False) -> OutgoingMessage:
        row = await self.db.get(OutgoingMessage, message_id, with_for_update=lock)
        if not row or row.user_id != self.user.id:
            raise NotFound("Message not found.")
        return row

    async def cancel(self, message_id: uuid.UUID) -> OutgoingMessage:
        row = await self.get(message_id, lock=True)  # waits if the worker is submitting it right now
        if row.status != SendStatus.QUEUED:
            raise Conflict("It's too late to undo: the message was already sent.", code="already_sent")
        if row.meta.get("submitting"):  # the worker is handing it to the mail server right now
            raise Conflict("It's too late to undo: the message is being sent.", code="already_sent")
        row.status, row.raw = SendStatus.CANCELLED, None
        await self.db.commit()
        if counted := counted_recipients(row.recipients, row.meta, self.settings.mail_domain):
            await self.redis.decrby(quota_key(row.user_id, row.created_at), counted)  # the day it was counted on
        return row

    async def recent(self, limit: int) -> list[OutgoingMessage]:
        q = select(OutgoingMessage).where(OutgoingMessage.user_id == self.user.id)
        return list((await self.db.execute(q.order_by(OutgoingMessage.created_at.desc()).limit(limit))).scalars())

    # ---------- contacts ----------

    async def _remember_contacts(self, people: list[Recipient]) -> None:
        now = datetime.now(UTC)
        for p in {p.email.lower(): p for p in people}.values():
            stmt = insert(Contact).values(id=uuid.uuid4(), user_id=self.user.id, email=p.email.lower(), name=p.name,
                                          times_used=1, last_used_at=now)
            await self.db.execute(stmt.on_conflict_do_update(
                index_elements=["user_id", "email"],
                set_={"times_used": Contact.times_used + 1, "last_used_at": now,
                      "name": func.coalesce(func.nullif(stmt.excluded.name, ""), Contact.name)}))


async def suggest_contacts(db: AsyncSession, user_id: uuid.UUID, q: str, limit: int) -> list[Contact]:
    like = f"%{q.lower().replace('%', '').replace('_', '')}%"
    stmt = select(Contact).where(Contact.user_id == user_id, or_(Contact.email.like(like),
                                                                 func.lower(Contact.name).like(like)))
    return list((await db.execute(stmt.order_by(Contact.times_used.desc(), Contact.email).limit(limit))).scalars())
