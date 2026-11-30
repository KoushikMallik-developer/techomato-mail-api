"""Mailbox preparation over IMAP as the Dovecot master user.

Logging in makes Dovecot create the Maildir under /var/vmail with vmail ownership, so the API
never needs filesystem access. A successful login also proves the mailbox resolves in userdb.
"""

import imaplib
import ssl
from typing import Protocol

from app.core.config import Settings


class MailboxPreparer(Protocol):
    def prepare(self, email: str, folders: list[str]) -> None: ...


class ImapError(Exception):
    """Transient: retried with backoff by the provisioning task."""


def master_login(settings: Settings, email: str) -> imaplib.IMAP4:
    if not (settings.dovecot_master_user and settings.dovecot_master_password):
        raise ImapError("Dovecot master user is not configured")
    if settings.imap_ssl:
        ctx = ssl.create_default_context()
        if not settings.imap_verify_tls:
            ctx.check_hostname, ctx.verify_mode = False, ssl.CERT_NONE
        imap: imaplib.IMAP4 = imaplib.IMAP4_SSL(settings.imap_host, settings.imap_port, ssl_context=ctx, timeout=30)
    else:
        imap = imaplib.IMAP4(settings.imap_host, settings.imap_port, timeout=30)
    try:
        imap.login(f"{email}{settings.dovecot_master_separator}{settings.dovecot_master_user}",
                   settings.dovecot_master_password.get_secret_value())
    except imaplib.IMAP4.error as exc:
        imap.shutdown()
        raise ImapError(f"master login failed: {exc}") from None
    # imaplib keeps the pre-login list; Dovecot advertises MOVE, PREVIEW, ... only after login.
    _, caps = imap.capability()
    imap.capabilities = tuple(caps[-1].decode().upper().split())
    return imap


class ImapMailboxPreparer:
    def __init__(self, settings: Settings) -> None:
        self.settings = settings

    def prepare(self, email: str, folders: list[str]) -> None:
        try:
            imap = master_login(self.settings, email)
            try:
                for folder in folders:
                    typ, data = imap.create(folder)
                    if typ != "OK" and b"ALREADYEXISTS" not in b" ".join(d or b"" for d in data):
                        raise ImapError(f"CREATE {folder} failed: {data!r}")
                    imap.subscribe(folder)
            finally:
                imap.logout()
        except (OSError, imaplib.IMAP4.error) as exc:
            raise ImapError(str(exc)) from exc
