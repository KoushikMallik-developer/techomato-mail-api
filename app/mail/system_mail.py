"""Sends system mail through the existing Postfix submission service (never directly to Brevo)."""

import smtplib
import ssl
from email.message import EmailMessage
from email.utils import make_msgid

from app.core.config import get_settings


def send_system_mail(to: str, subject: str, text: str, html: str) -> str:
    """Submit one message; returns its Message-ID. A return means *queued by Postfix*, not delivered."""
    s = get_settings()
    msg = EmailMessage()
    msg["From"] = s.system_mail_from
    msg["To"] = to
    msg["Subject"] = subject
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
