from __future__ import annotations

import logging
import time
from threading import Lock
from typing import Any

from app.core.config import get_settings

try:
    import redis
except ImportError:
    redis = None

logger = logging.getLogger("pulsefit.api.auth_security")


class TokenRevocationStore:
    """Redis-backed access-token revocation and account lockout store with in-memory fallback."""

    def __init__(self, retry_cooldown_seconds: float = 30.0) -> None:
        self._retry_cooldown = retry_cooldown_seconds
        self._client: Any = None
        self._redis_available: bool | None = None
        self._last_failure_at: float = 0.0
        self._lock = Lock()
        # In-memory fallback state
        self._revoked_jtis: dict[str, float] = {}
        self._revoked_user_cutoff_ms: dict[str, tuple[int, float]] = {}
        self._login_failures: dict[str, list[float]] = {}
        self._login_lockouts: dict[str, float] = {}

    def _is_redis_enabled(self) -> bool:
        return bool(get_settings().rate_limit_redis_enabled) and bool(redis)

    def _get_client(self) -> Any:
        if not self._is_redis_enabled():
            return None
        now = time.monotonic()
        if self._redis_available is False and (now - self._last_failure_at) < self._retry_cooldown:
            return None
        if self._client is None:
            url = get_settings().redis_url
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
                logger.warning("Redis auth-security store unavailable (%s); using in-memory fallback.", exc)
                self._client = None
                self._redis_available = False
                self._last_failure_at = now
                return None
        elif self._redis_available is False:
            try:
                self._client.ping()
                self._redis_available = True
            except Exception:
                self._last_failure_at = now
                return None
        return self._client

    def _mark_failure(self, exc: Exception, op: str) -> None:
        logger.warning("Redis auth-security %s failed (%s); falling back to in-memory.", op, exc)
        self._redis_available = False
        self._last_failure_at = time.monotonic()

    def revoke_jti(self, jti: str, ttl_seconds: int) -> None:
        if not jti or ttl_seconds <= 0:
            return
        client = self._get_client()
        if client is not None:
            try:
                client.set(f"pulsefit:revoked:jti:{jti}", "1", ex=int(ttl_seconds))
            except Exception as exc:
                self._mark_failure(exc, "revoke_jti")
        with self._lock:
            self._revoked_jtis[jti] = time.monotonic() + ttl_seconds

    def is_jti_revoked(self, jti: str | None) -> bool:
        if not jti:
            return False
        client = self._get_client()
        if client is not None:
            try:
                if client.exists(f"pulsefit:revoked:jti:{jti}"):
                    return True
            except Exception as exc:
                self._mark_failure(exc, "is_jti_revoked")
        with self._lock:
            exp = self._revoked_jtis.get(jti)
            if exp is None:
                return False
            if time.monotonic() > exp:
                self._revoked_jtis.pop(jti, None)
                return False
            return True

    def revoke_user_before(self, user_id: str, cutoff_ms: int, ttl_seconds: int) -> None:
        if not user_id or ttl_seconds <= 0:
            return
        client = self._get_client()
        if client is not None:
            try:
                key = f"pulsefit:revoked:user:{user_id}"
                existing = client.get(key)
                effective_cutoff = max(int(cutoff_ms), int(existing)) if existing is not None else int(cutoff_ms)
                client.set(key, str(effective_cutoff), ex=int(ttl_seconds))
            except Exception as exc:
                self._mark_failure(exc, "revoke_user_before")
        with self._lock:
            prev = self._revoked_user_cutoff_ms.get(user_id)
            effective = max(int(cutoff_ms), prev[0]) if prev is not None else int(cutoff_ms)
            self._revoked_user_cutoff_ms[user_id] = (effective, time.monotonic() + ttl_seconds)

    def is_user_token_revoked(
        self,
        user_id: str,
        iat_epoch: float | int | None,
        iat_ms: int | None = None,
    ) -> bool:
        if not user_id:
            return False
        if iat_ms is not None:
            token_ms = int(iat_ms)
        elif iat_epoch is not None:
            token_ms = int(float(iat_epoch) * 1000)
        else:
            return False

        cutoff_ms: int | None = None
        client = self._get_client()
        if client is not None:
            try:
                raw = client.get(f"pulsefit:revoked:user:{user_id}")
                if raw is not None:
                    cutoff_ms = int(raw)
            except Exception as exc:
                self._mark_failure(exc, "is_user_token_revoked")

        if cutoff_ms is None:
            with self._lock:
                entry = self._revoked_user_cutoff_ms.get(user_id)
                if entry is not None:
                    if time.monotonic() > entry[1]:
                        self._revoked_user_cutoff_ms.pop(user_id, None)
                    else:
                        cutoff_ms = entry[0]

        if cutoff_ms is None:
            return False
        return token_ms <= cutoff_ms

    def get_login_lockout_remaining(self, account_key: str) -> int:
        if not account_key:
            return 0
        client = self._get_client()
        if client is not None:
            try:
                ttl = int(client.ttl(f"pulsefit:lockout:acct:{account_key}"))
                if ttl > 0:
                    return ttl
            except Exception as exc:
                self._mark_failure(exc, "get_login_lockout_remaining")
        with self._lock:
            until = self._login_lockouts.get(account_key)
            if until is None:
                return 0
            rem = until - time.monotonic()
            if rem <= 0:
                self._login_lockouts.pop(account_key, None)
                return 0
            return max(1, int(rem))

    def record_login_failure(
        self,
        account_key: str,
        *,
        max_attempts: int = 5,
        window_seconds: int = 900,
        lockout_seconds: int = 900,
    ) -> int:
        if not account_key:
            return 0
        client = self._get_client()
        if client is not None:
            try:
                fail_key = f"pulsefit:lockout:fail:{account_key}"
                count = int(client.incr(fail_key))
                if count == 1:
                    client.expire(fail_key, int(window_seconds))
                if count >= max_attempts:
                    client.set(f"pulsefit:lockout:acct:{account_key}", "1", ex=int(lockout_seconds))
                    return lockout_seconds
                return 0
            except Exception as exc:
                self._mark_failure(exc, "record_login_failure")

        now = time.monotonic()
        with self._lock:
            attempts = [ts for ts in self._login_failures.get(account_key, []) if now - ts <= window_seconds]
            attempts.append(now)
            self._login_failures[account_key] = attempts
            if len(attempts) >= max_attempts:
                self._login_lockouts[account_key] = now + lockout_seconds
                return lockout_seconds
            return 0

    def reset_login_failures(self, account_key: str) -> None:
        if not account_key:
            return
        client = self._get_client()
        if client is not None:
            try:
                client.delete(
                    f"pulsefit:lockout:fail:{account_key}",
                    f"pulsefit:lockout:acct:{account_key}",
                )
            except Exception as exc:
                self._mark_failure(exc, "reset_login_failures")
        with self._lock:
            self._login_failures.pop(account_key, None)
            self._login_lockouts.pop(account_key, None)

    def clear_in_memory(self) -> None:
        with self._lock:
            self._revoked_jtis.clear()
            self._revoked_user_cutoff_ms.clear()
            self._login_failures.clear()
            self._login_lockouts.clear()
        self._client = None
        self._redis_available = None
        self._last_failure_at = 0.0


token_revocation_store = TokenRevocationStore()
