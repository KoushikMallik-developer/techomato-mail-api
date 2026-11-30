from unittest.mock import MagicMock, patch

from app.mail.templates import render
from app.worker import tasks


def test_templates_escape_html_context() -> None:
    subject, text, html = render("verify_email", {"name": "<script>x</script>", "address": "a@techomato.com",
                                                  "link": "http://app.test/verify-email?token=abc", "hours": 24})
    assert subject == "Verify your TMail recovery email"
    assert "<script>" in text  # plain text is not HTML
    assert "<script>" not in html and "&lt;script&gt;" in html
    assert 'href="http://app.test/verify-email?token=abc"' in html


def test_send_system_email_is_idempotent_per_task() -> None:
    fake_redis = MagicMock()
    fake_redis.exists.side_effect = [0, 1]
    with patch.object(tasks.redis.Redis, "from_url", return_value=fake_redis), \
         patch.object(tasks, "send_system_mail", return_value="<id@techomato.com>") as send:
        ctx = {"name": "J", "address": "j@techomato.com", "link": "http://x/login"}
        tasks.send_system_email.apply(args=("welcome", "j@example.org", ctx), task_id="t-1")
        tasks.send_system_email.apply(args=("welcome", "j@example.org", ctx), task_id="t-1")  # redelivery
    assert send.call_count == 1
    fake_redis.set.assert_called_once()
