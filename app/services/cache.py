from __future__ import annotations

import json
import logging
import time
from typing import Any

from app.core.config import get_settings

try:
    import redis
except ImportError:
    redis = None

logger = logging.getLogger("pulsefit.api.cache")


class CacheService:
    """Centralized Redis JSON cache with circuit-breaker fail-open behavior."""

    def __init__(
        self,
        redis_url: str | None = None,
        enable_redis: bool | None = None,
        retry_cooldown_seconds: float = 30.0,
    ) -> None:
        self._redis_url_override = redis_url
        self._enabled_override = enable_redis
        self._retry_cooldown = retry_cooldown_seconds
        self._client: Any = None
        self._redis_available: bool | None = None
        self._last_failure_at: float = 0.0

    def _is_enabled(self) -> bool:
        if self._enabled_override is not None:
            return bool(self._enabled_override) and bool(redis)
        return bool(get_settings().cache_redis_enabled) and bool(redis)

    def _get_client(self) -> Any:
        if not self._is_enabled():
            return None
        now = time.monotonic()
        if self._redis_available is False and (now - self._last_failure_at) < self._retry_cooldown:
            return None
        if self._client is None:
            url = self._redis_url_override or get_settings().redis_url
            if not url or not redis:
                return None
            try:
                client = redis.Redis.from_url(
                    url,
                    socket_timeout=1.0,
                    socket_connect_timeout=1.0,
                    decode_responses=True,
                )
                client.ping()
                self._client = client
                self._redis_available = True
            except Exception as exc:
                logger.warning("Redis cache unavailable (%s); failing open.", exc)
                self._client = None
                self._redis_available = False
                self._last_failure_at = now
                return None
        elif self._redis_available is False:
            try:
                self._client.ping()
                self._redis_available = True
                logger.info("Redis cache connection restored.")
            except Exception as exc:
                logger.warning("Redis cache recovery check failed (%s).", exc)
                self._last_failure_at = now
                return None
        return self._client

    def _mark_failure(self, exc: Exception, operation: str) -> None:
        logger.warning("Redis cache %s failed (%s); failing open.", operation, exc)
        self._redis_available = False
        self._last_failure_at = time.monotonic()

    def ping(self) -> bool:
        client = self._get_client()
        if client is None:
            return False
        try:
            return bool(client.ping())
        except Exception as exc:
            self._mark_failure(exc, "ping")
            return False

    def get_json(self, key: str) -> Any | None:
        client = self._get_client()
        if client is None:
            return None
        try:
            raw = client.get(key)
            if raw is None:
                return None
            return json.loads(raw)
        except Exception as exc:
            self._mark_failure(exc, "get")
            return None

    def set_json(self, key: str, value: Any, ttl_seconds: int) -> bool:
        client = self._get_client()
        if client is None:
            return False
        try:
            payload = json.dumps(value, separators=(",", ":"), default=str)
            client.set(key, payload, ex=max(1, int(ttl_seconds)))
            return True
        except Exception as exc:
            self._mark_failure(exc, "set")
            return False

    def delete(self, *keys: str) -> int:
        if not keys:
            return 0
        client = self._get_client()
        if client is None:
            return 0
        try:
            return int(client.delete(*keys) or 0)
        except Exception as exc:
            self._mark_failure(exc, "delete")
            return 0

    def delete_prefix(self, prefix: str) -> int:
        client = self._get_client()
        if client is None:
            return 0
        try:
            keys = list(client.scan_iter(match=f"{prefix}*", count=200))
            if not keys:
                return 0
            return int(client.delete(*keys) or 0)
        except Exception as exc:
            self._mark_failure(exc, "delete_prefix")
            return 0

    def memory_stats(self) -> dict[str, Any]:
        if not self._is_enabled():
            return {
                "enabled": False,
                "connected": False,
                "used_memory_bytes": None,
                "used_memory_human": None,
                "maxmemory_bytes": None,
                "evicted_keys": None,
            }
        client = self._get_client()
        if client is None:
            return {
                "enabled": True,
                "connected": False,
                "used_memory_bytes": None,
                "used_memory_human": None,
                "maxmemory_bytes": None,
                "evicted_keys": None,
            }
        try:
            mem = client.info("memory") or {}
            stats = client.info("stats") or {}
            return {
                "enabled": True,
                "connected": True,
                "used_memory_bytes": mem.get("used_memory"),
                "used_memory_human": mem.get("used_memory_human"),
                "maxmemory_bytes": mem.get("maxmemory"),
                "evicted_keys": stats.get("evicted_keys"),
            }
        except Exception as exc:
            self._mark_failure(exc, "memory_stats")
            return {
                "enabled": True,
                "connected": False,
                "used_memory_bytes": None,
                "used_memory_human": None,
                "maxmemory_bytes": None,
                "evicted_keys": None,
            }

    def reset_state(self) -> None:
        self._client = None
        self._redis_available = None
        self._last_failure_at = 0.0


cache_service = CacheService()


def reset_cache_state() -> None:
    cache_service.reset_state()
