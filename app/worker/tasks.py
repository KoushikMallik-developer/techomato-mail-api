"""Background tasks. Every task is safe to retry."""

import asyncio
import imaplib
import logging
import smtplib
import ssl
import uuid
from collections.abc import Awaitable, Callable
from datetime import timedelta
from typing import Any

import redis
from redis.asyncio import Redis as AsyncRedis
from sqlalchemy import delete, or_, select, update
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from sqlalchemy.pool import NullPool

from app.core.config import get_settings
from app.db.base import utcnow
from app.mail.system_mail import send_system_mail
from app.mail.templates import SENDER_NAME, TEMPLATES, render
from app.models import (
    ActionToken,
    AuditLog,
    MailboxStatus,
    MailRule,
    OutgoingMessage,
    RuleCursor,
    SendStatus,
    Upload,
    User,
    UserSession,
    UserStatus,
)
from app.provisioning.directory import MailboxDirectory, create_mailbox_engine
from app.provisioning.imap import ImapMailboxPreparer, master_login
from app.provisioning.service import ProvisioningService
from app.realtime import publish
from app.services import mail as imap_ops
from app.services import rules as rules_service
from app.services.compose import counted_recipients, quota_key
from app.worker.celery_app import celery_app

log = logging.getLogger(__name__)


@celery_app.task(bind=True, autoretry_for=(smtplib.SMTPException, OSError), retry_backoff=30,
                 retry_backoff_max=900, max_retries=6)
def send_system_email(self: Any, template: str, to: str, context: dict[str, Any]) -> str | None:
    # acks_late may redeliver a task that already sent; a marker per task id prevents a duplicate email.
    r = redis.Redis.from_url(get_settings().redis_url)
    marker = f"email-sent:{self.request.id}"
    if r.exists(marker):
        return None
    if template not in TEMPLATES:  # queued before a deploy that removed this email type
        log.warning("dropped system email of unknown template", extra={"template": template})
        return None
    subject, text, html = render(template, context)
    message_id = send_system_mail(to, subject, text, html, from_name=SENDER_NAME, reply_to=context.get("reply_to"))
    r.set(marker, message_id, ex=7 * 86400)
    log.info("system email queued", extra={"template": template, "message_id": message_id})
    return message_id


async def _purge() -> None:
    engine = create_async_engine(get_settings().database_url, poolclass=NullPool)
    cutoff = utcnow() - timedelta(days=7)
    async with engine.begin() as conn:
        await conn.execute(delete(ActionToken).where(ActionToken.expires_at < cutoff))
        # refresh tokens cascade with their session
        await conn.execute(delete(UserSession).where(
            or_(UserSession.expires_at < cutoff, UserSession.revoked_at < cutoff)))
        await conn.execute(delete(Upload).where(Upload.created_at < utcnow() - timedelta(days=1)))
        # Failed sign-ins are the only audit rows an outsider can add without limit; the admin trail is kept.
        await conn.execute(delete(AuditLog).where(AuditLog.action == "login.failed",
                                                  AuditLog.created_at < utcnow() - timedelta(days=90)))
        await conn.execute(delete(OutgoingMessage).where(OutgoingMessage.created_at < utcnow() - timedelta(days=30)))
    await engine.dispose()


@celery_app.task
def purge_expired() -> None:
    asyncio.run(_purge())


# ---------- mailbox provisioning ----------

async def _run_provisioning[T](fn: Callable[[ProvisioningService], Awaitable[T]]) -> T:
    """Fresh, unpooled engines per task: each Celery task runs in its own event loop."""
    s = get_settings()
    if not s.mariadb_url:
        raise RuntimeError("MARIADB_URL is not configured")
    pg = create_async_engine(s.database_url, poolclass=NullPool)
    maria = create_mailbox_engine(s.mariadb_url, pooled=False)
    try:
        async with async_sessionmaker(pg, expire_on_commit=False)() as db:
            return await fn(ProvisioningService(db, MailboxDirectory(maria), ImapMailboxPreparer(s), s))
    finally:
        await pg.dispose()
        await maria.dispose()


def _backoff(retries: int) -> int:
    return min(30 * 2**retries, 1800)


@celery_app.task(bind=True, max_retries=None)
def provision_mailbox(self: Any, user_id: str) -> str:
    uid = uuid.UUID(user_id)
    r = redis.Redis.from_url(get_settings().redis_url)
    lock = r.lock(f"provision:{user_id}", timeout=600, blocking=False)
    if not lock.acquire():  # another worker is running this user's saga
        raise self.retry(countdown=30)
    try:
        return asyncio.run(_run_provisioning(lambda svc: svc.provision(uid)))
    except Exception as exc:  # noqa: BLE001 - every failure is retried, then compensated
        if self.request.retries >= get_settings().provisioning_max_retries:
            log.exception("mailbox provisioning gave up; compensating", extra={"user_id": user_id})
            reason = type(exc).__name__
            asyncio.run(_run_provisioning(lambda svc: svc.compensate(uid, reason)))
            return "failed"
        log.warning("mailbox provisioning will retry", extra={"user_id": user_id, "error": str(exc)})
        raise self.retry(countdown=_backoff(self.request.retries)) from exc
    finally:
        try:
            lock.release()
        except redis.exceptions.LockError:
            pass


@celery_app.task(bind=True, max_retries=10)
def sync_mailbox_password(self: Any, user_id: str) -> str:
    try:
        return asyncio.run(_run_provisioning(lambda svc: svc.sync_password(uuid.UUID(user_id))))
    except Exception as exc:  # noqa: BLE001
        raise self.retry(countdown=_backoff(self.request.retries)) from exc


@celery_app.task(bind=True, max_retries=10)
def enable_mailbox(self: Any, user_id: str) -> str:
    try:
        return asyncio.run(_run_provisioning(lambda svc: svc.enable(uuid.UUID(user_id))))
    except Exception as exc:  # noqa: BLE001
        raise self.retry(countdown=_backoff(self.request.retries)) from exc


@celery_app.task(bind=True, max_retries=10)
def disable_mailbox(self: Any, user_id: str) -> str:
    try:
        return asyncio.run(_run_provisioning(lambda svc: svc.disable(uuid.UUID(user_id))))
    except Exception as exc:  # noqa: BLE001
        raise self.retry(countdown=_backoff(self.request.retries)) from exc


async def _stuck_user_ids() -> list[str]:
    engine = create_async_engine(get_settings().database_url, poolclass=NullPool)
    try:
        async with engine.connect() as conn:
            rows = await conn.execute(select(User.id).where(
                User.status == UserStatus.ACTIVE, User.mailbox_password_hash.is_not(None),
                User.mailbox_status.in_([MailboxStatus.NOT_PROVISIONED, MailboxStatus.PENDING]),
                User.updated_at < utcnow() - timedelta(minutes=15)))
            return [str(r[0]) for r in rows]
    finally:
        await engine.dispose()


@celery_app.task
def requeue_stuck_provisioning() -> int:
    """Recovers sagas whose task was lost (worker crash, broker flush). Safe: provisioning is idempotent."""
    if not get_settings().mariadb_url:
        return 0
    ids = asyncio.run(_stuck_user_ids())
    for user_id in ids:
        provision_mailbox.delay(user_id)
    return len(ids)


# ---------- sending: API -> Postfix (dedicated submission service) -> Brevo ----------

class TransientSendError(Exception):
    """Postfix unreachable or answered 4xx: try again later."""


def _smtp_submit(sender: str, recipients: list[str], raw: bytes) -> dict[str, Any]:
    s = get_settings()
    with smtplib.SMTP(s.submission_host, s.submission_port, timeout=60) as smtp:
        smtp.ehlo()
        if s.submission_starttls:
            ctx = ssl.create_default_context()
            if not s.submission_verify_tls:
                ctx.check_hostname, ctx.verify_mode = False, ssl.CERT_NONE
            smtp.starttls(context=ctx)
            smtp.ehlo()
        # The existing 587 service authenticates through Dovecot: log in as the sender via the master user.
        smtp.login(f"{sender}{s.dovecot_master_separator}{s.dovecot_master_user}",
                   s.dovecot_master_password.get_secret_value())  # type: ignore[union-attr]
        return smtp.sendmail(sender, recipients, raw)


async def _with_db[T](fn: Callable[[Any], Awaitable[T]]) -> T:
    engine = create_async_engine(get_settings().database_url, poolclass=NullPool)
    try:
        async with async_sessionmaker(engine, expire_on_commit=False)() as db:
            return await fn(db)
    finally:
        await engine.dispose()


async def _refund(row: OutgoingMessage) -> None:
    """A send that failed used none of the daily limit: give back what it counted (as Undo does)."""
    settings = get_settings()
    if counted := counted_recipients(row.recipients, row.meta, settings.mail_domain):
        r = AsyncRedis.from_url(settings.redis_url)
        try:
            await r.decrby(quota_key(row.user_id, row.created_at), counted)
        finally:
            await r.aclose()


async def _unflag(db: Any, row: OutgoingMessage) -> None:
    """Nothing reached Postfix, so the message is no longer "maybe sent"."""
    row.meta = {k: v for k, v in row.meta.items() if k != "submitting"}
    await db.commit()


async def _submit(db: Any, message_id: uuid.UUID, final_attempt: bool) -> str:
    # The row lock ends at the "submitting" commit, so a Redis lock keeps a redelivered task from sending it twice.
    r = AsyncRedis.from_url(get_settings().redis_url)
    try:
        # shortcut: a task dropped as "busy" while the first worker crashed waits for the 2 h sweeper; rare, so kept.
        if not await r.set(f"sendlock:{message_id}", 1, nx=True, ex=300):
            return "busy"
        try:
            return await _send(db, message_id, final_attempt)
        finally:
            await r.delete(f"sendlock:{message_id}")
    finally:
        await r.aclose()


async def _send(db: Any, message_id: uuid.UUID, final_attempt: bool) -> str:
    row = await db.get(OutgoingMessage, message_id, with_for_update=True)  # serialises with "Undo"
    if row is None or row.status != SendStatus.QUEUED:
        return row.status if row else "missing"
    error, status = None, SendStatus.ACCEPTED
    # Re-check at send time: an admin may have suspended the account or disabled sending during the undo window.
    user = await db.get(User, row.user_id)
    if user is None or user.status != UserStatus.ACTIVE or user.sending_disabled:
        row.status, row.error = SendStatus.FAILED, "Sending is disabled for this account."
        await db.commit()
        await _refund(row)
        publish(row.user_id, {"type": "send_status", "id": str(row.id), "status": row.status, "error": row.error})
        return row.status
    # Saved before the SMTP call: if the worker dies after Postfix accepts, the sweeper must not send it again.
    row.meta = {**row.meta, "submitting": True}
    await db.commit()
    try:
        refused = _smtp_submit(row.sender, row.recipients, row.raw)
        if refused:
            error = ("Not delivered to: " + ", ".join(refused))[:255]
    except smtplib.SMTPRecipientsRefused:
        status, error = SendStatus.FAILED, "All recipients were rejected."
    except smtplib.SMTPResponseException as exc:
        if exc.smtp_code < 500 and not final_attempt:
            await _unflag(db, row)
            raise TransientSendError(f"{exc.smtp_code} {exc.smtp_error!r}") from exc
        status, error = SendStatus.FAILED, f"The mail server refused the message ({exc.smtp_code})."
    except (smtplib.SMTPException, OSError) as exc:
        if not final_attempt:
            await _unflag(db, row)
            raise TransientSendError(str(exc)) from exc
        status, error = SendStatus.FAILED, "Couldn't reach the mail server."
    row.status, row.error = status, error
    if status == SendStatus.ACCEPTED:
        row.sent_at = utcnow()
    await db.commit()
    if status == SendStatus.FAILED:
        await _refund(row)
    publish(row.user_id, {"type": "send_status", "id": str(row.id), "status": row.status, "error": row.error})
    log.info("message submitted", extra={"outgoing_id": str(row.id), "status": row.status})
    return row.status


@celery_app.task(bind=True, max_retries=8)
def submit_message(self: Any, message_id: str) -> str:
    final = self.request.retries >= self.max_retries
    try:
        status = asyncio.run(_with_db(lambda db: _submit(db, uuid.UUID(message_id), final)))
    except TransientSendError as exc:
        log.warning("submission will retry", extra={"outgoing_id": message_id, "error": str(exc)})
        raise self.retry(countdown=_backoff(self.request.retries)) from exc
    if status == SendStatus.ACCEPTED:
        file_sent_copy.delay(message_id)
    return status


# Longer than submit_message's whole retry chain (~1.5 h), so a live chain is never duplicated.
LOST_SEND_AFTER = timedelta(hours=2)


async def _unsure_sends(db: Any) -> list[OutgoingMessage]:
    """Sends the worker died in the middle of: Postfix may already have them, so they are never retried."""
    rows = (await db.execute(select(OutgoingMessage).where(
        OutgoingMessage.status == SendStatus.QUEUED, OutgoingMessage.send_after < utcnow() - LOST_SEND_AFTER)
        .with_for_update(skip_locked=True))).scalars().all()
    rows = [r for r in rows if r.meta.get("submitting")]
    for r in rows:
        r.status, r.error = SendStatus.FAILED, "We couldn't confirm this was sent. Check with the recipient first."
    await db.commit()
    return rows


async def _lost_send_ids(db: Any) -> list[str]:
    # Moving send_after to now restarts the 2 h clock, so the next sweep leaves this new retry chain alone.
    rows = await db.execute(update(OutgoingMessage).where(
        OutgoingMessage.status == SendStatus.QUEUED, OutgoingMessage.send_after < utcnow() - LOST_SEND_AFTER)
        .values(send_after=utcnow()).returning(OutgoingMessage.id))
    ids = [str(r[0]) for r in rows]
    await db.commit()
    return ids


@celery_app.task
def requeue_lost_sends() -> int:
    """Queued sends whose task vanished (broker flush, Redis loss). Safe: _submit locks and re-checks the status."""
    for row in asyncio.run(_with_db(_unsure_sends)):
        asyncio.run(_refund(row))
        publish(row.user_id, {"type": "send_status", "id": str(row.id), "status": row.status, "error": row.error})
    ids = asyncio.run(_with_db(_lost_send_ids))
    for message_id in ids:
        submit_message.delay(message_id)
    return len(ids)


async def _file_sent_copy(db: Any, message_id: uuid.UUID) -> str:
    row = await db.get(OutgoingMessage, message_id)
    if row is None or row.status != SendStatus.ACCEPTED or row.raw is None:
        return "skipped"
    raw, meta = row.raw, row.meta or {}
    if meta.get("bcc"):  # the user's own copy shows whom they Bcc'd; recipients never see it
        raw = ("Bcc: " + ", ".join(meta["bcc"]) + "\r\n").encode() + raw
    conn = master_login(get_settings(), row.sender)
    try:
        sent = imap_ops.role_folder(conn, "sent") or "Sent"
        imap_ops.append(conn, sent, raw, r"\Seen")
        if meta.get("reply_ref"):
            ref = meta["reply_ref"]
            try:
                imap_ops._select(conn, ref["folder"], readonly=False)
                conn.uid("STORE", str(ref["uid"]), "+FLAGS.SILENT", r"(\Answered)")
            except Exception:  # noqa: BLE001 - the original may have been moved or deleted meanwhile
                log.info("could not flag the replied-to message", extra={"outgoing_id": str(row.id)})
        # Cleanup after the Sent copy is filed: a failure here must not retry the task and file it twice.
        try:
            if meta.get("draft_ref") and meta["draft_ref"]["folder"] == imap_ops.role_folder(conn, "drafts"):
                imap_ops.expunge(conn, meta["draft_ref"]["folder"], [meta["draft_ref"]["uid"]])
        except Exception:  # noqa: BLE001 - a leftover draft is harmless
            log.info("could not remove the sent draft", extra={"outgoing_id": str(row.id)})
    finally:
        conn.logout()
    row.raw = None  # Postfix has it and the Sent copy is filed: nothing left to keep
    await db.commit()
    publish(row.user_id, {"type": "mailbox_changed", "folder": "Sent"})
    return "filed"


@celery_app.task(bind=True, max_retries=10)
def file_sent_copy(self: Any, message_id: str) -> str:
    try:
        return asyncio.run(_with_db(lambda db: _file_sent_copy(db, uuid.UUID(message_id))))
    except Exception as exc:  # noqa: BLE001
        raise self.retry(countdown=_backoff(self.request.retries)) from exc


# ---------- inbox rules ----------

async def _rules_state(db: Any, user_id: uuid.UUID) -> tuple[str, list[MailRule], RuleCursor | None] | None:
    user = await db.get(User, user_id)
    if user is None or user.status != UserStatus.ACTIVE or user.mailbox_status != MailboxStatus.READY:
        return None
    rules = (await db.execute(select(MailRule).where(MailRule.user_id == user_id)
                              .order_by(MailRule.position, MailRule.created_at))).scalars().all()
    if not rules:
        return None  # nothing to do, and no mailbox login to pay for
    # Switched-off rules still move the cursor on, so turning one on later doesn't sweep up old mail.
    return user.email, [r for r in rules if r.enabled], await db.get(RuleCursor, user_id)


async def _save_cursor(db: Any, user_id: uuid.UUID, validity: int, last_uid: int) -> None:
    cursor = await db.get(RuleCursor, user_id)
    if cursor is None:
        db.add(RuleCursor(user_id=user_id, uidvalidity=validity, last_uid=last_uid))
    else:
        cursor.uidvalidity, cursor.last_uid = validity, last_uid
    await db.commit()


async def _apply_rules(db: Any, user_id: uuid.UUID, everything: bool) -> int:
    state = await _rules_state(db, user_id)
    if state is None:
        return 0
    email, rules, cursor = state
    conn = master_login(get_settings(), email)
    try:
        validity, next_uid = rules_service.inbox_state(conn)
        if not everything and (cursor is None or cursor.uidvalidity != validity):
            await _save_cursor(db, user_id, validity, next_uid - 1)  # start from now: old mail is left alone
            return 0
        start = 1 if everything else cursor.last_uid + 1  # type: ignore[union-attr]
        moved = 0
        if rules:
            # The place is saved after every chunk, so a dropped connection never repeats finished work.
            for last, n in rules_service.run_rules(conn, rules, start, everything):
                moved += n
                if not everything:
                    await _save_cursor(db, user_id, validity, last)
        elif not everything:
            await _save_cursor(db, user_id, validity, next_uid - 1)
    finally:
        conn.logout()
    if moved:
        publish(user_id, {"type": "mailbox_changed", "folder": "INBOX"})
    return moved


@celery_app.task(bind=True, autoretry_for=(imaplib.IMAP4.abort,), retry_backoff=30, max_retries=3)
def apply_rules(self: Any, user_id: str, everything: bool = False) -> int:
    """Runs a user's rules on the Inbox mail that arrived since the last run (or on all of it, for "Run now").
    One run per user at a time; a run that finds the lock taken is simply skipped, the next tick catches up."""
    # An hour is long enough for a huge "Run now"; a dead worker frees it then. Only its owner can release it.
    lock = redis.Redis.from_url(get_settings().redis_url).lock(f"ruleslock:{user_id}", timeout=3600, blocking=False)
    if not lock.acquire():
        if everything:  # the user asked for this run: try again soon instead of dropping it
            raise self.retry(countdown=30)
        return 0
    try:
        return asyncio.run(_with_db(lambda db: _apply_rules(db, uuid.UUID(user_id), everything)))
    finally:
        try:
            lock.release()
        except redis.exceptions.LockError:
            pass


async def _rule_user_ids(db: Any) -> list[str]:
    rows = await db.execute(select(MailRule.user_id).distinct())
    return [str(r[0]) for r in rows]


@celery_app.task
def apply_rules_for_everyone() -> int:
    """Every minute: users whose app is closed still get their mail sorted."""
    ids = asyncio.run(_with_db(_rule_user_ids))
    for user_id in ids:
        apply_rules.delay(user_id)
    return len(ids)
