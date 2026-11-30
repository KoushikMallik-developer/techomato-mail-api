"""Fixed-window rate limiting on Redis."""

from redis.asyncio import Redis

from app.core.errors import RateLimited


async def hit(redis: Redis, key: str, limit: int, window_seconds: int) -> int:
    """Count one hit; raise RateLimited once `limit` is exceeded within the window."""
    full_key = f"rl:{key}"
    async with redis.pipeline(transaction=True) as pipe:
        count, _ = await pipe.incr(full_key).expire(full_key, window_seconds, nx=True).execute()
    if count > limit:
        ttl = await redis.ttl(full_key)
        raise RateLimited("Too many attempts. Please try again later.",
                          headers={"Retry-After": str(max(ttl, 1))})
    return int(count)


async def count(redis: Redis, key: str) -> int:
    return int(await redis.get(f"rl:{key}") or 0)


async def reset(redis: Redis, key: str) -> None:
    await redis.delete(f"rl:{key}")
