from celery import Celery

from app.core.config import get_settings
from app.core.logging import configure_logging

settings = get_settings()
configure_logging(settings.log_level)

celery_app = Celery("email", broker=settings.celery_broker_url or settings.redis_url,
                    backend=settings.redis_url, include=["app.worker.tasks"])
celery_app.conf.update(
    task_acks_late=True,  # a crashed worker hands the task back instead of losing it
    task_reject_on_worker_lost=True,
    worker_prefetch_multiplier=1,
    task_serializer="json",
    accept_content=["json"],
    result_expires=3600,
    worker_hijack_root_logger=False,
    broker_connection_retry_on_startup=True,
    beat_schedule={
        "purge-expired-tokens": {"task": "app.worker.tasks.purge_expired", "schedule": 3600.0},
        "requeue-stuck-provisioning": {"task": "app.worker.tasks.requeue_stuck_provisioning", "schedule": 600.0},
        "requeue-lost-sends": {"task": "app.worker.tasks.requeue_lost_sends", "schedule": 600.0},
        "apply-inbox-rules": {"task": "app.worker.tasks.apply_rules_for_everyone", "schedule": 60.0},
    },
)
