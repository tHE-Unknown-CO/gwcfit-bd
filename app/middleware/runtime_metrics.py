from __future__ import annotations

import math
from collections import deque
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from threading import Lock
from typing import Any

try:
    import psutil
except ImportError:
    psutil = None

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.database.session import get_pool_status
from app.models.login_event import LoginEvent
from app.services.cache import cache_service


@dataclass(frozen=True)
class RuntimeMetricsSnapshot:
    started_at: datetime
    request_count: int
    error_count: int
    average_latency_ms: float | None
    uptime_seconds: int
    rate_limited_count: int = 0
    client_error_count: int = 0
    p50_latency_ms: float | None = None
    p95_latency_ms: float | None = None
    p99_latency_ms: float | None = None


def _percentile(sorted_values: list[float], pct: float) -> float | None:
    if not sorted_values:
        return None
    if len(sorted_values) == 1:
        return round(sorted_values[0], 2)
    rank = (pct / 100.0) * (len(sorted_values) - 1)
    low = math.floor(rank)
    high = math.ceil(rank)
    if low == high:
        return round(sorted_values[low], 2)
    weight = rank - low
    return round(sorted_values[low] * (1.0 - weight) + sorted_values[high] * weight, 2)


class RuntimeMetrics:
    """Bounded, process-local request telemetry for the live API worker."""

    def __init__(self, latency_window: int = 2_000) -> None:
        self._started_at = datetime.now(UTC)
        self._request_count = 0
        self._error_count = 0
        self._rate_limited_count = 0
        self._client_error_count = 0
        self._latencies_ms: deque[float] = deque(maxlen=latency_window)
        self._lock = Lock()

    def record_request(self, latency_ms: float, status_code: int) -> None:
        with self._lock:
            self._request_count += 1
            if status_code >= 500:
                self._error_count += 1
            elif status_code == 429:
                self._rate_limited_count += 1
                self._client_error_count += 1
            elif 400 <= status_code < 500:
                self._client_error_count += 1
            self._latencies_ms.append(max(0.0, latency_ms))

    def snapshot(self) -> RuntimeMetricsSnapshot:
        with self._lock:
            samples = sorted(self._latencies_ms)
            average_latency_ms = round(sum(samples) / len(samples), 2) if samples else None
            request_count = self._request_count
            error_count = self._error_count
            rate_limited_count = self._rate_limited_count
            client_error_count = self._client_error_count

        uptime_seconds = max(0, int((datetime.now(UTC) - self._started_at).total_seconds()))
        return RuntimeMetricsSnapshot(
            started_at=self._started_at,
            request_count=request_count,
            error_count=error_count,
            average_latency_ms=average_latency_ms,
            uptime_seconds=uptime_seconds,
            rate_limited_count=rate_limited_count,
            client_error_count=client_error_count,
            p50_latency_ms=_percentile(samples, 50.0),
            p95_latency_ms=_percentile(samples, 95.0),
            p99_latency_ms=_percentile(samples, 99.0),
        )


runtime_metrics = RuntimeMetrics()


def collect_full_telemetry(db: Session | None = None) -> dict[str, Any]:
    snap = runtime_metrics.snapshot()

    cpu_percent = 0.0
    memory_percent = 0.0
    memory_used_mb = 0.0
    process_rss_mb = 0.0
    if psutil is not None:
        try:
            vm = psutil.virtual_memory()
            proc = psutil.Process()
            cpu_percent = float(psutil.cpu_percent(interval=None))
            memory_percent = float(vm.percent)
            memory_used_mb = round(vm.used / (1024 * 1024), 2)
            process_rss_mb = round(proc.memory_info().rss / (1024 * 1024), 2)
        except Exception:
            pass

    pool_stats = get_pool_status()
    redis_stats = cache_service.memory_stats()

    failed_logins_15m: int | None = None
    if db is not None:
        try:
            cutoff = datetime.now(UTC) - timedelta(minutes=15)
            failed_logins_15m = int(
                db.scalar(
                    select(func.count(LoginEvent.id)).where(
                        LoginEvent.success.is_(False),
                        LoginEvent.created_at >= cutoff,
                    )
                )
                or 0
            )
        except Exception:
            failed_logins_15m = None

    total = max(1, snap.request_count)
    error_rate = snap.error_count / total
    rate_limit_rate = snap.rate_limited_count / total

    alerts = {
        "high_5xx_rate": snap.error_count >= 5 and error_rate >= 0.05,
        "high_429_rate": snap.rate_limited_count >= 10 and rate_limit_rate >= 0.15,
        "high_memory_usage": memory_percent >= 90.0,
        "redis_degraded": bool(redis_stats.get("enabled")) and not bool(redis_stats.get("connected")),
    }

    return {
        "requests": {
            "started_at": snap.started_at.isoformat(),
            "uptime_seconds": snap.uptime_seconds,
            "request_count": snap.request_count,
            "error_count": snap.error_count,
            "rate_limited_count": snap.rate_limited_count,
            "client_error_count": snap.client_error_count,
            "average_latency_ms": snap.average_latency_ms,
            "p50_latency_ms": snap.p50_latency_ms,
            "p95_latency_ms": snap.p95_latency_ms,
            "p99_latency_ms": snap.p99_latency_ms,
        },
        "system": {
            "cpu_percent": cpu_percent,
            "memory_percent": memory_percent,
            "memory_used_mb": memory_used_mb,
            "process_rss_mb": process_rss_mb,
        },
        "database_pool": pool_stats,
        "redis_cache": redis_stats,
        "security": {
            "failed_logins_last_15m": failed_logins_15m,
        },
        "alerts": alerts,
    }


def render_prometheus_metrics(telemetry: dict[str, Any]) -> str:
    req = telemetry.get("requests", {})
    sys_info = telemetry.get("system", {})
    pool = telemetry.get("database_pool", {})
    redis_info = telemetry.get("redis_cache", {})
    sec = telemetry.get("security", {})

    lines = [
        "# HELP pulsefit_http_requests_total Total HTTP requests handled by this worker.",
        "# TYPE pulsefit_http_requests_total counter",
        f"pulsefit_http_requests_total {int(req.get('request_count') or 0)}",
        "# HELP pulsefit_http_errors_5xx_total Total HTTP 5xx responses.",
        "# TYPE pulsefit_http_errors_5xx_total counter",
        f"pulsefit_http_errors_5xx_total {int(req.get('error_count') or 0)}",
        "# HELP pulsefit_http_rate_limited_429_total Total HTTP 429 rate-limited responses.",
        "# TYPE pulsefit_http_rate_limited_429_total counter",
        f"pulsefit_http_rate_limited_429_total {int(req.get('rate_limited_count') or 0)}",
        "# HELP pulsefit_http_client_errors_4xx_total Total HTTP 4xx responses.",
        "# TYPE pulsefit_http_client_errors_4xx_total counter",
        f"pulsefit_http_client_errors_4xx_total {int(req.get('client_error_count') or 0)}",
        "# HELP pulsefit_http_latency_ms Request latency summary in milliseconds.",
        "# TYPE pulsefit_http_latency_ms gauge",
        f"pulsefit_http_latency_ms{{quantile=\"avg\"}} {float(req.get('average_latency_ms') or 0.0)}",
        f"pulsefit_http_latency_ms{{quantile=\"0.5\"}} {float(req.get('p50_latency_ms') or 0.0)}",
        f"pulsefit_http_latency_ms{{quantile=\"0.95\"}} {float(req.get('p95_latency_ms') or 0.0)}",
        f"pulsefit_http_latency_ms{{quantile=\"0.99\"}} {float(req.get('p99_latency_ms') or 0.0)}",
        "# HELP pulsefit_system_cpu_percent Host CPU utilization percentage.",
        "# TYPE pulsefit_system_cpu_percent gauge",
        f"pulsefit_system_cpu_percent {float(sys_info.get('cpu_percent') or 0.0)}",
        "# HELP pulsefit_system_memory_percent Host RAM utilization percentage.",
        "# TYPE pulsefit_system_memory_percent gauge",
        f"pulsefit_system_memory_percent {float(sys_info.get('memory_percent') or 0.0)}",
        "# HELP pulsefit_db_pool_checked_out Checked-out SQLAlchemy pool connections.",
        "# TYPE pulsefit_db_pool_checked_out gauge",
        f"pulsefit_db_pool_checked_out {int(pool.get('checked_out') or 0)}",
        "# HELP pulsefit_db_pool_size Configured SQLAlchemy pool size.",
        "# TYPE pulsefit_db_pool_size gauge",
        f"pulsefit_db_pool_size {int(pool.get('pool_size') or 0)}",
        "# HELP pulsefit_redis_connected Whether Redis cache is connected (1) or not (0).",
        "# TYPE pulsefit_redis_connected gauge",
        f"pulsefit_redis_connected {1 if redis_info.get('connected') else 0}",
        "# HELP pulsefit_failed_logins_15m Failed login attempts in the last 15 minutes.",
        "# TYPE pulsefit_failed_logins_15m gauge",
        f"pulsefit_failed_logins_15m {int(sec.get('failed_logins_last_15m') or 0)}",
    ]
    return "\n".join(lines) + "\n"
