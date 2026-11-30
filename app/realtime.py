"""Per-user event bus: anything (API, worker, IDLE watchers) publishes to Redis channel user:<id>, and every
WebSocket that user has open — in any API process — relays it to the browser."""

import json
import uuid
from typing import Any

import redis

from app.core.config import get_settings


def channel(user_id: uuid.UUID | str) -> str:
    return f"user:{user_id}"


def publish(user_id: uuid.UUID | str, event: dict[str, Any]) -> None:
    """Fire-and-forget from sync code (worker, watcher threads). Losing an event only delays a refresh."""
    try:
        client = redis.Redis.from_url(get_settings().redis_url)
        client.publish(channel(user_id), json.dumps(event))
        client.close()
    except redis.RedisError:
        pass
