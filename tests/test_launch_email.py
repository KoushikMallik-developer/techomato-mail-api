"""Admin → launch letter: one message per recipient, signed by the admin, sent as "Techomato Email"."""

from unittest.mock import MagicMock, patch

from httpx import AsyncClient

from app.mail.system_mail import send_system_mail
from app.mail.templates import render
from tests.conftest import FakeOutbox, create_user, login
from tests.test_accounts import as_admin

URL = "/api/v1/admin/announcements/launch"


async def test_admin_sends_one_launch_letter_per_unique_recipient(client: AsyncClient, outbox: FakeOutbox) -> None:
    await as_admin(client, outbox)
    before = len(outbox.sent)
    r = await client.post(URL, json={"recipients": ["Ana@Example.org", "ben@example.org", "ana@example.org"]})
    assert r.status_code == 202, r.text
    assert r.json() == {"sent": 2}
    letters = outbox.sent[before:]
    assert [(m["template"], m["to"]) for m in letters] == [("launch", "ana@example.org"), ("launch", "ben@example.org")]
    ctx = letters[0]["context"]
    assert ctx["email"] == ctx["reply_to"] and ctx["email"].endswith("@techomato.com")
    audit = (await client.get("/api/v1/admin/audit", params={"action": "admin.launch_email_sent"})).json()["items"]
    assert audit[0]["meta"]["count"] == 2


async def test_launch_letter_rejects_bad_input_and_non_admins(client: AsyncClient, outbox: FakeOutbox) -> None:
    await as_admin(client, outbox)
    assert (await client.post(URL, json={"recipients": []})).status_code == 422
    assert (await client.post(URL, json={"recipients": ["not-an-email"]})).status_code == 422
    await create_user(client, outbox, username="plain")
    await login(client, "plain")
    assert (await client.post(URL, json={"recipients": ["a@example.org"]})).status_code == 403


def test_launch_letter_has_signature_and_sender() -> None:
    ctx = {"name": "Koushik <M>", "email": "k@techomato.com", "reply_to": "k@techomato.com",
           "app_url": "https://email.techomato.com"}
    subject, text, html = render("launch", ctx)
    assert subject == "Techomato Email is live"
    assert "Founder and Tech Admin\nTechomato\n" in text and "https://email.techomato.com" in text
    assert "support@techomato.com" in text and 'href="mailto:support@techomato.com"' in html
    assert "Koushik &lt;M&gt;" in html and "<M>" not in html  # escaped
    assert "/email/email-logo.png" in html and ">Open Techomato Email" in html
    assert 'href="https://email.techomato.com"' in html and "Live and private" in html


def test_sender_name_keeps_system_address_and_sets_reply_to() -> None:
    smtp = MagicMock()
    with patch("app.mail.system_mail.smtplib.SMTP") as cls:
        cls.return_value.__enter__.return_value = smtp
        send_system_mail("a@example.org", "s", "t", "<p>t</p>", from_name="Techomato Email", reply_to="k@techomato.com")
    msg = smtp.send_message.call_args[0][0]
    assert msg["From"] == "Techomato Email <no-reply@techomato.com>"
    assert msg["Reply-To"] == "k@techomato.com"
    assert msg["Date"]


def test_mail_to_oneself_has_no_reply_to() -> None:
    with patch("app.mail.system_mail.smtplib.SMTP") as cls:
        send_system_mail("K@techomato.com", "s", "t", "<p>t</p>", reply_to="k@techomato.com")
    assert cls.return_value.__enter__.return_value.send_message.call_args[0][0]["Reply-To"] is None


async def test_preview_is_the_real_letter(client: AsyncClient, outbox: FakeOutbox) -> None:
    await as_admin(client, outbox)
    body = (await client.get(URL + "/preview")).json()
    assert body["from"] == "Techomato Email <no-reply@techomato.com>"
    assert body["reply_to"].endswith("@techomato.com") and body["subject"] == "Techomato Email is live"
    assert "Founder and Tech Admin<br>Techomato" in body["html"]


async def test_launch_sends_are_capped_per_admin_per_day(client: AsyncClient, outbox: FakeOutbox) -> None:
    await as_admin(client, outbox)
    for _ in range(5):
        assert (await client.post(URL, json={"recipients": ["a@example.org"]})).status_code == 202
    assert (await client.post(URL, json={"recipients": ["a@example.org"]})).status_code == 429


def test_worker_drops_emails_of_removed_templates() -> None:
    from app.worker import tasks
    fake_redis = MagicMock()
    fake_redis.exists.return_value = 0
    with patch.object(tasks.redis.Redis, "from_url", return_value=fake_redis), \
         patch.object(tasks, "send_system_mail") as send:
        result = tasks.send_system_email.apply(args=("verify_email", "j@example.org", {}), task_id="t-old")
    assert result.result is None and send.call_count == 0
