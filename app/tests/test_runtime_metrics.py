import json
import logging
from uuid import uuid4

from fastapi import FastAPI, Request
from fastapi.testclient import TestClient

from app.database.session import get_db
from app.dependencies.auth import get_current_user
from app.main import app
from app.middleware.request_context import RequestContextMiddleware
from app.middleware.runtime_metrics import (
    RuntimeMetrics,
    collect_full_telemetry,
    render_prometheus_metrics,
)
from app.models.enums import RoleName
from app.models.user import User


def test_runtime_metrics_tracks_bounded_latency_and_errors():
    metrics = RuntimeMetrics(latency_window=2)
    metrics.record_request(10.0, 200)
    metrics.record_request(20.0, 503)
    metrics.record_request(30.0, 201)

    snapshot = metrics.snapshot()

    assert snapshot.request_count == 3
    assert snapshot.error_count == 1
    assert snapshot.average_latency_ms == 25.0
    assert snapshot.uptime_seconds >= 0


def test_runtime_metrics_tracks_429_4xx_and_latency_percentiles():
    metrics = RuntimeMetrics(latency_window=10)
    for lat, code in [(10.0, 200), (20.0, 429), (30.0, 404), (40.0, 429), (100.0, 500)]:
        metrics.record_request(lat, code)

    snap = metrics.snapshot()
    assert snap.request_count == 5
    assert snap.error_count == 1
    assert snap.rate_limited_count == 2
    assert snap.client_error_count == 3
    assert snap.p50_latency_ms == 30.0
    assert snap.p95_latency_ms is not None and snap.p95_latency_ms >= 88.0
    assert snap.p99_latency_ms is not None and snap.p99_latency_ms >= 97.0


def test_collect_full_telemetry_and_prometheus_rendering():
    telemetry = collect_full_telemetry(db=None)
    assert "requests" in telemetry
    assert "system" in telemetry
    assert "database_pool" in telemetry
    assert "redis_cache" in telemetry
    assert "alerts" in telemetry

    prom = render_prometheus_metrics(telemetry)
    assert "pulsefit_http_requests_total" in prom
    assert "pulsefit_http_rate_limited_429_total" in prom
    assert "pulsefit_system_cpu_percent" in prom
    assert "pulsefit_db_pool_size" in prom


def test_request_context_logs_real_client_ip_from_state(caplog):
    mini = FastAPI()
    mini.add_middleware(RequestContextMiddleware)

    @mini.middleware("http")
    async def attach_real_ip(request: Request, call_next):
        request.state.client_ip = "203.0.113.42"
        return await call_next(request)

    @mini.get("/probe")
    def probe() -> dict[str, bool]:
        return {"ok": True}

    caplog.set_level(logging.INFO, logger="pulsefit.api")
    with TestClient(mini) as client:
        assert client.get("/probe").status_code == 200

    records = [json.loads(r.message) for r in caplog.records if r.name == "pulsefit.api" and "http_request" in r.message]
    assert records
    assert records[-1]["client_ip"] == "203.0.113.42"


def test_developer_runtime_metrics_requires_super_admin():
    gym_owner = User(
        id=uuid4(),
        gym_id=uuid4(),
        email="owner@metrics.com",
        full_name="Owner",
        role=RoleName.GYM_OWNER.value,
        hashed_password="x",
        is_active=True,
        is_email_verified=True,
    )
    super_admin = User(
        id=uuid4(),
        gym_id=None,
        email="root@metrics.com",
        full_name="Root",
        role=RoleName.SUPER_ADMIN.value,
        hashed_password="x",
        is_active=True,
        is_email_verified=True,
    )

    class StubDb:
        def scalar(self, _stmt):
            return 2

    app.dependency_overrides[get_db] = lambda: StubDb()
    try:
        with TestClient(app) as client:
            app.dependency_overrides[get_current_user] = lambda: gym_owner
            assert client.get("/api/v1/developer/runtime-metrics").status_code == 403
            assert client.get("/api/v1/developer/metrics/prometheus").status_code == 403

            app.dependency_overrides[get_current_user] = lambda: super_admin
            res = client.get("/api/v1/developer/runtime-metrics")
            assert res.status_code == 200
            body = res.json()
            assert body["security"]["failed_logins_last_15m"] == 2
            assert "rate_limited_count" in body["requests"]

            prom_res = client.get("/api/v1/developer/metrics/prometheus")
            assert prom_res.status_code == 200
            assert "pulsefit_failed_logins_15m 2" in prom_res.text
    finally:
        app.dependency_overrides.clear()
