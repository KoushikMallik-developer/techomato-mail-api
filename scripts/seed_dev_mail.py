"""DEV ONLY: fill a mailbox in the dovecot-dev container with sample mail so the UI has something to show.
Messages are APPENDed over IMAP; nothing is sent. Refuses to run unless IMAP_HOST is a dev container.

    docker compose exec api python -m scripts.seed_dev_mail <address of a Techomato Email account in dev>
"""

import base64
import imaplib
import sys
from datetime import UTC, datetime, timedelta
from email.message import EmailMessage
from email.utils import format_datetime

from app.core.config import get_settings
from app.imap.protocol import mailbox_arg
from app.provisioning.imap import master_login

PNG = base64.b64decode("iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mNk+M9QDwADhgGA"
                       "WjR9awAAAABJRU5ErkJggg==")

SAMPLES = [
    ("INBOX", "Priya Raman <priya@acme.example>", "Q4 roadmap review — notes inside", "\\Flagged",
     "Hi Koushik,\n\nThanks for joining today. Notes:\n\n1. Ship Techomato Email beta by Jan 15\n"
     "2. Load test IMAP pool\n"
     "3. Draft the onboarding email\n\nSlides: https://example.org/roadmap\n\nPriya", None, ["roadmap.pdf"]),
    ("INBOX", "GitHub <noreply@github.example>", "[techomato/email] Pull request #42 merged", "",
     "Your pull request was merged.", "<h2 style='font-family:sans-serif'>PR #42 merged</h2><p>The branch "
     "<code>phase-3-inbox</code> was merged into <b>main</b>.</p><img src='https://avatars.example/u/1.png' "
     "width='40'>", []),
    ("INBOX", "Ravi Kumar <ravi@example.org>", "Lunch on Friday?", "\\Seen",
     "Hey! Are you free for lunch on Friday? The new place near the office opened.", None, []),
    ("INBOX", "Techomato Billing <billing@techomato.example>", "Your invoice INV-2026-118", "",
     "Hello,\n\nYour invoice for November is attached.\n\nAmount due: ₹12,400\nDue: 15 Dec 2026", None,
     ["INV-2026-118.pdf"]),
    ("INBOX", "Design Weekly <news@designweekly.example>", "5 layout tricks you'll use every day", "\\Seen",
     "View in browser", "<table width='100%' bgcolor='#f4f1ea' cellpadding='24'><tr><td><h1 style='color:#222'>"
     "Design Weekly</h1><img src='cid:hero@seed' width='120'><p style='font-size:16px'>This week: grids, "
     "spacing and contrast.</p><p><a href='https://designweekly.example/issue/88'>Read issue #88 →</a></p>"
     "<img src='https://tracker.designweekly.example/open.gif'></td></tr></table>", []),
    ("INBOX", "Anika Sharma <anika@example.org>", "Re: Apartment photos", "\\Seen \\Answered",
     "Love them! The balcony looks great.", None, ["balcony.png"]),
    ("Sent", "Koushik Mallik <koushik.mallik@techomato.com>", "Re: Lunch on Friday?", "\\Seen",
     "Sounds good, see you at 1!", None, []),
    ("Archive", "HR <hr@techomato.example>", "Holiday calendar 2027", "\\Seen",
     "Please find the 2027 holiday calendar below.", None, []),
    ("Junk", "Prize Dept <win@lottery.example>", "YOU WON ₹10,00,000!!!", "",
     "Click here to claim your prize.", None, []),
]


def build(sender: str, subject: str, text: str, html: str | None, files: list[str], when: datetime) -> bytes:
    m = EmailMessage()
    m["From"], m["To"], m["Subject"] = sender, "Koushik Mallik <koushik.mallik@techomato.com>", subject
    m["Date"] = format_datetime(when)
    m.set_content(text)
    if html:
        m.add_alternative(html, subtype="html")
        if "cid:hero@seed" in html:
            m.get_payload()[1].add_related(PNG, "image", "png", cid="<hero@seed>")
    for name in files:
        ext = name.rsplit(".", 1)[1]
        kind = ("image", "png") if ext == "png" else ("application", "pdf")
        m.add_attachment(PNG if ext == "png" else b"%PDF-1.4 sample", maintype=kind[0], subtype=kind[1], filename=name)
    return m.as_bytes()


def main(email: str) -> None:
    s = get_settings()
    if s.is_production or not s.imap_host.startswith("dovecot-"):
        sys.exit("Refusing: only for the dovecot-dev container.")
    conn = master_login(s, email)
    now = datetime.now(UTC)
    filler = [("INBOX", "Build bot <ci@example.org>", f"Nightly build #{n} passed", "\\Seen",
               f"All {200 + n} tests passed.", None, []) for n in range(1, 56)]
    items = filler + SAMPLES  # samples last → newest
    for i, (folder, sender, subject, flags, text, html, files) in enumerate(items):
        when = now - timedelta(minutes=37 * (len(items) - i))
        raw = build(sender, subject, text, html, files, when)
        typ, data = conn.append(mailbox_arg(folder), f"({flags})" if flags else None,
                                imaplib.Time2Internaldate(when.timestamp()), raw)
        if typ != "OK":
            sys.exit(f"APPEND to {folder} failed: {data!r}")
    conn.logout()
    print(f"Appended {len(items)} messages to {email}")


if __name__ == "__main__":
    if len(sys.argv) != 2:
        sys.exit(__doc__)
    main(sys.argv[1])
