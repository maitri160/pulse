"""Cache the ranked feed in Redis for 60 s.

Every visitor sees the same top 30, so the first request in a minute computes it and the
rest read one Redis key instead of running the ranking query. The feed is ~5 ms today; the
point is that load on Postgres stays at ~1 query a minute however many people open the
page. (This is "cache-aside": the app checks the cache, and on a miss computes and stores.)

Redis is a speed-up, never a requirement: if it's down, compute the feed and carry on.
Read later: https://redis.io/docs/latest/develop/clients/client-side-caching/
"""

import logging
from collections.abc import Callable
from typing import Protocol

import redis

from app.config import settings

logger = logging.getLogger(__name__)

FEED_TTL_SECONDS = 60  # a summary or new story shows up at most a minute late


class Cache(Protocol):
    """The two Redis commands we use. Tests pass a dict-backed fake instead."""

    def get(self, key: str) -> bytes | None: ...

    def setex(self, key: str, seconds: int, value: str) -> object: ...


# Short timeouts: a slow or dead Redis must not make the page slow.
redis_cache = redis.Redis.from_url(settings.redis_url, socket_connect_timeout=1, socket_timeout=1)


def cached(cache: Cache, key: str, ttl: int, compute: Callable[[], str]) -> str:
    """Return the value stored under `key`, or compute it, store it for `ttl` s and return it.

    Known trade-off ("cache stampede"): when the key expires, requests arriving in the same
    instant all compute it. Harmless for a 5 ms query; a lock would fix it at real scale.
    """
    try:
        hit = cache.get(key)
    except redis.RedisError as e:
        logger.warning("cache read failed, computing instead: %s", e)
        return compute()  # don't try to write to a Redis we just failed to read
    if hit is not None:
        return hit.decode()
    value = compute()
    try:
        cache.setex(key, ttl, value)
    except redis.RedisError as e:
        logger.warning("cache write failed: %s", e)
    return value
