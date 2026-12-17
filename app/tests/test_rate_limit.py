import json
import logging
from datetime import timedelta
from uuid import uuid4

from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.auth.jwt import create_token
from app.middleware.rate_limit import (
    InMemoryRateLimitMiddleware,
    extract_client_ip,
    parse_trusted_proxies,
)


def test_rate_limit_returns_json_response_and_retry_header() -> None:
    app = FastAPI()
    app.add_middleware(InMemoryRateLimitMiddleware, limit_per_minute=1, enable_redis=False)

    @app.get("/resource")
    def resource() -> dict[str, bool]:
        return {"ok": True}

    client = TestClient(app)
    assert client.get("/resource").status_code == 200

    response = client.get("/resource")
    assert response.status_code == 429
    body = response.json()
    assert body["detail"] == "Too many requests. Please retry shortly."
    assert body["error"]["code"] == "RATE_LIMIT_EXCEEDED"
    assert body["error"]["message"] == body["detail"]
    assert body["error"]["requestId"].startswith("req_")
    assert int(response.headers["Retry-After"]) >= 1
    assert response.headers["X-RateLimit-Limit"] == "1"
    assert response.headers["X-RateLimit-Remaining"] == "0"
    assert response.headers["X-Request-ID"] == body["error"]["requestId"]


def test_global_and_pre_auth_ip_limits() -> None:
    app = FastAPI()
    app.add_middleware(
        InMemoryRateLimitMiddleware,
        limit_per_minute=100,
        global_limit_per_minute=2,
        pre_auth_ip_limit_per_minute=10,
        enable_redis=False,
    )

    @app.get("/ping")
    def ping() -> dict[str, bool]:
        return {"ok": True}

    client = TestClient(app)
    assert client.get("/ping").status_code == 200
    assert client.get("/ping").status_code == 200
    blocked = client.get("/ping")
    assert blocked.status_code == 429
    assert "high traffic" in blocked.json()["detail"].lower()

    app2 = FastAPI()
    app2.add_middleware(
        InMemoryRateLimitMiddleware,
        limit_per_minute=100,
        global_limit_per_minute=100,
        pre_auth_ip_limit_per_minute=2,
        enable_redis=False,
    )

    @app2.get("/ping")
    def ping2() -> dict[str, bool]:
        return {"ok": True}

    client2 = TestClient(app2)
    assert client2.get("/ping").status_code == 200
    assert client2.get("/ping").status_code == 200
    assert client2.get("/ping").status_code == 429


def test_login_account_brute_force_limit_and_success_reset() -> None:
    app = FastAPI()
    app.add_middleware(
        InMemoryRateLimitMiddleware,
        enable_redis=False,
        abuse_strike_threshold=20,
    )

    @app.post("/api/v1/auth/login")
    def login_stub(payload: dict) -> dict[str, bool]:
        if payload.get("password") != "correct":
            from fastapi import HTTPException
            raise HTTPException(status_code=401, detail="Invalid credentials")
        return {"ok": True}

    client = TestClient(app)
    for _ in range(5):
        res = client.post("/api/v1/auth/login", json={"email": "user@example.com", "password": "wrong"})
        assert res.status_code == 401

    throttled = client.post("/api/v1/auth/login", json={"email": "user@example.com", "password": "wrong"})
    assert throttled.status_code == 429
    assert int(throttled.headers["Retry-After"]) >= 1

    # Different account is unaffected and resets its failure counter on 200
    for _ in range(3):
        assert client.post("/api/v1/auth/login", json={"email": "other@example.com", "password": "wrong"}).status_code == 401
    assert client.post("/api/v1/auth/login", json={"email": "other@example.com", "password": "correct"}).status_code == 200
    for _ in range(5):
        assert client.post("/api/v1/auth/login", json={"email": "other@example.com", "password": "wrong"}).status_code == 401
    assert client.post("/api/v1/auth/login", json={"email": "other@example.com", "password": "wrong"}).status_code == 429


def test_otp_step_up_and_reports_endpoint_limits() -> None:
    app = FastAPI()
    app.add_middleware(InMemoryRateLimitMiddleware, enable_redis=False, abuse_strike_threshold=50)

    @app.post("/api/v1/auth/confirm-pending-contact")
    def confirm_otp() -> dict[str, bool]:
        return {"ok": True}

    @app.post("/api/v1/auth/step-up")
    def step_up() -> dict[str, bool]:
        return {"ok": True}

    @app.get("/api/v1/reports/dashboard")
    def reports_dashboard() -> dict[str, bool]:
        return {"ok": True}

    token_a = create_token(
        subject=uuid4(),
        token_type="access",
        role="gym_owner",
        gym_id=uuid4(),
        expires_delta=timedelta(minutes=5),
    )
    token_b = create_token(
        subject=uuid4(),
        token_type="access",
        role="gym_owner",
        gym_id=uuid4(),
        expires_delta=timedelta(minutes=5),
    )

    client = TestClient(app)
    headers_a = {"Authorization": f"Bearer {token_a}"}
    headers_b = {"Authorization": f"Bearer {token_b}"}

    for _ in range(5):
        assert client.post("/api/v1/auth/confirm-pending-contact", headers=headers_a).status_code == 200
    assert client.post("/api/v1/auth/confirm-pending-contact", headers=headers_a).status_code == 429

    for _ in range(5):
        assert client.post("/api/v1/auth/step-up", headers=headers_a).status_code == 200
    assert client.post("/api/v1/auth/step-up", headers=headers_a).status_code == 429

    # Reports limit: 10/min per user; user B on same IP retains independent quota
    for _ in range(10):
        res = client.get("/api/v1/reports/dashboard", headers=headers_a)
        assert res.status_code == 200
        assert res.headers["X-RateLimit-Limit"] == "10"
    assert client.get("/api/v1/reports/dashboard", headers=headers_a).status_code == 429
    assert client.get("/api/v1/reports/dashboard", headers=headers_b).status_code == 200


def test_temporary_blocking_and_rate_limit_logging(caplog) -> None:
    app = FastAPI()
    app.add_middleware(
        InMemoryRateLimitMiddleware,
        limit_per_minute=1,
        abuse_strike_threshold=3,
        abuse_strike_window_seconds=60,
        abuse_block_seconds=120,
        enable_redis=False,
    )

    @app.get("/items")
    def items() -> dict[str, bool]:
        return {"ok": True}

    @app.get("/other")
    def other() -> dict[str, bool]:
        return {"ok": True}

    client = TestClient(app)
    caplog.set_level(logging.WARNING, logger="pulsefit.api.rate_limit")

    assert client.get("/items").status_code == 200
    # 3 consecutive 429 violations trigger temporary IP block
    assert client.get("/items").status_code == 429
    assert client.get("/items").status_code == 429
    third = client.get("/items")
    assert third.status_code == 429
    assert int(third.headers["Retry-After"]) >= 60

    # Even a completely different endpoint is temporarily blocked for this abusive IP
    blocked_other = client.get("/other")
    assert blocked_other.status_code == 429
    assert "temporarily blocked" in blocked_other.json()["detail"].lower()

    events = [json.loads(rec.message) for rec in caplog.records if rec.name == "pulsefit.api.rate_limit"]
    assert any(evt.get("event") == "rate_limit_exceeded" and evt.get("bucket") == "temp_block" for evt in events)


def test_trusted_proxy_ip_extraction_prevents_spoofing() -> None:
    trusted = parse_trusted_proxies(["127.0.0.1", "10.0.0.0/8"])

    class DummyClient:
        def __init__(self, host: str):
            self.host = host

    class DummyRequest:
        def __init__(self, peer: str, headers: dict[str, str]):
            self.client = DummyClient(peer)
            self.headers = headers

    # Untrusted peer cannot spoof X-Forwarded-For
    untrusted_req = DummyRequest("198.51.100.10", {"x-forwarded-for": "1.2.3.4"})
    assert extract_client_ip(untrusted_req, trusted) == "198.51.100.10"

    # Trusted proxy traverses right-to-left and picks first untrusted client IP
    proxied_req = DummyRequest("10.0.0.5", {"x-forwarded-for": "9.9.9.9, 203.0.113.7, 10.0.0.2"})
    assert extract_client_ip(proxied_req, trusted) == "203.0.113.7"


def test_authenticated_temp_block_is_scoped_per_user() -> None:
    app = FastAPI()
    app.add_middleware(
        InMemoryRateLimitMiddleware,
        limit_per_minute=20,
        reports_limit_per_minute=1,
        abuse_strike_threshold=2,
        abuse_strike_window_seconds=60,
        abuse_block_seconds=120,
        enable_redis=False,
    )

    @app.get("/api/v1/reports/dashboard")
    def reports_dashboard() -> dict[str, bool]:
        return {"ok": True}

    @app.get("/api/v1/members")
    def members() -> dict[str, bool]:
        return {"ok": True}

    token_a = create_token(
        subject=uuid4(),
        token_type="access",
        role="gym_owner",
        gym_id=uuid4(),
        expires_delta=timedelta(minutes=5),
    )
    token_b = create_token(
        subject=uuid4(),
        token_type="access",
        role="gym_owner",
        gym_id=uuid4(),
        expires_delta=timedelta(minutes=5),
    )
    headers_a = {"Authorization": f"Bearer {token_a}"}
    headers_b = {"Authorization": f"Bearer {token_b}"}

    client = TestClient(app)
    assert client.get("/api/v1/reports/dashboard", headers=headers_a).status_code == 200
    assert client.get("/api/v1/reports/dashboard", headers=headers_a).status_code == 429
    # 2nd strike triggers temporary block for user A across other endpoints
    second_429 = client.get("/api/v1/reports/dashboard", headers=headers_a)
    assert second_429.status_code == 429
    assert "temporarily blocked" in second_429.json()["detail"].lower()

    assert client.get("/api/v1/members", headers=headers_a).status_code == 429
    # User B sharing the same IP is unaffected
    assert client.get("/api/v1/members", headers=headers_b).status_code == 200
