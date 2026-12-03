"""System email templates (account setup, password reset). Context values are escaped."""

import re
from html import escape
from typing import Any

from app.core.config import get_settings

TEMPLATES: dict[str, tuple[str, str]] = {
    # name: (subject, body paragraphs; {placeholders} filled from context)
    "account_ready": (
        "Your Techomato Email account is ready",
        "Hi {name},\n\nYour Techomato Email account {address} is ready, and you can start using Techomato Email.\n\n"
        "Verify your account and create a strong password here:\n\n{link}\n\n"
        "The link expires in {hours} hours. If it expires, ask your Techomato admin to send a new one.",
    ),
    "password_reset": (
        "Reset your Techomato Email password",
        "Hi {name},\n\nSomeone asked to reset the password for {address}. If it was you, open:\n\n{link}\n\n"
        "The link expires in {minutes} minutes. If you didn't ask, ignore this email — your password stays the same.",
    ),
    "password_changed": (
        "Your Techomato Email password was changed",
        "Hi {name},\n\nThe password for {address} was just changed. If this wasn't you, reset it now at {link} "
        "and contact support@techomato.com.",
    ),
    # The plain-text twin of _launch_html. Signed by a person, no offers, one recipient per message.
    "launch": (
        "Techomato Email is live",
        "Hello,\n\nI'm happy to share that Techomato Email is now live. It is Techomato's own email "
        "service, built by our team and running on our own servers, so every Techomato address now comes with "
        "a secure, modern inbox.\n\n"
        "Open Techomato Email: {app_link}\n\n"
        "What you get:\n"
        "• A calm, fast inbox: a reading pane, labels and stars, in light or dark, on desktop and phone\n"
        "• Search that finds it: every folder at once, with from:, has:attachment and before:\n"
        "• Undo send: a few seconds to catch the wrong recipient; drafts save themselves\n"
        "• Live and private: new mail appears the moment it lands, kept on Techomato's own servers\n\n"
        "No account yet? Accounts are created by your Techomato admin. You'll get an email with a link to "
        "verify it and choose your password.\n\n"
        "Thank you for being part of this launch. If you have questions or feedback, just reply to this email.\n\n"
        "Need help? Write to support@techomato.com.",
    ),
}

# Display name on the system sender address, the same for every email so inboxes show one sender.
SENDER_NAME = "Techomato Email"


LINK = "color:#c93d24;text-decoration:none"
PREVIEW_FILLER = "&#847;&zwnj;&nbsp;" * 40
SUPPORT = "support@techomato.com"


def _sig(details: str) -> str:
    """Techomato Email logo | tomato rule | details, as one table row so Gmail and Outlook keep it side by side."""
    logo = escape(f"{get_settings().frontend_url}/email/tmail-logo.png")
    return (
        '<table role="presentation" cellpadding="0" cellspacing="0" style="margin-top:32px"><tr>'
        f'<td style="padding-right:18px;vertical-align:middle;text-align:center"><img src="{logo}" width="56" '
        'height="56" alt="Techomato Email" style="display:block;border:0;margin:0 auto">'
        '<div style="margin-top:4px;font-size:15px;font-weight:700;color:#1c2229">Techomato Email</div></td>'
        '<td style="width:2px;background:#c93d24;font-size:0;line-height:0">&nbsp;</td>'
        f'<td style="padding-left:18px;vertical-align:middle;line-height:1.5">{details}</td></tr></table>'
    )


def _sig_lines(name: str, role: str, contact: str) -> str:
    return (
        f'<p style="margin:0;font-size:16px;font-weight:600;color:#1c2229">{name}</p>'
        f'<p style="margin:2px 0 0;font-size:14px;color:#4b5561">{role}</p>'
        f'<p style="margin:6px 0 0;font-size:13px"><span style="white-space:nowrap">{contact} &middot;</span> '
        f'<span style="white-space:nowrap"><a href="https://techomato.com" style="{LINK}">techomato.com</a></span></p>'
    )


def _signature(safe: dict[str, str]) -> str:
    """A person's signature (the launch letter)."""
    email = f'<a href="mailto:{safe["email"]}" style="{LINK}">{safe["email"]}</a>'
    return _sig(_sig_lines(safe["name"], "Founder and Tech Admin<br>Techomato", email))


def _team_signature(app: str, host: str) -> str:
    """The signature on automatic emails, which no one person sends."""
    return _sig(_sig_lines("The Techomato Email Team", "Techomato", f'<a href="{app}" style="{LINK}">{host}</a>'))


def _button(url: str, label: str, beside: str = "") -> str:
    return (
        '<table role="presentation" cellpadding="0" cellspacing="0" style="margin:28px 0 0"><tr>'
        f'<td style="background:#c93d24;border-radius:10px"><a href="{url}" style="display:inline-block;'
        f'padding:14px 28px;color:#ffffff;font-size:16px;font-weight:600;text-decoration:none;white-space:nowrap">'
        f'{label}</a></td>'
        f'{beside}</tr></table>'
    )


def _row(html: str, pad: str = "0 40px") -> str:
    return f'<tr><td class="m-pad" style="padding:{pad};color:#4b5561;font-size:16px;line-height:1.65">{html}</td></tr>'


def _layout(*, preheader: str, kicker: str, title: str, rows: str, signature: str, app: str, host: str) -> str:
    """The shell every system email shares: banner, kicker and headline, content rows, signature, support
    footer. Tables and inline styles only, so Gmail and Outlook render it the same."""
    banner = escape(f"{get_settings().frontend_url}/email/header.png")
    font = "font-family:Segoe UI,Roboto,Helvetica,Arial,sans-serif"
    return (
        f'<div style="background:#eceff2;padding:32px 12px;{font}">'
        # Inbox preview line, hidden in the message; the filler stops inboxes running on into the body text.
        f'<div style="display:none;max-height:0;overflow:hidden;mso-hide:all">{preheader}{PREVIEW_FILLER}</div>'
        # Outlook for Windows ignores max-width: a fixed 600px table only it sees keeps the card from stretching.
        '<!--[if mso]><table role="presentation" width="600" align="center" cellpadding="0" cellspacing="0">'
        '<tr><td><![endif]-->'
        '<table role="presentation" width="100%" cellpadding="0" cellspacing="0" style="max-width:600px;margin:0 auto;'
        'background:#ffffff;border-radius:16px;overflow:hidden">'
        # Ink fallback behind the banner, so blocked images still show a branded band with the alt text.
        f'<tr><td><img src="{banner}" width="600" alt="Techomato Email: Secure email by Techomato" '
        f'style="display:block;'
        'width:100%;height:auto;border:0;background:#1c2229;color:#f4f5f6;font-size:20px;font-weight:600"></td></tr>'
        + _row(f'<p style="margin:0;font-size:12px;font-weight:700;letter-spacing:.12em;color:#c93d24">{kicker}</p>'
               '<h1 class="m-h1" style="margin:8px 0 0;font-size:30px;line-height:1.2;font-weight:700;color:#1c2229">'
               f'{title}</h1>', "40px 40px 0")
        + rows
        + _row(signature, "0 40px 40px")
        + '</table><!--[if mso]></td></tr></table><![endif]-->'
        '<p style="max-width:600px;margin:20px auto 0;text-align:center;font-size:13px;color:#4b5561">'
        f'Need help? Write to <a href="mailto:{SUPPORT}" style="{LINK}">{SUPPORT}</a></p>'
        '<p style="max-width:600px;margin:6px auto 0;text-align:center;font-size:12px;color:#69737e">'
        f'Techomato Email &middot; Secure email by Techomato &middot; '
        f'<a href="{app}" style="color:#69737e">{host}</a></p>'
        '</div>'
    )


# (title, description) for the launch email's feature grid; the plain-text version lists the same four.
LAUNCH_FEATURES = [
    ("A calm, fast inbox", "A reading pane, labels and stars, in light or dark, on desktop and phone."),
    ("Search that finds it", "Every folder at once, with from:, has:attachment and before: when you need them."),
    ("Undo send", "A few seconds to catch the wrong recipient. Drafts save themselves as you type."),
    ("Live and private", "New mail appears the moment it lands, kept on Techomato's own servers."),
]


def _launch_rows(app: str, host: str) -> str:
    cells = [
        f'<td width="50%" valign="top" class="m-col" style="background:#f7f8f9;border:1px solid #e2e5e9;'
        f'border-radius:12px;padding:18px">'
        f'<div style="display:inline-block;background:#fbe3dc;color:#c93d24;font-size:12px;font-weight:700;'
        f'border-radius:999px;padding:3px 10px">0{i + 1}</div>'
        f'<p style="margin:12px 0 4px;font-size:15px;font-weight:600;color:#1c2229">{title}</p>'
        f'<p style="margin:0;font-size:13px;line-height:1.5;color:#4b5561">{desc}</p></td>'
        for i, (title, desc) in enumerate(LAUNCH_FEATURES)
    ]
    beside = (f'<td class="m-stack" style="padding-left:16px;font-size:14px"><a href="{app}" style="color:#4b5561;'
              f'text-decoration:none">{host}</a></td>')
    return (
        _row('<p style="margin:16px 0 0">Hello,</p>'
             '<p style="margin:12px 0 0">I\'m happy to share that <b style="color:#1c2229">Techomato Email</b>'
             ' is now live. It\'s Techomato\'s own email service, built by our team and running on our own '
             'servers, so every Techomato address now comes with a secure, modern inbox.</p>'
             + _button(app, "Open Techomato Email &rarr;", beside)
             + '<p style="margin:36px 0 10px;font-size:13px;font-weight:700;letter-spacing:.08em;color:#69737e">'
             'WHAT YOU GET</p>')
        + '<tr><td class="m-grid" style="padding:0 28px"><table class="m-gridt" role="presentation" width="100%" '
        f'cellpadding="0" cellspacing="12"><tr>{cells[0]}{cells[1]}</tr><tr>{cells[2]}{cells[3]}</tr></table></td></tr>'
        + _row('<div style="margin-top:12px;background:#1c2229;border-radius:12px;padding:20px 22px;color:#f4f5f6">'
               '<p style="margin:0;font-size:15px;font-weight:600">No account yet?</p>'
               '<p style="margin:4px 0 0;font-size:14px;color:#b3bcc6">Accounts are created by your Techomato '
               'admin. You\'ll get an email with a link to verify it and choose your password.</p></div>'
               '<p style="margin:28px 0 0">Thank you for being part of this launch. If you have questions or '
               'feedback, just reply to this email. It comes straight to me.</p>')
    )


# Per template: (kicker, headline, inbox preview line).
HEADINGS = {
    "launch": ("NOW LIVE", "Techomato Email is here", "Techomato's own email service is live."),
    "account_ready": ("WELCOME TO TECHOMATO EMAIL", "Your account is ready",
                      "Verify your account and choose a password."),
    "password_reset": ("ACCOUNT SECURITY", "Reset your password", "Use the button inside to choose a new password."),
    "password_changed": ("ACCOUNT SECURITY", "Your password was changed", "If this wasn't you, reset it now."),
}
# Button label for templates whose link is the call to action.
CTA = {"account_ready": "Set up your account", "password_reset": "Reset password"}


def render(template: str, context: dict[str, Any]) -> tuple[str, str, str]:
    """Return (subject, text, html)."""
    subject_t, body_t = TEMPLATES[template]
    subject = subject_t.format(**context)
    app_url = context.get("app_url") or get_settings().frontend_url
    context = {**context, "app_link": app_url}
    if template == "launch":
        text = (body_t.format(**context) + f"\n\n--\n{context['name']}\nFounder and Tech Admin\nTechomato\n"
                f"{context['email']} · techomato.com")
    else:
        text = (body_t.format(**context) + f"\n\n--\nThe Techomato Email Team, Techomato\n"
                f"Need help? Write to {SUPPORT}.")
    safe = {k: escape(str(v)) for k, v in context.items()}
    app = safe["app_link"]
    host = app.split("://", 1)[-1]
    kicker, title, preheader = HEADINGS[template]
    if template == "launch":
        rows, signature = _launch_rows(app, host), _signature(safe)
    else:
        if "link" in safe:
            url = safe["link"]
            if template in CTA:  # the link is the point of the email: a button, with the raw URL as a fallback
                safe["link"] = (
                    _button(url, CTA[template])
                    + '<p style="margin:14px 0 0;font-size:13px;color:#69737e">Or paste this link into your '
                    f'browser:<br><a href="{url}" style="color:#c93d24;word-break:break-all">{url}</a></p>'
                )
            else:
                safe["link"] = f'<a href="{url}" style="color:#c93d24">{url}</a>'
        paragraphs = "".join(f'<div style="margin:16px 0 0">{p.replace(chr(10), "<br>")}</div>'
                             for p in body_t.format(**safe).split("\n\n"))
        rows, signature = _row(paragraphs), _team_signature(app, host)
    html = _layout(preheader=preheader, kicker=kicker, title=title, rows=rows, signature=signature,
                   app=app, host=host)
    return subject, text, _document(html, subject)


# Light palette (as written inline) → class → its dark-mode replacement. Inline styles stay the light default,
# so clients without media-query support still get the light design.
DARK = [
    ("background:#eceff2", "t-bg", "background:#0f1317"),
    ("background:#ffffff", "t-card", "background:#181d23"),
    ("background:#f7f8f9", "t-tile", "background:#20262d;border-color:#2e353e"),
    ("background:#fbe3dc", "t-badge", "background:#3d211b"),
    ("background:#1c2229", "t-ink", "background:#262d35"),
    ("color:#1c2229", "t-h", "color:#f4f5f6"),
    ("color:#4b5561", "t-b", "color:#c3cad2"),
    ("color:#69737e", "t-m", "color:#8d97a3"),
    ("color:#c93d24", "t-a", "color:#f07a62"),
]


def _dark_css() -> str:
    rules = "".join(f'.{c}{{{";".join(d + "!important" for d in rule.split(";"))}}}' for _, c, rule in DARK)
    # Outlook.com ignores the media query but marks dark mode with data-ogsc/data-ogsb on an ancestor.
    outlook = "".join(f'[data-ogsc] .{c},[data-ogsb] .{c}{{{";".join(d + "!important" for d in rule.split(";"))}}}'
                      for _, c, rule in DARK)
    # One <style> per concern: Gmail drops a whole block over CSS it dislikes (e.g. Outlook's attribute
    # selectors), so the phone and dark rules must not share a block with them.
    return "".join(f"<style>{css}</style>" for css in (
        ":root{color-scheme:light dark}", f"@media (prefers-color-scheme:dark){{{rules}}}", PHONE_CSS, outlook))


# Phones: tighter padding, smaller headline, feature cards one per row, no host link beside the button.
PHONE_CSS = (
    "@media (max-width:480px){"
    ".m-pad{padding-left:24px!important;padding-right:24px!important}"
    ".m-h1{font-size:26px!important}"
    ".m-grid{padding:0 24px!important}"
    ".m-gridt{border-spacing:0!important}"
    ".m-col{display:block!important;width:auto!important;margin-top:12px!important}"
    ".m-stack{display:none!important}"  # the button goes there too, and the footer shows the address
    "}"
)


def _document(body: str, subject: str) -> str:
    """Tag each palette colour with its class, and wrap the email in a document that opts into dark mode."""
    def tag(m: re.Match[str]) -> str:
        own, style = m.group(1), m.group(2)
        classes = ([own] if own else []) + [c for decl, c, _ in DARK
                                            if re.search(rf"(?<![\w-]){re.escape(decl)}", style)]
        return f'class="{" ".join(classes)}" style="{style}"' if classes else m.group(0)

    return (
        '<!doctype html><html lang="en"><head><meta charset="utf-8">'
        '<meta name="viewport" content="width=device-width,initial-scale=1">'
        '<meta name="color-scheme" content="light dark"><meta name="supported-color-schemes" content="light dark">'
        f'<title>{escape(subject)}</title>{_dark_css()}</head><body style="margin:0;padding:0">'
        + re.sub(r'(?:class="([^"]*)" )?style="([^"]*)"', tag, body) + "</body></html>"
    )
