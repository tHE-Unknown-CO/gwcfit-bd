from contextlib import contextmanager
from datetime import UTC, datetime, timedelta
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient

from app.auth.jwt import create_token, decode_token
from app.auth.passwords import hash_password, hash_token
from app.database.session import get_db
from app.dependencies.auth import get_current_user
from app.main import app
from app.models.audit import AuditLog
from app.models.enums import GymStatus, RoleName
from app.models.gym import Gym
from app.models.login_event import LoginEvent
from app.models.platform_plan import PlatformPlan
from app.models.user import User


class FakeScalarResult:
    def __init__(self, items):
        self._items = items

    def all(self):
        return list(self._items)


class FakeSession:
    def __init__(self, *, scalar_results=None, scalars_results=None):
        self._scalar_results = list(scalar_results or [])
        self._scalars_results = list(scalars_results or [])
        self.added = []
        self.commits = 0
        self.rollbacks = 0

    def scalar(self, _statement):
        return self._scalar_results.pop(0) if self._scalar_results else None

    def scalars(self, _statement):
        items = self._scalars_results.pop(0) if self._scalars_results else []
        return FakeScalarResult(items)

    def add(self, instance):
        if getattr(instance, "id", None) is None:
            instance.id = uuid4()
        now = datetime.now(UTC)
        if hasattr(instance, "created_at") and getattr(instance, "created_at", None) is None:
            instance.created_at = now
        if hasattr(instance, "updated_at") and getattr(instance, "updated_at", None) is None:
            instance.updated_at = now
        if hasattr(instance, "is_active") and getattr(instance, "is_active", None) is None:
            instance.is_active = True
        self.added.append(instance)

    def flush(self):
        return None

    def commit(self):
        self.commits += 1

    def rollback(self):
        self.rollbacks += 1

    def refresh(self, instance):
        now = datetime.now(UTC)
        if getattr(instance, "id", None) is None:
            instance.id = uuid4()
        if hasattr(instance, "created_at") and getattr(instance, "created_at", None) is None:
            instance.created_at = now
        if hasattr(instance, "updated_at") and getattr(instance, "updated_at", None) is None:
            instance.updated_at = now
        if hasattr(instance, "is_active") and getattr(instance, "is_active", None) is None:
            instance.is_active = True
        if isinstance(instance, Gym) and not getattr(instance, "status", None):
            instance.status = GymStatus.ACTIVE.value
        if isinstance(instance, Gym) and getattr(instance, "settings", None) is None:
            instance.settings = {}


def make_user(role: RoleName, *, email: str | None = None, password: str = "SecurePass123!", gym_id=None) -> User:
    now = datetime.now(UTC)
    return User(
        id=uuid4(),
        gym_id=gym_id,
        email=(email or f"{role.value}-{uuid4().hex[:6]}@example.com").lower(),
        hashed_password=hash_password(password),
        full_name=f"{role.value.replace('_', ' ').title()} Account",
        role=role.value,
        permission_overrides=[],
        is_active=True,
        created_at=now,
        updated_at=now,
    )


@contextmanager
def client_with_db(db: FakeSession, *, user: User | None = None):
    app.dependency_overrides[get_db] = lambda: db
    if user is not None:
        app.dependency_overrides[get_current_user] = lambda: user
    try:
        with TestClient(app) as client:
            yield client
    finally:
        app.dependency_overrides.clear()


def test_super_admin_rejected_on_regular_login_and_logged():
    super_admin = make_user(RoleName.SUPER_ADMIN)
    db = FakeSession(scalar_results=[super_admin])

    with client_with_db(db) as client:
        response = client.post("/api/v1/auth/login", json={"email": super_admin.email, "password": "SecurePass123!"})

    assert response.status_code == 403
    events = [item for item in db.added if isinstance(item, LoginEvent)]
    assert len(events) == 1
    assert events[0].success is False
    assert events[0].failure_reason == "wrong_application"


@pytest.mark.parametrize(
    "role",
    [RoleName.GYM_OWNER, RoleName.TRAINER, RoleName.RECEPTIONIST, RoleName.MEMBER],
)
def test_ordinary_users_rejected_on_super_admin_login(role: RoleName):
    user = make_user(role, gym_id=uuid4())
    db = FakeSession(scalar_results=[user])

    with client_with_db(db) as client:
        response = client.post(
            "/api/v1/auth/super-admin/login",
            json={"email": user.email, "password": "SecurePass123!"},
        )

    assert response.status_code == 403
    events = [item for item in db.added if isinstance(item, LoginEvent)]
    assert len(events) == 1
    assert events[0].success is False
    assert events[0].failure_reason == "wrong_application"


def test_super_admin_login_issues_isolated_app_tokens():
    super_admin = make_user(RoleName.SUPER_ADMIN)
    db = FakeSession(scalar_results=[super_admin])

    with client_with_db(db) as client:
        response = client.post(
            "/api/v1/auth/super-admin/login",
            json={"email": super_admin.email, "password": "SecurePass123!"},
        )

    assert response.status_code == 200
    body = response.json()
    assert body["user"]["role"] == RoleName.SUPER_ADMIN.value
    access_claims = decode_token(body["tokens"]["access_token"], expected_type="access")
    refresh_claims = decode_token(body["tokens"]["refresh_token"], expected_type="refresh")
    assert access_claims["auth_app"] == "pulsefit-super-admin"
    assert refresh_claims["auth_app"] == "pulsefit-super-admin"


def test_cross_app_refresh_tokens_are_rejected():
    super_admin = make_user(RoleName.SUPER_ADMIN)
    sa_refresh = create_token(
        subject=super_admin.id,
        gym_id=None,
        role=super_admin.role,
        token_type="refresh",
        permissions=[],
        expires_delta=timedelta(days=1),
        extra_claims={"auth_app": "pulsefit-super-admin"},
    )
    super_admin.refresh_token_hash = hash_token(sa_refresh)

    gym_owner = make_user(RoleName.GYM_OWNER, gym_id=uuid4())
    owner_refresh = create_token(
        subject=gym_owner.id,
        gym_id=gym_owner.gym_id,
        role=gym_owner.role,
        token_type="refresh",
        permissions=[],
        expires_delta=timedelta(days=1),
        extra_claims={"auth_app": "pulsefit-app"},
    )
    gym_owner.refresh_token_hash = hash_token(owner_refresh)

    with client_with_db(FakeSession(scalar_results=[super_admin])) as client:
        r1 = client.post("/api/v1/auth/refresh", json={"refresh_token": sa_refresh})
    assert r1.status_code == 401

    with client_with_db(FakeSession(scalar_results=[gym_owner])) as client:
        r2 = client.post("/api/v1/auth/super-admin/refresh", json={"refresh_token": owner_refresh})
    assert r2.status_code == 401


def test_access_token_auth_app_mismatch_is_rejected():
    super_admin = make_user(RoleName.SUPER_ADMIN)
    wrong_sa_token = create_token(
        subject=super_admin.id,
        gym_id=None,
        role=super_admin.role,
        token_type="access",
        permissions=[],
        expires_delta=timedelta(minutes=15),
        extra_claims={"auth_app": "pulsefit-app"},
    )
    with client_with_db(FakeSession(scalar_results=[super_admin])) as client:
        res = client.get("/api/v1/auth/super-admin/me", headers={"Authorization": f"Bearer {wrong_sa_token}"})
    assert res.status_code == 403

    owner = make_user(RoleName.GYM_OWNER, gym_id=uuid4())
    wrong_owner_token = create_token(
        subject=owner.id,
        gym_id=owner.gym_id,
        role=owner.role,
        token_type="access",
        permissions=[],
        expires_delta=timedelta(minutes=15),
        extra_claims={"auth_app": "pulsefit-super-admin"},
    )
    with client_with_db(FakeSession(scalar_results=[owner])) as client:
        res2 = client.get("/api/v1/auth/me", headers={"Authorization": f"Bearer {wrong_owner_token}"})
    assert res2.status_code == 403


def test_super_admin_me_and_logout_enforce_role_and_write_audit_log():
    owner = make_user(RoleName.GYM_OWNER, gym_id=uuid4())
    with client_with_db(FakeSession(), user=owner) as client:
        assert client.get("/api/v1/auth/super-admin/me").status_code == 403
        assert client.post("/api/v1/auth/super-admin/logout").status_code == 403
        assert client.get("/api/v1/developer/audit-logs").status_code == 403

    super_admin = make_user(RoleName.SUPER_ADMIN)
    super_admin.refresh_token_hash = "active-hash"
    db = FakeSession()
    with client_with_db(db, user=super_admin) as client:
        me = client.get("/api/v1/auth/super-admin/me")
        assert me.status_code == 200
        assert me.json()["role"] == RoleName.SUPER_ADMIN.value

        out = client.post("/api/v1/auth/super-admin/logout")
        assert out.status_code == 200
    assert super_admin.refresh_token_hash is None
    assert any(isinstance(item, AuditLog) and item.action == "super_admin.logout" for item in db.added)


def test_super_admin_mutations_write_audit_logs():
    super_admin = make_user(RoleName.SUPER_ADMIN)

    # 1. Create gym admin
    db1 = FakeSession(scalar_results=[None, None])
    with client_with_db(db1, user=super_admin) as client:
        res = client.post(
            "/api/v1/super-admin/gym-admin",
            json={
                "gym_name": "Apex Club",
                "gym_email": "apex@example.com",
                "admin_full_name": "Priya Patel",
                "admin_email": "priya@example.com",
                "admin_password": "Password123!",
            },
        )
    assert res.status_code == 201
    assert any(isinstance(item, AuditLog) and item.action == "gym_admin.created" for item in db1.added)

    # 2. Create platform plan
    db2 = FakeSession()
    with client_with_db(db2, user=super_admin) as client:
        res2 = client.post(
            "/api/v1/platform-plans",
            json={
                "slug": "pro-tier",
                "name": "Pro",
                "description": "Pro tier",
                "price_cents": 499900,
                "currency": "INR",
                "billing_period": "month",
                "member_limit": "Up to 1000 members",
                "features": ["All features"],
                "cta_label": "Start free",
                "trial_days": 30,
                "display_order": 5,
                "is_popular": False,
                "is_active": True,
            },
        )
    assert res2.status_code == 201
    assert any(isinstance(item, AuditLog) and item.action == "platform_plan.created" for item in db2.added)

    # 3. Deactivate platform plan
    plan = PlatformPlan(
        id=uuid4(),
        slug="pro-tier",
        name="Pro",
        description="Pro tier",
        price_cents=499900,
        currency="INR",
        billing_period="month",
        member_limit="Up to 1000",
        features=[],
        cta_label="Start",
        trial_days=30,
        display_order=1,
        is_popular=False,
        is_active=True,
    )
    db3 = FakeSession(scalar_results=[plan])
    with client_with_db(db3, user=super_admin) as client:
        res3 = client.delete(f"/api/v1/platform-plans/{plan.id}")
    assert res3.status_code == 200
    assert plan.is_active is False
    assert any(isinstance(item, AuditLog) and item.action == "platform_plan.deactivated" for item in db3.added)
