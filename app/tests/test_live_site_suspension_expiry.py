from contextlib import contextmanager
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient

from app.database.session import get_db
from app.dependencies.auth import get_current_user
from app.main import app
from app.models.billing import Subscription
from app.models.enums import GymStatus, RoleName
from app.models.gym import Gym
from app.models.platform_plan import PlatformPlan
from app.models.user import User
from app.services.gym_access import (
    is_subscription_expired_snapshot,
    public_gym_unavailable_message,
)


def make_super_admin() -> User:
    return User(
        id=uuid4(),
        gym_id=None,
        email="superadmin@pulsefit.io",
        full_name="PulseFit Super Admin",
        hashed_password="hashed",
        role=RoleName.SUPER_ADMIN.value,
        is_active=True,
    )


def make_gym(
    *,
    name: str = "Apex Strength",
    status: str = GymStatus.ACTIVE.value,
    is_active: bool = True,
    settings: dict | None = None,
) -> Gym:
    return Gym(
        id=uuid4(),
        name=name,
        code=f"APX-{str(uuid4())[:6].upper()}",
        status=status,
        email="owner@apex.example.com",
        phone="+919876543210",
        address="100 Main St",
        timezone="Asia/Kolkata",
        settings=dict(settings or {}),
        is_active=is_active,
        created_at=datetime.now(UTC),
        updated_at=datetime.now(UTC),
    )


def make_plan(*, name: str = "Pro", billing_period: str = "month", price_cents: int = 199900) -> PlatformPlan:
    return PlatformPlan(
        id=uuid4(),
        name=name,
        slug=name.lower().replace(" ", "-"),
        description="All gym tools",
        price_cents=price_cents,
        currency="INR",
        billing_period=billing_period,
        member_limit="Up to 500 members",
        cta_label="Start Free Trial",
        trial_days=14,
        features=["Live website"],
        is_active=True,
        created_at=datetime.now(UTC),
        updated_at=datetime.now(UTC),
    )


def make_subscription(
    gym_id,
    plan: PlatformPlan,
    *,
    status: str = "active",
    ends_at: datetime | None = None,
) -> Subscription:
    return Subscription(
        id=uuid4(),
        gym_id=gym_id,
        platform_plan_id=plan.id,
        plan_name=plan.name,
        status=status,
        amount_cents=plan.price_cents or 0,
        current_period_ends_at=ends_at,
        is_active=True,
        created_at=datetime.now(UTC),
        updated_at=datetime.now(UTC),
    )


class _ScalarsWrapper:
    def __init__(self, items):
        self._items = list(items)

    def all(self):
        return list(self._items)


class _ExecuteWrapper:
    def __init__(self, rows):
        self._rows = list(rows)

    def all(self):
        return list(self._rows)


class StatefulGymDB:
    """In-memory SQLAlchemy-compatible session double for live-site integration tests."""

    def __init__(self, *, gyms=None, subscriptions=None, plans=None, directory_rows=None):
        self.gyms = {g.id: g for g in (gyms or [])}
        self.subscriptions = {s.gym_id: s for s in (subscriptions or [])}
        self.plans = {p.id: p for p in (plans or [])}
        self.directory_rows = list(directory_rows or [])
        self.added = []
        self.commits = 0

    def get(self, model, key):
        if model is Gym:
            return self.gyms.get(key)
        return None

    def scalar(self, statement):
        sql = str(statement)
        params = list(statement.compile().params.values())
        if "FROM gyms" in sql:
            gym = next((self.gyms[p] for p in params if p in self.gyms), None)
            if gym is None:
                return None
            if "gyms.is_active IS true" in sql and not gym.is_active:
                return None
            return gym
        if "FROM subscriptions" in sql:
            return next((self.subscriptions[p] for p in params if p in self.subscriptions), None)
        if "FROM platform_plans" in sql:
            plan = next((self.plans[p] for p in params if p in self.plans), None)
            if plan is None:
                return None
            if "platform_plans.is_active IS true" in sql and not plan.is_active:
                return None
            return plan
        return None

    def scalars(self, _statement):
        return _ScalarsWrapper([])

    def execute(self, statement):
        sql = str(statement)
        if "FROM gyms" in sql:
            rows = []
            for row in self.directory_rows:
                mapping = row._mapping
                if "gyms.status =" in sql and mapping.get("status") != GymStatus.ACTIVE.value:
                    continue
                rows.append(row)
            return _ExecuteWrapper(rows)
        return _ExecuteWrapper([])

    def add(self, instance):
        if getattr(instance, "id", None) is None:
            instance.id = uuid4()
        now = datetime.now(UTC)
        if getattr(instance, "created_at", None) is None:
            instance.created_at = now
        if getattr(instance, "updated_at", None) is None:
            instance.updated_at = now
        if isinstance(instance, Subscription):
            self.subscriptions[instance.gym_id] = instance
        elif isinstance(instance, Gym):
            self.gyms[instance.id] = instance
        self.added.append(instance)

    def flush(self):
        return None

    def commit(self):
        self.commits += 1

    def refresh(self, _instance):
        return None


@contextmanager
def open_client(db: StatefulGymDB, user: User | None = None):
    previous = app.dependency_overrides.copy()
    app.dependency_overrides[get_db] = lambda: db
    if user is not None:
        app.dependency_overrides[get_current_user] = lambda: user
    try:
        with TestClient(app) as client:
            yield client
    finally:
        app.dependency_overrides.clear()
        app.dependency_overrides.update(previous)


# ---------------------------------------------------------------------------
# Unit tests: subscription expiry & public error classification
# ---------------------------------------------------------------------------


def test_subscription_expiry_snapshot_handles_active_expired_past_due_cancelled_and_grace():
    now = datetime(2026, 6, 15, 12, 0, tzinfo=UTC)
    future = now + timedelta(days=10)
    past = now - timedelta(seconds=1)
    naive_past = past.replace(tzinfo=None)

    assert is_subscription_expired_snapshot({}, "active", future, now=now) == (False, None)
    assert is_subscription_expired_snapshot({}, "trialing", future, now=now) == (False, None)
    assert is_subscription_expired_snapshot({}, "active", past, now=now) == (True, "platform_expired")
    assert is_subscription_expired_snapshot({}, "trialing", past, now=now) == (True, "platform_expired")
    assert is_subscription_expired_snapshot({}, "active", naive_past, now=now) == (True, "platform_expired")
    assert is_subscription_expired_snapshot({}, "expired", future, now=now) == (True, "platform_expired")
    assert is_subscription_expired_snapshot({}, "cancelled", future, now=now) == (True, "platform_expired")
    assert is_subscription_expired_snapshot({}, "past_due", future, now=now) == (True, "platform_unpaid")

    # Active future grace overrides an expired period until grace ends.
    grace_future = {"payment_grace_ends_at": (now + timedelta(days=3)).isoformat()}
    assert is_subscription_expired_snapshot(grace_future, "expired", past, now=now) == (False, None)

    grace_past = {"payment_grace_ends_at": (now - timedelta(minutes=1)).isoformat()}
    assert is_subscription_expired_snapshot(grace_past, "active", future, now=now) == (True, "platform_unpaid")


def test_public_gym_unavailable_messages_match_each_offline_reason():
    active = make_gym(status="active", is_active=True)
    assert public_gym_unavailable_message(active) is None

    manual = make_gym(status="suspended", settings={"suspension_reason": "manual"})
    assert "suspended by PulseFit administration" in public_gym_unavailable_message(manual)

    expired = make_gym(status="suspended", settings={"suspension_reason": "platform_expired"})
    assert "plan has expired" in public_gym_unavailable_message(expired)

    unpaid = make_gym(status="suspended", settings={"suspension_reason": "platform_unpaid"})
    assert "payment is overdue" in public_gym_unavailable_message(unpaid)

    deleted = make_gym(status="deleted", is_active=False)
    assert "deactivated" in public_gym_unavailable_message(deleted)


# ---------------------------------------------------------------------------
# Integration tests: Super Admin suspension / plan expiry -> live site offline
# ---------------------------------------------------------------------------


def test_live_site_auto_goes_offline_on_manual_suspend_and_recovers_on_reactivate():
    admin = make_super_admin()
    plan = make_plan()
    gym = make_gym()
    sub = make_subscription(gym.id, plan, status="active", ends_at=datetime.now(UTC) + timedelta(days=20))
    db = StatefulGymDB(gyms=[gym], subscriptions=[sub], plans=[plan])

    with open_client(db, admin) as client:
        # 1. Active gym live site is accessible.
        live = client.get(f"/api/v1/gyms/public/{gym.id}/website")
        assert live.status_code == 200
        assert live.json()["name"] == gym.name

        # 2. Super Admin suspends the gym manually.
        suspend_res = client.post(f"/api/v1/gyms/{gym.id}/suspend?reason=manual")
        assert suspend_res.status_code == 200
        assert gym.status == GymStatus.SUSPENDED.value

        # 3. Live site automatically goes offline with a clear 403 error message.
        offline = client.get(f"/api/v1/gyms/public/{gym.id}/website")
        assert offline.status_code == 403
        assert "suspended by PulseFit administration" in offline.json()["detail"]

        # 4. Public inquiry submission is also rejected with the same 403 error.
        inquiry = client.post(
            f"/api/v1/gyms/public/{gym.id}/inquiries",
            json={
                "full_name": "Riya Verma",
                "phone": "+919876543210",
                "primary_goal": "weight_loss",
                "consent": True,
            },
        )
        assert inquiry.status_code == 403
        assert "suspended by PulseFit administration" in inquiry.json()["detail"]

        # 5. Super Admin reactivates the gym -> live site automatically returns online.
        reactivate = client.post(
            f"/api/v1/gyms/{gym.id}/reactivate",
            json={"platform_plan_id": str(plan.id), "activation_type": "paid"},
        )
        assert reactivate.status_code == 200
        restored = client.get(f"/api/v1/gyms/public/{gym.id}/website")
        assert restored.status_code == 200
        assert restored.json()["id"] == str(gym.id)


def test_live_site_shows_overdue_payment_message_on_unpaid_suspension():
    admin = make_super_admin()
    plan = make_plan()
    gym = make_gym()
    sub = make_subscription(gym.id, plan, status="active", ends_at=datetime.now(UTC) + timedelta(days=10))
    db = StatefulGymDB(gyms=[gym], subscriptions=[sub], plans=[plan])

    with open_client(db, admin) as client:
        assert client.post(f"/api/v1/gyms/{gym.id}/suspend?reason=platform_unpaid").status_code == 200
        live = client.get(f"/api/v1/gyms/public/{gym.id}/website")
        assert live.status_code == 403
        assert "payment is overdue" in live.json()["detail"]


def test_live_site_automatically_shuts_down_when_platform_plan_expires():
    plan = make_plan()
    gym = make_gym(status="active", is_active=True)
    sub = make_subscription(gym.id, plan, status="active", ends_at=datetime.now(UTC) - timedelta(minutes=5))
    db = StatefulGymDB(gyms=[gym], subscriptions=[sub], plans=[plan])

    with open_client(db) as client:
        response = client.get(f"/api/v1/gyms/public/{gym.id}/website")
        assert response.status_code == 403
        assert "plan has expired" in response.json()["detail"]
        # Automatically persisted suspension state on the gym record.
        assert gym.status == GymStatus.SUSPENDED.value
        assert gym.settings["suspension_reason"] == "platform_expired"
        assert db.commits >= 1

        inquiry = client.post(
            f"/api/v1/gyms/public/{gym.id}/inquiries",
            json={
                "full_name": "Karan Mehta",
                "phone": "+919876543211",
                "primary_goal": "muscle_gain",
                "consent": True,
            },
        )
        assert inquiry.status_code == 403
        assert "plan has expired" in inquiry.json()["detail"]


@pytest.mark.parametrize(
    ("sub_status", "offset_days", "expected_phrase", "expected_reason"),
    [
        ("trialing", -1, "plan has expired", "platform_expired"),
        ("expired", 15, "plan has expired", "platform_expired"),
        ("cancelled", 15, "plan has expired", "platform_expired"),
        ("past_due", 15, "payment is overdue", "platform_unpaid"),
    ],
)
def test_live_site_blocks_expired_trial_cancelled_and_past_due_plans(
    sub_status, offset_days, expected_phrase, expected_reason
):
    plan = make_plan()
    gym = make_gym(status="active", is_active=True)
    sub = make_subscription(
        gym.id,
        plan,
        status=sub_status,
        ends_at=datetime.now(UTC) + timedelta(days=offset_days),
    )
    db = StatefulGymDB(gyms=[gym], subscriptions=[sub], plans=[plan])

    with open_client(db) as client:
        response = client.get(f"/api/v1/gyms/public/{gym.id}/website")
        assert response.status_code == 403
        assert expected_phrase in response.json()["detail"]
        assert gym.status == GymStatus.SUSPENDED.value
        assert gym.settings["suspension_reason"] == expected_reason


def test_payment_grace_keeps_live_site_online_until_deadline_or_manual_suspend():
    admin = make_super_admin()
    plan = make_plan()
    gym = make_gym(status="suspended", settings={"suspension_reason": "platform_expired"})
    sub = make_subscription(gym.id, plan, status="expired", ends_at=datetime.now(UTC) - timedelta(days=3))
    db = StatefulGymDB(gyms=[gym], subscriptions=[sub], plans=[plan])

    with open_client(db, admin) as client:
        # Initially offline because plan expired.
        assert client.get(f"/api/v1/gyms/public/{gym.id}/website").status_code == 403

        # Grant 5-day payment grace -> live site comes online during grace.
        grace_res = client.post(f"/api/v1/gyms/{gym.id}/payment-grace", json={"days": 5})
        assert grace_res.status_code == 200
        assert client.get(f"/api/v1/gyms/public/{gym.id}/website").status_code == 200

        # Explicit Super Admin suspension overrides active grace and clears stale grace fields.
        assert client.post(f"/api/v1/gyms/{gym.id}/suspend?reason=manual").status_code == 200
        assert "payment_grace_ends_at" not in gym.settings
        blocked = client.get(f"/api/v1/gyms/public/{gym.id}/website")
        assert blocked.status_code == 403
        assert "suspended by PulseFit administration" in blocked.json()["detail"]

        # Re-grant grace and let grace expire -> auto-suspends with payment overdue message.
        assert client.post(f"/api/v1/gyms/{gym.id}/payment-grace", json={"days": 3}).status_code == 200
        gym.settings["payment_grace_ends_at"] = (datetime.now(UTC) - timedelta(seconds=5)).isoformat()
        expired_grace = client.get(f"/api/v1/gyms/public/{gym.id}/website")
        assert expired_grace.status_code == 403
        assert "payment is overdue" in expired_grace.json()["detail"]
        assert gym.status == GymStatus.SUSPENDED.value
        assert gym.settings["suspension_reason"] == "platform_unpaid"


def test_super_admin_subscription_status_change_updates_live_site_immediately():
    admin = make_super_admin()
    plan = make_plan()
    gym = make_gym()
    sub = make_subscription(gym.id, plan, status="active", ends_at=datetime.now(UTC) + timedelta(days=20))
    db = StatefulGymDB(gyms=[gym], subscriptions=[sub], plans=[plan])

    with open_client(db, admin) as client:
        assert client.get(f"/api/v1/gyms/public/{gym.id}/website").status_code == 200

        # Super Admin marks subscription expired via developer portal.
        expire_res = client.patch(
            f"/api/v1/developer/gyms/{gym.id}/subscription",
            json={"platform_plan_id": str(plan.id), "status": "expired"},
        )
        assert expire_res.status_code == 200
        assert gym.status == GymStatus.SUSPENDED.value

        offline = client.get(f"/api/v1/gyms/public/{gym.id}/website")
        assert offline.status_code == 403
        assert "plan has expired" in offline.json()["detail"]

        # Super Admin sets subscription back to active -> live site automatically recovers.
        renew_res = client.patch(
            f"/api/v1/developer/gyms/{gym.id}/subscription",
            json={"platform_plan_id": str(plan.id), "status": "active"},
        )
        assert renew_res.status_code == 200
        assert gym.status == GymStatus.ACTIVE.value
        assert client.get(f"/api/v1/gyms/public/{gym.id}/website").status_code == 200


def test_deleted_gym_returns_403_deactivated_and_missing_gym_returns_404():
    admin = make_super_admin()
    gym = make_gym()
    db = StatefulGymDB(gyms=[gym])

    with open_client(db, admin) as client:
        assert client.delete(f"/api/v1/gyms/{gym.id}").status_code == 200
        deactivated = client.get(f"/api/v1/gyms/public/{gym.id}/website")
        assert deactivated.status_code == 403
        assert "deactivated" in deactivated.json()["detail"]

        missing = client.get(f"/api/v1/gyms/public/{uuid4()}/website")
        assert missing.status_code == 404


def test_public_directory_excludes_suspended_and_expired_gyms():
    now = datetime.now(UTC)

    def row(name, status, sub_status, ends_at, settings=None):
        return SimpleNamespace(
            _mapping={
                "id": uuid4(),
                "name": name,
                "code": name[:4].upper(),
                "status": status,
                "email": None,
                "phone": None,
                "address": None,
                "settings": settings or {},
                "plan_name": "Pro",
                "subscription_status": sub_status,
                "subscription_ends_at": ends_at,
                "created_at": now,
            }
        )

    rows = [
        row("Active Valid Gym", "active", "active", now + timedelta(days=15)),
        row(
            "Grace Window Gym",
            "active",
            "expired",
            now - timedelta(days=2),
            settings={"payment_grace_ends_at": (now + timedelta(days=5)).isoformat()},
        ),
        row("Suspended Gym", "suspended", "active", now + timedelta(days=15)),
        row("Expired Plan Gym", "active", "active", now - timedelta(minutes=10)),
        row("Past Due Gym", "active", "past_due", now + timedelta(days=10)),
    ]
    db = StatefulGymDB(directory_rows=rows)

    with open_client(db) as client:
        response = client.get("/api/v1/gyms/public/directory")
        assert response.status_code == 200
        names = [item["name"] for item in response.json()]
        assert names == ["Active Valid Gym", "Grace Window Gym"]
