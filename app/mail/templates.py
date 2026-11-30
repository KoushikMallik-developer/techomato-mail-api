"""System email templates (verification, welcome, password reset). Context values are escaped."""

from html import escape
from typing import Any

TEMPLATES: dict[str, tuple[str, str]] = {
    # name: (subject, body paragraphs; {placeholders} filled from context)
    "verify_email": (
        "Verify your TMail recovery email",
        "Hi {name},\n\nConfirm this recovery email for your new TMail address {address}:\n\n{link}\n\n"
        "The link expires in {hours} hours. If you didn't create a TMail account, ignore this email.",
    ),
    "welcome": (
        "Welcome to TMail, {name}",
        "Hi {name},\n\nYour TMail account {address} is ready. Sign in at {link}\n\n"
        "Your mailbox is being set up and will appear in your inbox shortly.",
    ),
    "password_reset": (
        "Reset your TMail password",
        "Hi {name},\n\nSomeone asked to reset the password for {address}. If it was you, open:\n\n{link}\n\n"
        "The link expires in {minutes} minutes. If you didn't ask, ignore this email — your password stays the same.",
    ),
    "password_changed": (
        "Your TMail password was changed",
        "Hi {name},\n\nThe password for {address} was just changed. If this wasn't you, reset it now at {link} "
        "and contact support.",
    ),
}


def render(template: str, context: dict[str, Any]) -> tuple[str, str, str]:
    """Return (subject, text, html)."""
    subject_t, body_t = TEMPLATES[template]
    subject = subject_t.format(**context)
    text = body_t.format(**context) + "\n\n— TMail by Techomato"
    safe = {k: escape(str(v)) for k, v in context.items()}
    if "link" in safe:
        safe["link"] = f'<a href="{safe["link"]}" style="color:#0b57d0">{safe["link"]}</a>'
    paragraphs = "".join(f'<p style="margin:0 0 16px">{p.replace(chr(10), "<br>")}</p>'
                         for p in body_t.format(**safe).split("\n\n"))
    html = (
        '<div style="font-family:Roboto,Arial,sans-serif;font-size:14px;color:#1f1f1f;max-width:560px;'
        'margin:0 auto;padding:24px;border:1px solid #dadce0;border-radius:8px">'
        '<div style="font-size:22px;font-weight:500;margin-bottom:16px"><span style="color:#0b57d0">T</span>Mail</div>'
        f"{paragraphs}"
        '<p style="color:#5f6368;font-size:12px;margin:24px 0 0">TMail by Techomato</p></div>'
    )
    return subject, text, html
