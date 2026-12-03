"""Sends system mail through the existing Postfix submission service (never directly to Brevo)."""

import smtplib
import ssl
from datetime import UTC, datetime
from email.message import EmailMessage
from email.utils import format_datetime, formataddr, make_msgid, parseaddr

from app.core.config import get_settings


def send_system_mail(to: str, subject: str, text: str, html: str, *, from_name: str | None = None,
                     reply_to: str | None = None) -> str:
    """Submit one message; returns its Message-ID. A return means *queued by Postfix*, not delivered."""
    s = get_settings()
    msg = EmailMessage()
    # A display name keeps the system address (Postfix only lets the system login send as itself).
    msg["From"] = formataddr((from_name, parseaddr(s.system_mail_from)[1])) if from_name else s.system_mail_from
    # Spam filters penalise a Reply-To equal to the recipient (an admin mailing themself), and a missing Date.
    if reply_to and reply_to.lower() != to.lower():
        msg["Reply-To"] = reply_to
    msg["To"] = to
    msg["Subject"] = subject
    msg["Date"] = format_datetime(datetime.now(UTC))
    msg["Message-ID"] = make_msgid(domain=s.mail_domain)
    msg.set_content(text)
    msg.add_alternative(html, subtype="html")

    with smtplib.SMTP(s.smtp_host, s.smtp_port, timeout=s.smtp_timeout_seconds) as smtp:
        if s.smtp_starttls:
            smtp.starttls(context=ssl.create_default_context())
        if s.smtp_username and s.smtp_password:
            smtp.login(s.smtp_username, s.smtp_password.get_secret_value())
        smtp.send_message(msg)
    return msg["Message-ID"]
