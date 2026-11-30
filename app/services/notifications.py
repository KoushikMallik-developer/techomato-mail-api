from typing import Any, Protocol


class EmailOutbox(Protocol):
    def send(self, template: str, to: str, context: dict[str, Any]) -> None: ...


class CeleryOutbox:
    """Hands system email to the Celery worker; HTTP requests never wait on SMTP."""

    def send(self, template: str, to: str, context: dict[str, Any]) -> None:
        if not to:  # accounts linked to an existing mailbox start without a recovery email
            return
        from app.worker.tasks import send_system_email  # imported lazily: keeps Celery out of API import time

        send_system_email.delay(template, to, context)


def get_outbox() -> EmailOutbox:
    return CeleryOutbox()
