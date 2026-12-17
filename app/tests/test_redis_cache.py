from __future__ import annotations

from fnmatch import fnmatch
from uuid import uuid4

from fastapi.testclient import TestClient

from app.core.config import get_settings
from app.database.session import get_db
from app.dependencies.auth import get_current_user
from app.dependencies.tenant import get_current_gym_id
from app.main import app
from app.models.enums import GymStatus, RoleName
from app.models.gym import Gym
from app.models.user import User
from app.schemas.reports import DashboardStats
from app.services import cache as cache_module
from app.services.cache import CacheService, cache_service


class FakeRedisClient:
    def __init__(self) -> None:
        self.store: dict[str, str] = {}
        self.ttls: dict[str, int] = {}
        self.should_fail = False

    def ping(self) -> bool:
        if self.should_fail:
            raise ConnectionError("Redis down")
        return True

    def get(self, key: str) -> str | None:
        if self.should_fail:
            raise TimeoutError("Redis timeout")
        return self.store.get(key)

    def set(self, key: str, value: str, ex: int | None = None) -> bool:
        if self.should_fail:
            raise TimeoutError("Redis timeout")
        self.store[key] = value
        if ex is not None:
            self.ttls[key] = ex
        return True

    def delete(self, *keys: str) -> int:
        if self.should_fail:
            raise TimeoutError("Redis timeout")
        deleted = 0
        for key in keys:
            if key in self.store:
                del self.store[key]
                self.ttls.pop(key, None)
                deleted += 1
        return deleted

    def scan_iter(self, match: str = "*", count: int = 200):
        if self.should_fail:
            raise TimeoutError("Redis timeout")
        return [k for k in list(self.store.keys()) if fnmatch(k, match)]

    def info(self, section: str) -> dict:
        if self.should_fail:
            raise ConnectionError("Redis down")
        if section == "memory":
            return {"used_memory": 1024 * 1024, "used_memory_human": "1.00M", "maxmemory": 256 * 1024 * 1024}
        if section == "stats":
            return {"evicted_keys": 0}
        return {}


def test_cache_service_hit_miss_prefix_delete_and_memory_stats(monkeypatch) -> None:
    fake = FakeRedisClient()
    svc = CacheService(redis_url="redis://fake:6379/0", enable_redis=True, retry_cooldown_seconds=5.0)
    monkeypatch.setattr(cache_module.redis.Redis, "from_url", staticmethod(lambda *a, **kw: fake))

    assert svc.get_json("missing") is None
    assert svc.set_json("pulsefit:cache:att_caps:g1:u1:member", {"ok": True}, ttl_seconds=120) is True
    assert svc.get_json("pulsefit:cache:att_caps:g1:u1:member") == {"ok": True}
    assert fake.ttls["pulsefit:cache:att_caps:g1:u1:member"] == 120

    svc.set_json("pulsefit:cache:att_caps:g1:u2:trainer", {"ok": True}, ttl_seconds=120)
    svc.set_json("pulsefit:cache:att_caps:g2:u3:member", {"ok": True}, ttl_seconds=120)
    removed = svc.delete_prefix("pulsefit:cache:att_caps:g1:")
    assert removed == 2
    assert svc.get_json("pulsefit:cache:att_caps:g1:u1:member") is None
    assert svc.get_json("pulsefit:cache:att_caps:g2:u3:member") == {"ok": True}

    stats = svc.memory_stats()
    assert stats["connected"] is True
    assert stats["used_memory_bytes"] == 1024 * 1024
    assert stats["maxmemory_bytes"] == 256 * 1024 * 1024
    assert stats["evicted_keys"] == 0


def test_cache_service_fails_open_and_recovers_after_cooldown(monkeypatch) -> None:
    fake = FakeRedisClient()
    svc = CacheService(redis_url="redis://fake:6379/0", enable_redis=True, retry_cooldown_seconds=1.0)
    monkeypatch.setattr(cache_module.redis.Redis, "from_url", staticmethod(lambda *a, **kw: fake))

    assert svc.set_json("k1", {"a": 1}, ttl_seconds=30) is True
    fake.should_fail = True
    assert svc.get_json("k1") is None
    assert svc.set_json("k2", {"b": 2}, ttl_seconds=30) is False
    assert svc.memory_stats()["connected"] is False

    # Recover Redis and advance cooldown
    fake.should_fail = False
    svc._last_failure_at -= 2.0
    assert svc.ping() is True
    assert svc.get_json("k1") == {"a": 1}


def test_attendance_policy_and_capabilities_caching_and_invalidation(monkeypatch) -> None:
    fake = FakeRedisClient()
    monkeypatch.setattr(get_settings(), "cache_redis_enabled", True)
    monkeypatch.setattr(cache_module.redis.Redis, "from_url", staticmethod(lambda *a, **kw: fake))
    cache_service.reset_state()

    gym_id = uuid4()
    owner_id = uuid4()
    gym = Gym(
        id=gym_id,
        name="Cache Gym",
        code="CG-01",
        email="cg@example.com",
        status=GymStatus.ACTIVE.value,
        is_active=True,
        settings={"attendance_policy": {"nfc_enabled": True, "qr_enabled": True, "require_authorized_reader": False}},
    )
    owner = User(
        id=owner_id,
        gym_id=gym_id,
        email="owner@cg.com",
        full_name="Cache Owner",
        role=RoleName.GYM_OWNER.value,
        hashed_password="x",
        is_active=True,
        is_email_verified=True,
    )

    class StubDb:
        def __init__(self):
            self.gym_reads = 0

        def scalar(self, _stmt):
            self.gym_reads += 1
            return gym

        def add(self, _obj):
            pass

        def commit(self):
            pass

        def refresh(self, _obj):
            pass

    stub_db = StubDb()
    app.dependency_overrides[get_db] = lambda: stub_db
    app.dependency_overrides[get_current_user] = lambda: owner
    app.dependency_overrides[get_current_gym_id] = lambda: gym_id

    try:
        with TestClient(app) as client:
            # 1. Policy miss then hit
            r1 = client.get("/api/v1/attendance/policy")
            assert r1.status_code == 200
            assert r1.json()["nfc_enabled"] is True
            assert stub_db.gym_reads == 1

            r2 = client.get("/api/v1/attendance/policy")
            assert r2.status_code == 200
            assert stub_db.gym_reads == 1  # served from Redis cache

            # 2. Capabilities miss then hit
            c1 = client.get("/api/v1/attendance/capabilities")
            assert c1.status_code == 200
            assert stub_db.gym_reads == 2
            c2 = client.get("/api/v1/attendance/capabilities")
            assert c2.status_code == 200
            assert stub_db.gym_reads == 2  # served from Redis cache

            # 3. PATCH /attendance/policy invalidates both policy and capabilities cache keys
            def fake_update(_db, *, gym_id, actor, updates, audit_ctx):
                from app.services.attendance_verification import get_gym_attendance_policy
                gym.settings["attendance_policy"]["nfc_enabled"] = updates.get("nfc_enabled", True)
                return get_gym_attendance_policy(gym)

            from app.api.v1 import attendance as attendance_router
            monkeypatch.setattr(attendance_router, "update_gym_attendance_policy", fake_update)

            patch_res = client.patch("/api/v1/attendance/policy", json={"nfc_enabled": False})
            assert patch_res.status_code == 200
            assert patch_res.json()["nfc_enabled"] is False
            assert f"pulsefit:cache:att_policy:{gym_id}" not in fake.store
            assert not any(k.startswith(f"pulsefit:cache:att_caps:{gym_id}:") for k in fake.store)

            # Next read queries DB again and gets updated policy
            r3 = client.get("/api/v1/attendance/policy")
            assert r3.status_code == 200
            assert r3.json()["nfc_enabled"] is False
            assert stub_db.gym_reads == 3
    finally:
        app.dependency_overrides.clear()
        cache_service.reset_state()


def test_dashboard_reports_caching(monkeypatch) -> None:
    fake = FakeRedisClient()
    monkeypatch.setattr(get_settings(), "cache_redis_enabled", True)
    monkeypatch.setattr(cache_module.redis.Redis, "from_url", staticmethod(lambda *a, **kw: fake))
    cache_service.reset_state()

    gym_id = uuid4()
    owner = User(
        id=uuid4(),
        gym_id=gym_id,
        email="owner@rep.com",
        full_name="Report Owner",
        role=RoleName.GYM_OWNER.value,
        hashed_password="x",
        is_active=True,
        is_email_verified=True,
    )
    calls = {"count": 0}

    from app.api.v1 import reports as reports_router
    def fake_dashboard_stats(_db, _gym_id):
        calls["count"] += 1
        return DashboardStats(active_members=42, trainers=5, checkins_today=12, revenue_cents_this_month=50000)

    monkeypatch.setattr(reports_router, "get_dashboard_stats", fake_dashboard_stats)
    app.dependency_overrides[get_db] = lambda: object()
    app.dependency_overrides[get_current_user] = lambda: owner
    app.dependency_overrides[get_current_gym_id] = lambda: gym_id

    try:
        with TestClient(app) as client:
            r1 = client.get("/api/v1/reports/dashboard")
            assert r1.status_code == 200
            assert r1.json()["active_members"] == 42
            assert calls["count"] == 1

            r2 = client.get("/api/v1/reports/dashboard")
            assert r2.status_code == 200
            assert r2.json()["active_members"] == 42
            assert calls["count"] == 1  # served from cache
    finally:
        app.dependency_overrides.clear()
        cache_service.reset_state()
