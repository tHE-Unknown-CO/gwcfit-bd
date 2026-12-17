from __future__ import annotations

from uuid import uuid4

from fastapi.testclient import TestClient
from sqlalchemy.exc import OperationalError

from app.core.config import Settings
from app.database.session import build_engine_kwargs, get_db, get_pool_status
from app.dependencies.auth import get_current_user
from app.dependencies.tenant import get_current_gym_id
from app.main import app
from app.models.enums import RoleName
from app.models.user import User
from app.services.reports import get_attendance_method_breakdown


def test_build_engine_kwargs_sets_postgres_pool_and_statement_timeout() -> None:
    pg_settings = Settings(
        database_url="postgresql+psycopg://postgres:secret@localhost:5432/pulsefit",
        db_pool_size=12,
        db_max_overflow=24,
        db_pool_timeout_seconds=25,
        db_statement_timeout_ms=10_000,
        db_connect_timeout_seconds=8,
    )
    pg_kwargs = build_engine_kwargs(pg_settings)
    assert pg_kwargs["pool_pre_ping"] is True
    assert pg_kwargs["pool_recycle"] == 1800
    assert pg_kwargs["pool_size"] == 12
    assert pg_kwargs["max_overflow"] == 24
    assert pg_kwargs["pool_timeout"] == 25
    assert pg_kwargs["connect_args"]["connect_timeout"] == 8
    assert "-c statement_timeout=10000" in pg_kwargs["connect_args"]["options"]

    sqlite_settings = Settings(database_url="sqlite:///:memory:")
    sqlite_kwargs = build_engine_kwargs(sqlite_settings)
    assert sqlite_kwargs == {"pool_pre_ping": True}


def test_get_pool_status_returns_numeric_metrics() -> None:
    status = get_pool_status()
    assert set(status.keys()) == {"pool_size", "checked_in", "checked_out", "overflow"}
    assert all(isinstance(v, int) for v in status.values())


def test_attendance_method_breakdown_uses_sql_group_by_aggregation() -> None:
    captured_sql: list[str] = []

    class FakeResult:
        def all(self):
            return [
                ("nfc", "android_hce_ecdsa", 7),
                ("qr_code", "dynamic_member_qr", 4),
                ("manual", "manual_desk", 2),
                ("kiosk", None, 1),
            ]

    class FakeDb:
        def execute(self, stmt):
            captured_sql.append(str(stmt))
            return FakeResult()

        def scalar(self, stmt):
            captured_sql.append(str(stmt))
            return 3

    breakdown = get_attendance_method_breakdown(FakeDb(), uuid4(), days=30)  # type: ignore[arg-type]
    assert breakdown.total == 14
    assert breakdown.nfc == 7
    assert breakdown.qr_code == 4
    assert breakdown.manual == 2
    assert breakdown.other == 1
    assert breakdown.rejected_attempts == 3
    assert breakdown.by_verification_method == {
        "android_hce_ecdsa": 7,
        "dynamic_member_qr": 4,
        "kiosk": 1,
        "manual_desk": 2,
    }
    assert "GROUP BY" in captured_sql[0].upper()
    assert "COUNT(" in captured_sql[0].upper()


def test_database_timeout_returns_safe_503_without_internal_details() -> None:
    gym_id = uuid4()
    owner = User(
        id=uuid4(),
        gym_id=gym_id,
        email="owner@dbtest.com",
        full_name="DB Test Owner",
        role=RoleName.GYM_OWNER.value,
        hashed_password="x",
        is_active=True,
        is_email_verified=True,
    )

    class TimeoutDb:
        def execute(self, _stmt):
            raise OperationalError("SELECT ...", {}, RuntimeError("canceling statement due to statement timeout"))

        def scalar(self, _stmt):
            raise OperationalError("SELECT ...", {}, RuntimeError("canceling statement due to statement timeout"))

        def get(self, *_args):
            raise OperationalError("SELECT ...", {}, RuntimeError("canceling statement due to statement timeout"))

    app.dependency_overrides[get_db] = lambda: TimeoutDb()
    app.dependency_overrides[get_current_user] = lambda: owner
    app.dependency_overrides[get_current_gym_id] = lambda: gym_id

    try:
        with TestClient(app, raise_server_exceptions=False) as client:
            res = client.get("/api/v1/reports/dashboard")
        assert res.status_code == 503
        body = res.json()
        assert body["error"]["code"] == "DATABASE_UNAVAILABLE"
        assert "statement timeout" not in res.text
        assert "canceling statement" not in res.text
    finally:
        app.dependency_overrides.clear()
