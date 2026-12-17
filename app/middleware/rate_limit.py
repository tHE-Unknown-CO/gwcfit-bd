import hashlib
import ipaddress
import json
import logging
import secrets
import time
from collections import defaultdict, deque
from typing import NamedTuple

from starlette.middleware.base import BaseHTTPMiddleware
from starlette.requests import Request
from starlette.responses import JSONResponse, Response

from app.auth.jwt import decode_token
from app.core.config import get_settings
from app.middleware.request_context import get_request_id

try:
    import redis
except ImportError:
    redis = None

logger = logging.getLogger("pulsefit.api.rate_limit")


def clean_ip_str(ip_str: str) -> str:
    cleaned = ip_str.strip()
    if cleaned.startswith("[") and "]" in cleaned:
        cleaned = cleaned[1:].split("]")[0]
    elif ":" in cleaned and cleaned.count(":") == 1:
        cleaned = cleaned.split(":")[0]
    return cleaned.strip()


def parse_trusted_proxies(
    trusted_proxies: list[str],
) -> list[ipaddress.IPv4Network | ipaddress.IPv6Network]:
    networks: list[ipaddress.IPv4Network | ipaddress.IPv6Network] = []
    for item in trusted_proxies:
        entry = item.strip()
        if not entry:
            continue
        if entry.lower() == "localhost":
            networks.append(ipaddress.ip_network("127.0.0.1/32"))
            networks.append(ipaddress.ip_network("::1/128"))
            continue
        try:
            networks.append(ipaddress.ip_network(entry, strict=False))
        except ValueError:
            logger.warning("Invalid trusted proxy network ignored: %s", entry)
    return networks


def is_ip_trusted(
    ip_str: str,
    trusted_networks: list[ipaddress.IPv4Network | ipaddress.IPv6Network],
) -> bool:
    clean = clean_ip_str(ip_str)
    try:
        ip_obj = ipaddress.ip_address(clean)
    except ValueError:
        return False
    return any(
        ip_obj.version == net.version and ip_obj in net
        for net in trusted_networks
    )


def extract_client_ip(
    request: Request,
    trusted_networks: list[ipaddress.IPv4Network | ipaddress.IPv6Network],
) -> str:
    """
    Extract the real client IP address securely.

    Anti-spoofing logic:
    - If the direct peer connection (request.client.host) is not a trusted proxy,
      we use request.client.host directly and ignore all forwarded headers.
    - If the direct peer IS a trusted proxy, we traverse X-Forwarded-For from
      right to left (reverse order) to find the first untrusted IP in the proxy chain.
    - If X-Forwarded-For is missing or yields no untrusted IP, we check X-Real-IP.
    - If no untrusted forwarded IP is found, fallback to request.client.host.
    """
    peer_host = request.client.host if request.client else None
    if not peer_host:
        return "unknown"

    peer_host = peer_host.strip()
    if not is_ip_trusted(peer_host, trusted_networks):
        return peer_host

    xff = request.headers.get("x-forwarded-for")
    if xff:
        parts = [p.strip() for p in xff.split(",") if p.strip()]
        for part in reversed(parts):
            clean_part = clean_ip_str(part)
            try:
                ip_obj = ipaddress.ip_address(clean_part)
            except ValueError:
                continue
            if not is_ip_trusted(clean_part, trusted_networks):
                return str(ip_obj)

    x_real_ip = request.headers.get("x-real-ip")
    if x_real_ip:
        clean_real = clean_ip_str(x_real_ip)
        try:
            real_ip_obj = ipaddress.ip_address(clean_real)
            if not is_ip_trusted(clean_real, trusted_networks):
                return str(real_ip_obj)
        except ValueError:
            pass

    return peer_host


def hash_identifier(value: str) -> str:
    """Hash sensitive identifiers (e.g. email, invitation tokens) before using as cache keys."""
    normalized = value.strip().lower()
    return hashlib.sha256(normalized.encode("utf-8")).hexdigest()[:16]


class RateLimitResult(NamedTuple):
    allowed: bool
    remaining: int
    retry_after: int
    limit: int


class InMemoryRateLimitBackend:
    """In-memory sliding window rate-limiter using double-ended queues."""

    def __init__(self, max_buckets: int = 10_000):
        self.max_buckets = max_buckets
        self.requests: dict[str, deque[float]] = defaultdict(deque)
        self.last_seen: dict[str, float] = {}
        self.blocked_until: dict[str, float] = {}

    def acquire(self, key: str, limit: int, window_seconds: float) -> RateLimitResult:
        now = time.monotonic()
        if key not in self.requests and len(self.requests) >= self.max_buckets:
            oldest_key = min(self.last_seen, key=self.last_seen.__getitem__)
            self.requests.pop(oldest_key, None)
            self.last_seen.pop(oldest_key, None)

        self.last_seen[key] = now
        window = self.requests[key]

        while window and now - window[0] > window_seconds:
            window.popleft()

        if len(window) >= limit:
            retry_after = max(1, int(window_seconds - (now - window[0])))
            return RateLimitResult(allowed=False, remaining=0, retry_after=retry_after, limit=limit)

        window.append(now)
        remaining = max(0, limit - len(window))
        return RateLimitResult(allowed=True, remaining=remaining, retry_after=0, limit=limit)

    def check_only(self, key: str, limit: int, window_seconds: float) -> RateLimitResult:
        now = time.monotonic()
        window = self.requests.get(key)
        if not window:
            return RateLimitResult(allowed=True, remaining=limit, retry_after=0, limit=limit)

        while window and now - window[0] > window_seconds:
            window.popleft()

        if len(window) >= limit:
            retry_after = max(1, int(window_seconds - (now - window[0])))
            return RateLimitResult(allowed=False, remaining=0, retry_after=retry_after, limit=limit)

        remaining = max(0, limit - len(window))
        return RateLimitResult(allowed=True, remaining=remaining, retry_after=0, limit=limit)

    def record_event(self, key: str, window_seconds: float) -> None:
        now = time.monotonic()
        self.requests[key].append(now)
        self.last_seen[key] = now

    def reset(self, key: str) -> None:
        self.requests.pop(key, None)
        self.last_seen.pop(key, None)
        self.blocked_until.pop(key, None)

    def set_block(self, key: str, duration_seconds: int) -> None:
        if duration_seconds <= 0:
            return
        now = time.monotonic()
        if key not in self.blocked_until and len(self.blocked_until) >= self.max_buckets:
            oldest_key = min(self.blocked_until, key=self.blocked_until.__getitem__)
            self.blocked_until.pop(oldest_key, None)
        self.blocked_until[key] = max(self.blocked_until.get(key, 0.0), now + duration_seconds)

    def get_block_remaining(self, key: str) -> int:
        until = self.blocked_until.get(key)
        if until is None:
            return 0
        remaining = until - time.monotonic()
        if remaining <= 0:
            self.blocked_until.pop(key, None)
            return 0
        return max(1, int(remaining))

    def clear(self) -> None:
        self.requests.clear()
        self.last_seen.clear()
        self.blocked_until.clear()


REDIS_SLIDING_WINDOW_ACQUIRE_LUA = """
local key = KEYS[1]
local now = tonumber(ARGV[1])
local window = tonumber(ARGV[2])
local limit = tonumber(ARGV[3])
local req_id = ARGV[4]

local clear_before = now - window
redis.call('ZREMRANGEBYSCORE', key, '-inf', clear_before)
local current_count = redis.call('ZCARD', key)

if current_count < limit then
    redis.call('ZADD', key, now, req_id)
    redis.call('EXPIRE', key, math.ceil(window) + 5)
    return {1, limit - current_count - 1, 0}
else
    local oldest = redis.call('ZRANGE', key, 0, 0, 'WITHSCORES')
    local retry_after = math.ceil(window)
    if #oldest > 1 then
        local oldest_time = tonumber(oldest[2])
        retry_after = math.max(1, math.ceil(window - (now - oldest_time)))
    end
    return {0, 0, retry_after}
end
"""

REDIS_SLIDING_WINDOW_CHECK_LUA = """
local key = KEYS[1]
local now = tonumber(ARGV[1])
local window = tonumber(ARGV[2])
local limit = tonumber(ARGV[3])

local clear_before = now - window
redis.call('ZREMRANGEBYSCORE', key, '-inf', clear_before)
local current_count = redis.call('ZCARD', key)

if current_count < limit then
    return {1, limit - current_count, 0}
else
    local oldest = redis.call('ZRANGE', key, 0, 0, 'WITHSCORES')
    local retry_after = math.ceil(window)
    if #oldest > 1 then
        local oldest_time = tonumber(oldest[2])
        retry_after = math.max(1, math.ceil(window - (now - oldest_time)))
    end
    return {0, 0, retry_after}
end
"""


class RedisRateLimitBackend:
    """Atomic Redis sliding-window rate-limiter using Lua scripts."""

    def __init__(self, redis_url: str):
        if not redis:
            raise RuntimeError("redis package is not installed.")
        self.client = redis.Redis.from_url(
            redis_url,
            socket_timeout=1.0,
            socket_connect_timeout=1.0,
            decode_responses=False,
        )
        self._acquire_script = self.client.register_script(REDIS_SLIDING_WINDOW_ACQUIRE_LUA)
        self._check_script = self.client.register_script(REDIS_SLIDING_WINDOW_CHECK_LUA)

    def ping(self) -> bool:
        return bool(self.client.ping())

    def acquire(self, key: str, limit: int, window_seconds: float) -> RateLimitResult:
        now = time.time()
        req_id = f"{now}_{secrets.token_hex(4)}"
        redis_key = f"pulsefit:rl:{key}"
        res = self._acquire_script(keys=[redis_key], args=[now, window_seconds, limit, req_id])
        allowed = bool(res[0])
        remaining = int(res[1])
        retry_after = int(res[2])
        return RateLimitResult(allowed=allowed, remaining=remaining, retry_after=retry_after, limit=limit)

    def check_only(self, key: str, limit: int, window_seconds: float) -> RateLimitResult:
        now = time.time()
        redis_key = f"pulsefit:rl:{key}"
        res = self._check_script(keys=[redis_key], args=[now, window_seconds, limit])
        allowed = bool(res[0])
        remaining = int(res[1])
        retry_after = int(res[2])
        return RateLimitResult(allowed=allowed, remaining=remaining, retry_after=retry_after, limit=limit)

    def record_event(self, key: str, window_seconds: float) -> None:
        now = time.time()
        req_id = f"{now}_{secrets.token_hex(4)}"
        redis_key = f"pulsefit:rl:{key}"
        pipe = self.client.pipeline()
        pipe.zadd(redis_key, {req_id: now})
        pipe.expire(redis_key, int(window_seconds) + 5)
        pipe.execute()

    def reset(self, key: str) -> None:
        redis_key = f"pulsefit:rl:{key}"
        block_key = f"pulsefit:rl:block:{key}"
        self.client.delete(redis_key, block_key)

    def set_block(self, key: str, duration_seconds: int) -> None:
        if duration_seconds <= 0:
            return
        block_key = f"pulsefit:rl:block:{key}"
        self.client.set(block_key, b"1", ex=int(duration_seconds))

    def get_block_remaining(self, key: str) -> int:
        block_key = f"pulsefit:rl:block:{key}"
        ttl = int(self.client.ttl(block_key))
        return ttl if ttl > 0 else 0


class RateLimitStorageManager:
    """Manages Redis cluster storage with automatic circuit-breaker and in-memory fallback."""

    def __init__(self, redis_url: str | None = None, enable_redis: bool = True, max_buckets: int = 10_000):
        self.in_memory = InMemoryRateLimitBackend(max_buckets=max_buckets)
        self.redis_backend: RedisRateLimitBackend | None = None
        self.enable_redis = enable_redis and bool(redis) and bool(redis_url)
        self.redis_available = False
        self.last_redis_check = 0.0
        self.redis_retry_cooldown = 30.0

        if self.enable_redis and redis_url:
            try:
                backend = RedisRateLimitBackend(redis_url)
                if backend.ping():
                    self.redis_backend = backend
                    self.redis_available = True
                    logger.info("Shared Redis rate limiting initialized successfully.")
            except Exception as exc:
                logger.warning("Could not connect to Redis rate-limit store (%s); falling back to in-memory.", exc)
                self.redis_available = False
                self.last_redis_check = time.monotonic()

    def _should_retry_redis(self) -> bool:
        if not self.enable_redis or not self.redis_backend:
            return False
        return time.monotonic() - self.last_redis_check > self.redis_retry_cooldown

    def _check_redis_recovery(self) -> None:
        self.last_redis_check = time.monotonic()
        try:
            if self.redis_backend and self.redis_backend.ping():
                self.redis_available = True
                logger.info("Redis rate-limit backend connection restored.")
        except Exception:
            self.redis_available = False

    def acquire(self, key: str, limit: int, window_seconds: float) -> RateLimitResult:
        if self.redis_available and self.redis_backend:
            try:
                return self.redis_backend.acquire(key, limit, window_seconds)
            except Exception as exc:
                logger.warning("Redis acquire error (%s); falling back to in-memory.", exc)
                self.redis_available = False
                self.last_redis_check = time.monotonic()

        elif self._should_retry_redis():
            self._check_redis_recovery()
            if self.redis_available and self.redis_backend:
                try:
                    return self.redis_backend.acquire(key, limit, window_seconds)
                except Exception:
                    self.redis_available = False

        return self.in_memory.acquire(key, limit, window_seconds)

    def check_only(self, key: str, limit: int, window_seconds: float) -> RateLimitResult:
        if self.redis_available and self.redis_backend:
            try:
                return self.redis_backend.check_only(key, limit, window_seconds)
            except Exception as exc:
                logger.warning("Redis check error (%s); falling back to in-memory.", exc)
                self.redis_available = False
                self.last_redis_check = time.monotonic()
        elif self._should_retry_redis():
            self._check_redis_recovery()
            if self.redis_available and self.redis_backend:
                try:
                    return self.redis_backend.check_only(key, limit, window_seconds)
                except Exception:
                    self.redis_available = False

        return self.in_memory.check_only(key, limit, window_seconds)

    def record_event(self, key: str, window_seconds: float) -> None:
        if self.redis_available and self.redis_backend:
            try:
                self.redis_backend.record_event(key, window_seconds)
                return
            except Exception as exc:
                logger.warning("Redis record error (%s); recording in-memory.", exc)
                self.redis_available = False
                self.last_redis_check = time.monotonic()

        self.in_memory.record_event(key, window_seconds)

    def reset(self, key: str) -> None:
        if self.redis_available and self.redis_backend:
            try:
                self.redis_backend.reset(key)
            except Exception:
                pass
        self.in_memory.reset(key)

    def set_block(self, key: str, duration_seconds: int) -> None:
        if self.redis_available and self.redis_backend:
            try:
                self.redis_backend.set_block(key, duration_seconds)
                return
            except Exception as exc:
                logger.warning("Redis set_block error (%s); storing in-memory.", exc)
                self.redis_available = False
                self.last_redis_check = time.monotonic()
        elif self._should_retry_redis():
            self._check_redis_recovery()
            if self.redis_available and self.redis_backend:
                try:
                    self.redis_backend.set_block(key, duration_seconds)
                    return
                except Exception:
                    self.redis_available = False
        self.in_memory.set_block(key, duration_seconds)

    def get_block_remaining(self, key: str) -> int:
        if self.redis_available and self.redis_backend:
            try:
                return self.redis_backend.get_block_remaining(key)
            except Exception as exc:
                logger.warning("Redis get_block_remaining error (%s); checking in-memory.", exc)
                self.redis_available = False
                self.last_redis_check = time.monotonic()
        elif self._should_retry_redis():
            self._check_redis_recovery()
            if self.redis_available and self.redis_backend:
                try:
                    return self.redis_backend.get_block_remaining(key)
                except Exception:
                    self.redis_available = False
        return self.in_memory.get_block_remaining(key)

    def clear_in_memory(self) -> None:
        self.in_memory.clear()


class InMemoryRateLimitMiddleware(BaseHTTPMiddleware):
    """
    PulseFit Enterprise Rate Limiter.

    Features:
    - Multi-tenant and Shared Public IP (Gym Wi-Fi) isolation via cryptographically verified JWTs.
    - Layered login abuse protection (account brute-force, IP velocity, IP failure tracking).
    - Public account creation and invitation validation rate-limiting.
    - Trusted reverse-proxy IP detection with anti-spoofing right-to-left traversal.
    - Redis-backed distributed atomic sliding-window with seamless in-memory fallback.
    - Consistent HTTP 429 error format and standard rate-limit headers.
    """

    def __init__(
        self,
        app,
        limit_per_minute: int | None = None,
        max_buckets: int = 10_000,
        trusted_proxies: list[str] | None = None,
        enable_redis: bool | None = None,
        global_limit_per_minute: int | None = None,
        pre_auth_ip_limit_per_minute: int | None = None,
        reports_limit_per_minute: int | None = None,
        abuse_strike_threshold: int | None = None,
        abuse_strike_window_seconds: int | None = None,
        abuse_block_seconds: int | None = None,
    ):
        super().__init__(app)
        settings = get_settings()
        self.limit_per_minute = limit_per_minute or settings.rate_limit_per_minute
        self.global_limit_per_minute = global_limit_per_minute or settings.rate_limit_global_per_minute
        self.pre_auth_ip_limit = pre_auth_ip_limit_per_minute or settings.rate_limit_pre_auth_ip_per_minute
        self.auth_login_ip_limit = settings.auth_login_ip_limit_per_minute
        self.auth_login_account_limit = settings.auth_login_account_limit_per_window
        self.auth_login_account_window_sec = float(settings.auth_login_account_window_seconds)
        self.auth_login_failed_ip_limit = settings.auth_login_failed_ip_limit_per_minute
        self.auth_register_ip_limit = settings.auth_register_ip_limit_per_minute
        self.auth_otp_limit = settings.auth_otp_account_limit_per_window
        self.auth_otp_window_sec = float(settings.auth_otp_window_seconds)
        self.auth_step_up_limit = settings.auth_step_up_limit_per_window
        self.auth_step_up_window_sec = float(settings.auth_step_up_window_seconds)
        self.auth_forgot_account_limit = settings.auth_forgot_password_account_limit_per_window
        self.auth_forgot_window_sec = float(settings.auth_forgot_password_window_seconds)
        self.auth_forgot_ip_limit = settings.auth_forgot_password_ip_limit_per_window
        self.invitation_validate_limit = settings.invitation_validate_limit_per_minute
        self.invitation_token_limit = settings.invitation_token_limit_per_minute
        self.public_write_limit = settings.public_write_rate_limit_per_minute
        self.reports_limit = reports_limit_per_minute or settings.reports_rate_limit_per_minute
        self.abuse_strike_threshold = abuse_strike_threshold or settings.rate_limit_abuse_strike_threshold
        self.abuse_strike_window_sec = float(
            abuse_strike_window_seconds or settings.rate_limit_abuse_strike_window_seconds
        )
        self.abuse_block_seconds = abuse_block_seconds or settings.rate_limit_abuse_block_seconds

        use_redis = enable_redis if enable_redis is not None else settings.rate_limit_redis_enabled
        self.storage = RateLimitStorageManager(
            redis_url=settings.redis_url,
            enable_redis=use_redis,
            max_buckets=max_buckets,
        )

        raw_proxies = trusted_proxies if trusted_proxies is not None else settings.trusted_proxies
        self.trusted_networks = parse_trusted_proxies(raw_proxies)

    def get_client_ip(self, request: Request) -> str:
        return extract_client_ip(request, self.trusted_networks)

    def _get_verified_user_id(self, request: Request) -> str | None:
        auth_header = request.headers.get("authorization")
        if auth_header and auth_header.startswith("Bearer "):
            token = auth_header[7:].strip()
            if token:
                try:
                    payload = decode_token(token, expected_type="access")
                    user_id = payload.get("user_id") or payload.get("sub")
                    if user_id:
                        return str(user_id)
                except Exception:
                    pass
        return None

    async def _extract_json_field(self, request: Request, field_name: str) -> str | None:
        """Safely extract a single field from buffered JSON request body without re-streaming."""
        try:
            content_type = request.headers.get("content-type", "").lower()
            if "application/json" not in content_type:
                return None
            body = await request.body()
            if not body:
                return None
            data = json.loads(body)
            if isinstance(data, dict):
                val = data.get(field_name)
                if isinstance(val, str) and val.strip():
                    return val.strip()
        except Exception:
            pass
        return None

    def _make_429_response(
        self,
        request: Request,
        limit: int,
        retry_after: int,
        message: str = "Too many requests. Please retry shortly.",
        *,
        bucket: str = "general",
        client_ip: str | None = None,
        user_id: str | None = None,
        record_strike: bool = True,
    ) -> JSONResponse:
        request_id = get_request_id(request)
        effective_ip = client_ip or getattr(request.state, "client_ip", None)
        if record_strike and self.abuse_strike_threshold > 0:
            strike_subject = f"usr:{user_id}" if user_id else (f"ip:{effective_ip}" if effective_ip else None)
            if strike_subject:
                strike_res = self.storage.acquire(
                    f"abuse:strikes:{strike_subject}",
                    limit=max(1, self.abuse_strike_threshold - 1),
                    window_seconds=self.abuse_strike_window_sec,
                )
                if not strike_res.allowed:
                    self.storage.set_block(strike_subject, self.abuse_block_seconds)
                    retry_after = max(retry_after, self.abuse_block_seconds)
                    message = "Client temporarily blocked due to repeated rate-limit violations. Please retry later."

        logger.warning(
            json.dumps(
                {
                    "event": "rate_limit_exceeded",
                    "request_id": request_id,
                    "client_ip": effective_ip,
                    "user_id": user_id,
                    "method": request.method,
                    "path": request.url.path,
                    "bucket": bucket,
                    "limit": limit,
                    "retry_after": retry_after,
                },
                separators=(",", ":"),
            )
        )
        return JSONResponse(
            status_code=429,
            content={
                "detail": message,
                "error": {
                    "code": "RATE_LIMIT_EXCEEDED",
                    "message": message,
                    "requestId": request_id,
                },
            },
            headers={
                "Retry-After": str(retry_after),
                "X-RateLimit-Limit": str(limit),
                "X-RateLimit-Remaining": "0",
                "X-Request-ID": request_id,
            },
        )

    async def dispatch(self, request: Request, call_next) -> Response:
        path = request.url.path.rstrip("/")

        # 0. System and health probes are exempt from throttling to protect availability.
        if path in {"/health", "/ready", "/favicon.ico", "", "/docs"} or path.endswith("/openapi.json"):
            return await call_next(request)

        client_ip = self.get_client_ip(request)
        request.state.client_ip = client_ip

        # 0a. Global server request ceiling
        global_res = self.storage.acquire(
            "global:all",
            limit=self.global_limit_per_minute,
            window_seconds=60.0,
        )
        if not global_res.allowed:
            return self._make_429_response(
                request,
                limit=global_res.limit,
                retry_after=global_res.retry_after,
                message="Service is experiencing high traffic. Please retry shortly.",
                bucket="global",
                client_ip=client_ip,
                record_strike=False,
            )

        # 0b. Temporary abusive-client block check
        block_remaining = self.storage.get_block_remaining(f"ip:{client_ip}")
        if block_remaining > 0:
            return self._make_429_response(
                request,
                limit=0,
                retry_after=block_remaining,
                message="Client temporarily blocked due to excessive requests. Please retry later.",
                bucket="temp_block",
                client_ip=client_ip,
                record_strike=False,
            )

        # 0c. Pre-auth IP safety ceiling before JWT inspection or endpoint branching
        pre_auth_res = self.storage.acquire(
            f"ip:preauth:{client_ip}",
            limit=self.pre_auth_ip_limit,
            window_seconds=60.0,
        )
        if not pre_auth_res.allowed:
            return self._make_429_response(
                request,
                limit=pre_auth_res.limit,
                retry_after=pre_auth_res.retry_after,
                bucket="pre_auth_ip",
                client_ip=client_ip,
            )

        # 1. Login Endpoint — Layered Multi-Key Abuse Protection
        if request.method == "POST" and path in {"/api/v1/auth/login", "/api/v1/auth/super-admin/login"}:
            email = await self._extract_json_field(request, "email")
            account_hash = hash_identifier(email) if email else None

            # 1a. IP Total Velocity Limit (high threshold: e.g. 300 req/min for shared gym Wi-Fi)
            ip_velocity_res = self.storage.acquire(
                f"auth:login:ip:total:{client_ip}",
                limit=self.auth_login_ip_limit,
                window_seconds=60.0,
            )
            if not ip_velocity_res.allowed:
                return self._make_429_response(
                    request,
                    limit=ip_velocity_res.limit,
                    retry_after=ip_velocity_res.retry_after,
                    message="Too many login attempts from this network. Please retry shortly.",
                )

            # 1b. IP Failed Attempts Limit (stops spraying/stuffing: e.g. 25 failed attempts/min)
            ip_failed_res = self.storage.check_only(
                f"auth:login:ip:failed:{client_ip}",
                limit=self.auth_login_failed_ip_limit,
                window_seconds=60.0,
            )
            if not ip_failed_res.allowed:
                return self._make_429_response(
                    request,
                    limit=ip_failed_res.limit,
                    retry_after=ip_failed_res.retry_after,
                    message="Too many failed login attempts from this network. Please retry shortly.",
                )

            # 1c. Account Brute-Force Limit (stops targeted guessing: e.g. 5 attempts/5 min per account)
            if account_hash:
                acct_res = self.storage.check_only(
                    f"auth:login:account:{account_hash}",
                    limit=self.auth_login_account_limit,
                    window_seconds=self.auth_login_account_window_sec,
                )
                if not acct_res.allowed:
                    return self._make_429_response(
                        request,
                        limit=acct_res.limit,
                        retry_after=acct_res.retry_after,
                        message="Too many login attempts for this account. Please retry shortly.",
                        bucket="login_account",
                        client_ip=client_ip,
                    )

            # Execute authentication request
            response = await call_next(request)

            # Post-dispatch: Track failures or reset account counter on success
            if response.status_code == 401:
                self.storage.record_event(f"auth:login:ip:failed:{client_ip}", window_seconds=60.0)
                if account_hash:
                    self.storage.record_event(
                        f"auth:login:account:{account_hash}",
                        window_seconds=self.auth_login_account_window_sec,
                    )
            elif response.status_code == 200 and account_hash:
                # OWASP: Successful login resets failed-attempt account counter
                self.storage.reset(f"auth:login:account:{account_hash}")

            response.headers.setdefault("X-RateLimit-Limit", str(self.auth_login_ip_limit))
            response.headers.setdefault("X-RateLimit-Remaining", str(ip_velocity_res.remaining))
            return response

        # 2. Forgot Password — Per-Account and Per-IP destination protection
        if request.method == "POST" and path == "/api/v1/auth/forgot-password":
            email = await self._extract_json_field(request, "email")
            account_hash = hash_identifier(email) if email else None

            if account_hash:
                acct_res = self.storage.acquire(
                    f"auth:forgot:account:{account_hash}",
                    limit=self.auth_forgot_account_limit,
                    window_seconds=self.auth_forgot_window_sec,
                )
                if not acct_res.allowed:
                    return self._make_429_response(
                        request,
                        limit=acct_res.limit,
                        retry_after=acct_res.retry_after,
                        message="Too many password reset requests for this account. Please retry later.",
                    )

            ip_res = self.storage.acquire(
                f"auth:forgot:ip:{client_ip}",
                limit=self.auth_forgot_ip_limit,
                window_seconds=self.auth_forgot_window_sec,
            )
            if not ip_res.allowed:
                return self._make_429_response(
                    request,
                    limit=ip_res.limit,
                    retry_after=ip_res.retry_after,
                    message="Too many password reset requests from this network. Please retry later.",
                )

            response = await call_next(request)
            response.headers.setdefault("X-RateLimit-Limit", str(self.auth_forgot_ip_limit))
            response.headers.setdefault("X-RateLimit-Remaining", str(ip_res.remaining))
            return response

        # 3. Password Reset, Email Verification & Token Refresh
        if request.method == "POST" and path in {
            "/api/v1/auth/reset-password",
            "/api/v1/auth/verify-email",
            "/api/v1/auth/refresh",
            "/api/v1/auth/super-admin/refresh",
        }:
            limit = 60 if path.endswith("/refresh") else 15
            res = self.storage.acquire(f"auth:op:{path}:{client_ip}", limit=limit, window_seconds=60.0)
            if not res.allowed:
                return self._make_429_response(request, limit=res.limit, retry_after=res.retry_after)

            response = await call_next(request)
            response.headers.setdefault("X-RateLimit-Limit", str(limit))
            response.headers.setdefault("X-RateLimit-Remaining", str(res.remaining))
            return response

        # 3b. OTP Contact Verification & Step-Up Authentication (5 attempts / 5 min)
        if request.method == "POST" and path in {
            "/api/v1/auth/confirm-pending-contact",
            "/api/v1/auth/step-up",
        }:
            verified_user_id = self._get_verified_user_id(request)
            subject_key = f"usr:{verified_user_id}" if verified_user_id else f"ip:{client_ip}"
            if path.endswith("/confirm-pending-contact"):
                limit = self.auth_otp_limit
                window_sec = self.auth_otp_window_sec
                bucket = "auth_otp"
            else:
                limit = self.auth_step_up_limit
                window_sec = self.auth_step_up_window_sec
                bucket = "auth_step_up"

            res = self.storage.acquire(
                f"auth:sensitive:{bucket}:{subject_key}",
                limit=limit,
                window_seconds=window_sec,
            )
            if not res.allowed:
                return self._make_429_response(
                    request,
                    limit=res.limit,
                    retry_after=res.retry_after,
                    message="Too many verification attempts. Please retry later.",
                    bucket=bucket,
                    client_ip=client_ip,
                    user_id=verified_user_id,
                )

            response = await call_next(request)
            response.headers.setdefault("X-RateLimit-Limit", str(limit))
            response.headers.setdefault("X-RateLimit-Remaining", str(res.remaining))
            return response

        # 4. User and Owner Registration Endpoints
        if request.method == "POST" and path in {
            "/api/v1/auth/register",
            "/api/v1/auth/register/owner",
        }:
            inv_token = await self._extract_json_field(request, "invitation_token")
            if inv_token:
                token_hash = hash_identifier(inv_token)
                token_res = self.storage.acquire(
                    f"invitation:token:{token_hash}",
                    limit=self.invitation_token_limit,
                    window_seconds=60.0,
                )
                if not token_res.allowed:
                    return self._make_429_response(
                        request,
                        limit=token_res.limit,
                        retry_after=token_res.retry_after,
                        message="Too many registration attempts for this invitation. Please retry shortly.",
                    )

            ip_res = self.storage.acquire(
                f"auth:register:ip:{client_ip}",
                limit=self.auth_register_ip_limit,
                window_seconds=60.0,
            )
            if not ip_res.allowed:
                return self._make_429_response(
                    request,
                    limit=ip_res.limit,
                    retry_after=ip_res.retry_after,
                    message="Too many registration requests from this network. Please retry shortly.",
                )

            response = await call_next(request)
            response.headers.setdefault("X-RateLimit-Limit", str(self.auth_register_ip_limit))
            response.headers.setdefault("X-RateLimit-Remaining", str(ip_res.remaining))
            return response

        # 5. Invitation Validation & Claim Submission
        if request.method == "POST" and path == "/api/v1/invitations/validate":
            raw_token = await self._extract_json_field(request, "token")
            if raw_token:
                token_hash = hash_identifier(raw_token)
                token_res = self.storage.acquire(
                    f"invitation:token:{token_hash}",
                    limit=self.invitation_token_limit,
                    window_seconds=60.0,
                )
                if not token_res.allowed:
                    return self._make_429_response(
                        request,
                        limit=token_res.limit,
                        retry_after=token_res.retry_after,
                        message="Too many attempts for this invitation token. Please retry shortly.",
                    )

            ip_res = self.storage.acquire(
                f"invitation:validate:ip:{client_ip}",
                limit=self.invitation_validate_limit,
                window_seconds=60.0,
            )
            if not ip_res.allowed:
                return self._make_429_response(
                    request,
                    limit=ip_res.limit,
                    retry_after=ip_res.retry_after,
                    message="Too many invitation checks from this network. Please retry shortly.",
                )

            response = await call_next(request)
            response.headers.setdefault("X-RateLimit-Limit", str(self.invitation_validate_limit))
            response.headers.setdefault("X-RateLimit-Remaining", str(ip_res.remaining))
            return response

        if request.method == "POST" and path == "/api/v1/invitations/claims/submit":
            inv_token = await self._extract_json_field(request, "invitation_token")
            if inv_token:
                token_hash = hash_identifier(inv_token)
                token_res = self.storage.acquire(
                    f"invitation:token:{token_hash}",
                    limit=self.invitation_token_limit,
                    window_seconds=60.0,
                )
                if not token_res.allowed:
                    return self._make_429_response(request, limit=token_res.limit, retry_after=token_res.retry_after)

            ip_res = self.storage.acquire(f"invitation:claim:ip:{client_ip}", limit=15, window_seconds=60.0)
            if not ip_res.allowed:
                return self._make_429_response(request, limit=ip_res.limit, retry_after=ip_res.retry_after)

            response = await call_next(request)
            response.headers.setdefault("X-RateLimit-Limit", "15")
            response.headers.setdefault("X-RateLimit-Remaining", str(ip_res.remaining))
            return response

        if request.method == "POST" and path == "/api/v1/invitations/claims/scan-receipt":
            ip_res = self.storage.acquire(f"invitation:scan_receipt:ip:{client_ip}", limit=20, window_seconds=60.0)
            if not ip_res.allowed:
                return self._make_429_response(
                    request,
                    limit=ip_res.limit,
                    retry_after=ip_res.retry_after,
                    message="Too many receipt scan requests from this network. Please retry shortly.",
                )

            response = await call_next(request)
            response.headers.setdefault("X-RateLimit-Limit", "20")
            response.headers.setdefault("X-RateLimit-Remaining", str(ip_res.remaining))
            return response

        # 6. Public Inquiries / Leads (platform owner leads + gym website member leads)
        is_gym_website_inquiry = path.startswith("/api/v1/gyms/public/") and path.rstrip("/").endswith("/inquiries")
        if request.method == "POST" and (path == "/api/v1/gym-inquiries" or is_gym_website_inquiry):
            res = self.storage.acquire(
                f"public:inquiries:ip:{client_ip}",
                limit=self.public_write_limit,
                window_seconds=60.0,
            )
            if not res.allowed:
                return self._make_429_response(request, limit=res.limit, retry_after=res.retry_after)

            response = await call_next(request)
            response.headers.setdefault("X-RateLimit-Limit", str(self.public_write_limit))
            response.headers.setdefault("X-RateLimit-Remaining", str(res.remaining))
            return response

        # 6b. Public Gym Directory / Website Read Scraping Protection
        if request.method == "GET" and path.startswith("/api/v1/gyms/public"):
            res = self.storage.acquire(
                f"public:gyms:read:ip:{client_ip}",
                limit=60,
                window_seconds=60.0,
            )
            if not res.allowed:
                return self._make_429_response(request, limit=res.limit, retry_after=res.retry_after)

            response = await call_next(request)
            response.headers.setdefault("X-RateLimit-Limit", "60")
            response.headers.setdefault("X-RateLimit-Remaining", str(res.remaining))
            return response

        # 7. Authenticated General and Domain-Specific Endpoints (Shared Wi-Fi Support)
        verified_user_id = self._get_verified_user_id(request)
        if verified_user_id:
            user_block_remaining = self.storage.get_block_remaining(f"usr:{verified_user_id}")
            if user_block_remaining > 0:
                return self._make_429_response(
                    request,
                    limit=0,
                    retry_after=user_block_remaining,
                    message="Client temporarily blocked due to excessive requests. Please retry later.",
                    bucket="temp_block",
                    client_ip=client_ip,
                    user_id=verified_user_id,
                    record_strike=False,
                )

            # Verified JWT user: each member has an independent quota regardless of shared public IP.
            if path.startswith("/api/v1/attendance"):
                if (
                    "/credentials/enroll" in path
                    or path.endswith("/revoke")
                    or path.startswith("/api/v1/attendance/readers/")
                ):
                    key = f"usr:{verified_user_id}:att_dev"
                    limit = 10
                elif path.endswith("/nfc/challenge") or path.endswith("/qr/issue"):
                    key = f"usr:{verified_user_id}:att_issue"
                    limit = 60
                elif (
                    path.endswith("/nfc/verify")
                    or path.endswith("/qr/redeem")
                    or path.endswith("/scan-qr")
                    or path.endswith("/daily/scan")
                ):
                    key = f"usr:{verified_user_id}:att_verify"
                    limit = 60
                else:
                    key = f"usr:{verified_user_id}:att_read"
                    limit = 120
            elif path.startswith("/api/v1/payments") or path.startswith("/api/v1/membership-checkout"):
                key = f"usr:{verified_user_id}:payments"
                limit = 30
            elif path.startswith("/api/v1/reports"):
                key = f"usr:{verified_user_id}:reports"
                limit = self.reports_limit
            else:
                key = f"usr:{verified_user_id}:general"
                limit = self.limit_per_minute

            res = self.storage.acquire(key, limit=limit, window_seconds=60.0)
            if not res.allowed:
                return self._make_429_response(
                    request,
                    limit=res.limit,
                    retry_after=res.retry_after,
                    bucket=key,
                    client_ip=client_ip,
                    user_id=verified_user_id,
                )

            response = await call_next(request)
            response.headers.setdefault("X-RateLimit-Limit", str(limit))
            response.headers.setdefault("X-RateLimit-Remaining", str(res.remaining))
            return response

        # 8. Unauthenticated fallback for any other general endpoints
        res = self.storage.acquire(
            f"ip:{client_ip}:general",
            limit=self.limit_per_minute,
            window_seconds=60.0,
        )
        if not res.allowed:
            return self._make_429_response(request, limit=res.limit, retry_after=res.retry_after)

        response = await call_next(request)
        response.headers.setdefault("X-RateLimit-Limit", str(self.limit_per_minute))
        response.headers.setdefault("X-RateLimit-Remaining", str(res.remaining))
        return response


# Backward-compatible alias
RateLimitMiddleware = InMemoryRateLimitMiddleware
