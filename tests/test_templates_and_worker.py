import re
from unittest.mock import MagicMock, patch

from app.mail.templates import render
from app.worker import tasks


def test_templates_escape_html_context() -> None:
    subject, text, html = render("account_ready", {"name": "<script>x</script>", "address": "a@techomato.com",
                                                   "link": "http://app.test/activate?token=abc", "hours": 24})
    assert subject == "Your Techomato Email account is ready"
    assert "<script>" in text  # plain text is not HTML
    assert "<script>" not in html and "&lt;script&gt;" in html
    assert html.count('href="http://app.test/activate?token=abc"') == 2  # button + paste-able fallback
    assert ">Set up your account</a>" in html and "/email/header.png" in html


def test_templates_support_dark_mode() -> None:
    _, _, html = render("password_changed", {"name": "J", "address": "j@techomato.com", "link": "http://x/login"})
    assert '<meta name="color-scheme" content="light dark">' in html
    assert "@media (prefers-color-scheme:dark){" in html and ".t-h{color:#f4f5f6!important}" in html
    assert '<h1 class="m-h1 t-h" style=' in html  # headline text flips to light
    assert 'class="t-card" style="max-width:600px' in html  # card background flips to dark
    assert 'class="t-bg" style="background:#eceff2' in html  # inline light colours stay the default


def test_templates_fit_phones_and_outlook() -> None:
    _, _, html = render("launch", {"name": "K", "email": "k@techomato.com", "reply_to": "k@techomato.com",
                                   "app_url": "https://email.techomato.com"})
    assert '<html lang="en">' in html and "<title>Techomato Email is live</title>" in html
    assert "@media (max-width:480px){" in html and '<td class="m-pad t-b" style=' in html  # own + dark classes merged
    assert html.count('class="m-col t-tile"') == 4  # the card is the cell, so a row's cards match in height
    assert '<!--[if mso]><table role="presentation" width="600"' in html and "mso-hide:all" in html
    assert not re.search(r"<[^>]*\sclass=[^>]*\sclass=", html)  # never two class attributes on one tag
    # Outlook's attribute selectors get a <style> of their own, so Gmail can't drop the phone/dark rules with them.
    blocks = re.findall(r"<style>(.*?)</style>", html)
    assert [b for b in blocks if "[data-ogsc]" in b and ("@media" in b or ":root" in b)] == []
    assert any(b.startswith("@media (max-width:480px)") for b in blocks)


def test_send_system_email_is_idempotent_per_task() -> None:
    fake_redis = MagicMock()
    fake_redis.exists.side_effect = [0, 1]
    with patch.object(tasks.redis.Redis, "from_url", return_value=fake_redis), \
         patch.object(tasks, "send_system_mail", return_value="<id@techomato.com>") as send:
        ctx = {"name": "J", "address": "j@techomato.com", "link": "http://x/login"}
        tasks.send_system_email.apply(args=("password_changed", "j@example.org", ctx), task_id="t-1")
        tasks.send_system_email.apply(args=("password_changed", "j@example.org", ctx), task_id="t-1")  # redelivery
    assert send.call_count == 1
    fake_redis.set.assert_called_once()
