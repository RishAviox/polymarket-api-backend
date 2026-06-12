"""
Async cache layer backed by Redis, with a transparent in-process fallback.

Design goals
------------
* **Never break the app.** If Redis is missing/unreachable, every call silently falls
  back to a small in-memory dict (and, failing that, just behaves as a cache miss).
  The expensive function still runs — you only lose the speed-up, never correctness.
* **Shared across workers.** With Redis, all uvicorn workers/processes share one cache
  (the old per-process dicts did not), so a profile cached by one worker is served by all.
* **Simple JSON values.** Stored as JSON so anything the API already returns (dicts,
  lists, numbers, strings) round-trips. `default=str` covers stray Decimals/datetimes.

Usage:
    from app.core.cache import cache_get_json, cache_set_json, cached_json

    data = await cache_get_json(key)
    if data is None:
        data = await expensive()
        await cache_set_json(key, data, ttl=120)

    # or as a wrapper:
    data = await cached_json(key, ttl=120, producer=lambda: expensive())
"""

import json
import time
from typing import Any, Awaitable, Callable, Optional

from app.core.config import settings

try:  # redis is optional — fall back gracefully if not installed
    import redis.asyncio as aioredis
except Exception:  # pragma: no cover
    aioredis = None

# Module state
_redis = None
_redis_disabled = False           # set True after a connection failure so we stop retrying every call
_mem: dict[str, tuple[float, Any]] = {}   # fallback: key -> (expiry_epoch, value)
_MEM_MAX_KEYS = 2000              # cap so the fallback can't grow unbounded


async def _get_redis():
    """Return a connected redis client, or None if unavailable (then we use memory)."""
    global _redis, _redis_disabled
    if not settings.CACHE_ENABLED or aioredis is None or _redis_disabled or not settings.REDIS_URL:
        return None
    if _redis is None:
        try:
            _redis = aioredis.from_url(
                settings.REDIS_URL,
                decode_responses=True,
                socket_connect_timeout=2,
                socket_timeout=2,
            )
            await _redis.ping()
        except Exception as e:
            # Redis configured but not reachable — disable for this process and use memory.
            print(f"[cache] Redis unavailable ({e}); falling back to in-memory cache")
            _redis = None
            _redis_disabled = True
            return None
    return _redis


def _mem_get(key: str) -> Optional[Any]:
    item = _mem.get(key)
    if not item:
        return None
    if item[0] > time.time():
        return item[1]
    _mem.pop(key, None)  # expired
    return None


def _mem_set(key: str, value: Any, ttl: int) -> None:
    if len(_mem) >= _MEM_MAX_KEYS:
        # drop the soonest-to-expire entries to make room (cheap eviction)
        for k in sorted(_mem, key=lambda k: _mem[k][0])[: _MEM_MAX_KEYS // 10 or 1]:
            _mem.pop(k, None)
    _mem[key] = (time.time() + ttl, value)


async def cache_get_json(key: str) -> Optional[Any]:
    """Return the cached value for `key`, or None on miss/any error."""
    r = await _get_redis()
    if r is not None:
        try:
            raw = await r.get(key)
            return json.loads(raw) if raw is not None else None
        except Exception:
            pass  # fall through to memory / miss
    return _mem_get(key)


async def cache_set_json(key: str, value: Any, ttl: int) -> None:
    """Cache `value` under `key` for `ttl` seconds. Best-effort; never raises."""
    r = await _get_redis()
    if r is not None:
        try:
            await r.set(key, json.dumps(value, default=str), ex=ttl)
            return
        except Exception:
            pass  # fall through to memory
    _mem_set(key, value, ttl)


async def cache_delete(key: str) -> None:
    """Invalidate a key in both Redis and memory. Best-effort."""
    r = await _get_redis()
    if r is not None:
        try:
            await r.delete(key)
        except Exception:
            pass
    _mem.pop(key, None)


async def cached_json(key: str, ttl: int, producer: Callable[[], Awaitable[Any]]) -> Any:
    """Return cached value for `key`, else run `producer()`, cache it, and return it.

    `producer` is a zero-arg async callable. The result is cached only if it is truthy
    (so we don't cache empty/None error results).
    """
    hit = await cache_get_json(key)
    if hit is not None:
        return hit
    value = await producer()
    if value:
        await cache_set_json(key, value, ttl)
    return value
