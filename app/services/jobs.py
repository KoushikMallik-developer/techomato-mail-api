import uuid
from typing import Protocol


class JobQueue(Protocol):
    def provision_mailbox(self, user_id: uuid.UUID) -> None: ...
    def sync_mailbox_password(self, user_id: uuid.UUID) -> None: ...
    def disable_mailbox(self, user_id: uuid.UUID) -> None: ...
    def enable_mailbox(self, user_id: uuid.UUID) -> None: ...
    def submit_message(self, message_id: uuid.UUID, delay: int) -> None: ...
    def run_rules(self, user_id: uuid.UUID) -> None: ...


class CeleryJobs:
    """Enqueue only after the PostgreSQL commit, so workers always see the committed state."""

    def provision_mailbox(self, user_id: uuid.UUID) -> None:
        from app.worker.tasks import provision_mailbox

        provision_mailbox.delay(str(user_id))

    def sync_mailbox_password(self, user_id: uuid.UUID) -> None:
        from app.worker.tasks import sync_mailbox_password

        sync_mailbox_password.delay(str(user_id))

    def disable_mailbox(self, user_id: uuid.UUID) -> None:
        from app.worker.tasks import disable_mailbox

        disable_mailbox.delay(str(user_id))

    def enable_mailbox(self, user_id: uuid.UUID) -> None:
        from app.worker.tasks import enable_mailbox

        enable_mailbox.delay(str(user_id))

    def submit_message(self, message_id: uuid.UUID, delay: int) -> None:
        from app.worker.tasks import submit_message

        submit_message.apply_async((str(message_id),), countdown=delay)

    def run_rules(self, user_id: uuid.UUID) -> None:
        from app.worker.tasks import apply_rules

        apply_rules.delay(str(user_id), True)


def get_jobs() -> JobQueue:
    return CeleryJobs()
