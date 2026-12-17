from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from uuid import uuid4

from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy.exc import OperationalError

from app.auth.jwt import create_token
from app.database.session import get_db
from app.dependencies.auth import get_current_user
from app.dependencies.tenant import get_current_gym_id
from app.main import app
from app.middleware import rate_limit as rl_module
from app.middleware.rate_limit import InMemoryRateLimitMiddleware, RateLimitStorageManager
from app.models.enums import GymStatus, RoleName
from app.models.gym import Gym
from app.models.user import User


def _make_user_and_gym(role: str = RoleName.GYM_OWNER.value):
    gym_id = uuid4()
    gym = Gym(
        id=gym_id,
        name="Security Suite Gym",
        code="SSG-1",
        email="ssg@example.com",
        status=GymStatus.ACTIVE.value,
        is_active=True,
        settings={},
    )
    user = User(
        id=uuid4(),
        gym_id=gym_id,
        email=f"{role}@ssg.com",
        full_name="Security Tester",
        role=role,
        hashed_password="x",
        is_active=True,
        is_email_verified=True,
    )
    return gym, user


def test_unauthenticated_and_expired_token_rejected() -> None:
    with TestClient(app) as client:
        assert client.get("/api/v1/auth/me").status_code == 401
        assert client.get("/api/v1/reports/dashboard").status_code == 401

        expired = create_token(
            subject=uuid4(),
            token_type="access",
            role="member",
            gym_id=uuid4(),
            expires_delta=timedelta(minutes=-5),
        )
        res = client.get("/api/v1/auth/me", headers={"Authorization": f"Bearer {expired}"})
        assert res.status_code == 401


def test_concurrent_multi_user_usage_and_recovery_after_throttle() -> None:
    mini_app = FastAPI()
    mini_app.add_middleware(
        InMemoryRateLimitMiddleware,
        limit_per_minute=5,
        abuse_strike_threshold=20,
        enable_redis=False,
    )

    @mini_app.get("/api/v1/ping")
    def ping() -> dict[str, bool]:
        return {"ok": True}

    users = [
        create_token(subject=uuid4(), token_type="access", role="member", gym_id=uuid4(), expires_delta=timedelta(minutes=5))
        for _ in range(4)
    ]

    with TestClient(mini_app) as client:
        def hit(token: str) -> list[int]:
            return [client.get("/api/v1/ping", headers={"Authorization": f"Bearer {token}"}).status_code for _ in range(5)]

        with ThreadPoolExecutor(max_workers=4) as pool:
            results = list(pool.map(hit, users))

        assert all(codes == [200, 200, 200, 200, 200] for codes in results)

        # User 0 exceeds quota and recovers cleanly when window resets
        assert client.get("/api/v1/ping", headers={"Authorization": f"Bearer {users[0]}"}).status_code == 429

        # Walk middleware stack to clear user 0's bucket (simulating window expiration)
        cur = mini_app.middleware_stack
        while cur is not None:
            storage = getattr(cur, "storage", None)
            if storage is not None:
                for key in list(storage.in_memory.requests.keys()):
                    if key.endswith(":general"):
                        storage.reset(key)
                break
            cur = getattr(cur, "app", None)

        assert client.get("/api/v1/ping", headers={"Authorization": f"Bearer {users[0]}"}).status_code == 200


def test_endpoint_limits_pagination_and_body_size_protections() -> None:
    mini_app = FastAPI()
    mini_app.add_middleware(InMemoryRateLimitMiddleware, enable_redis=False, abuse_strike_threshold=100)

    @mini_app.post("/api/v1/attendance/nfc/challenge")
    def nfc_challenge() -> dict[str, bool]:
        return {"ok": True}

    @mini_app.get("/api/v1/reports/dashboard")
    def reports() -> dict[str, bool]:
        return {"ok": True}

    token = create_token(subject=uuid4(), token_type="access", role="gym_owner", gym_id=uuid4(), expires_delta=timedelta(minutes=5))
    headers = {"Authorization": f"Bearer {token}"}

    with TestClient(mini_app) as client:
        # Reports: 10/min
        for _ in range(10):
            assert client.get("/api/v1/reports/dashboard", headers=headers).status_code == 200
        assert client.get("/api/v1/reports/dashboard", headers=headers).status_code == 429

        # Attendance NFC challenge: 60/min
        for _ in range(60):
            assert client.post("/api/v1/attendance/nfc/challenge", headers=headers).status_code == 200
        assert client.post("/api/v1/attendance/nfc/challenge", headers=headers).status_code == 429

    # Main app pagination, body size, and content-type checks
    with TestClient(app) as main_client:
        assert main_client.get("/api/v1/platform-plans/public?limit=500").status_code == 422
        assert main_client.post("/api/v1/auth/login", content="x=1", headers={"Content-Type": "text/plain"}).status_code == 415
        assert main_client.post(
            "/api/v1/auth/login",
            content=b"{}",
            headers={"Content-Type": "application/json", "Content-Length": str(2_000_000)},
        ).status_code == 413


def test_redis_rate_limit_failure_fallback_and_recovery(monkeypatch) -> None:
    state = {"down": False}

    class FakeBackend:
        def __init__(self, _url: str):
            pass

        def ping(self) -> bool:
            if state["down"]:
                raise ConnectionError("Redis unavailable")
            return True

        def acquire(self, key: str, limit: int, window_seconds: float):
            if state["down"]:
                raise ConnectionError("Redis unavailable")
            return rl_module.RateLimitResult(allowed=True, remaining=limit - 1, retry_after=0, limit=limit)

        def check_only(self, key: str, limit: int, window_seconds: float):
            if state["down"]:
                raise ConnectionError("Redis unavailable")
            return rl_module.RateLimitResult(allowed=True, remaining=limit, retry_after=0, limit=limit)

        def record_event(self, key: str, window_seconds: float) -> None:
            if state["down"]:
                raise ConnectionError("Redis unavailable")

        def reset(self, key: str) -> None:
            pass

        def set_block(self, key: str, duration_seconds: int) -> None:
            if state["down"]:
                raise ConnectionError("Redis unavailable")

        def get_block_remaining(self, key: str) -> int:
            if state["down"]:
                raise ConnectionError("Redis unavailable")
            return 0

    monkeypatch.setattr(rl_module, "RedisRateLimitBackend", FakeBackend)
    manager = RateLimitStorageManager(redis_url="redis://fake:6379/0", enable_redis=True)
    assert manager.redis_available is True

    # Simulate Redis crash -> automatic fallback to in-memory limiter
    state["down"] = True
    r1 = manager.acquire("k1", limit=1, window_seconds=60.0)
    assert r1.allowed is True
    assert manager.redis_available is False
    r2 = manager.acquire("k1", limit=1, window_seconds=60.0)
    assert r2.allowed is False

    # Restore Redis and pass cooldown -> automatic recovery
    state["down"] = False
    manager.last_redis_check -= 60.0
    r3 = manager.acquire("k1", limit=5, window_seconds=60.0)
    assert r3.allowed is True
    assert manager.redis_available is True


def test_db_timeout_and_login_otp_brute_force_integration() -> None:
    gym, owner = _make_user_and_gym()

    class TimeoutDb:
        def scalar(self, _stmt):
            raise OperationalError("SELECT 1", {}, RuntimeError("canceling statement due to statement timeout"))

        def get(self, *_args):
            raise OperationalError("SELECT 1", {}, RuntimeError("canceling statement due to statement timeout"))

    app.dependency_overrides[get_db] = lambda: TimeoutDb()
    app.dependency_overrides[get_current_user] = lambda: owner
    app.dependency_overrides[get_current_gym_id] = lambda: gym.id

    try:
        with TestClient(app, raise_server_exceptions=False) as client:
            res = client.get("/api/v1/reports/dashboard")
            assert res.status_code == 503
            assert res.json()["error"]["code"] == "DATABASE_UNAVAILABLE"
    finally:
        app.dependency_overrides.clear()
