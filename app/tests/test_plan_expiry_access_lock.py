from datetime import UTC, date, datetime, timedelta
from types import SimpleNamespace
from uuid import uuid4

import pytest
from fastapi import HTTPException
from fastapi.security import HTTPAuthorizationCredentials

from app.api.v1 import gyms as gyms_endpoint
from app.api.v1 import membership_checkout as checkout_endpoint
from app.auth.jwt import create_token
from app.auth.passwords import hash_password
from app.dependencies import auth as auth_dep
from app.models.billing import Payment, Subscription
from app.models.enums import GymStatus, RoleName
from app.models.gym import Gym
from app.models.member import Member
from app.models.platform_plan import PlatformPlan
from app.models.user import User
from app.schemas.auth import LoginRequest
from app.schemas.gym import GymSubscriptionRenewalRequest
from app.services import auth as auth_service
from app.services import gym_access


def _make_gym(*, status: str = GymStatus.ACTIVE.value, is_active: bool = True, settings: dict | None = None):
    return Gym(
        id=uuid4(),
        name="Apex Pulse Gym",
        code=f"APX-{str(uuid4())[:6].upper()}",
        status=status,
        email="owner@apex.example.com",
        phone="9876543210",
        timezone="UTC",
        settings=dict(settings or {}),
        is_active=is_active,
        created_at=datetime.now(UTC),
        updated_at=datetime.now(UTC),
    )


def _make_user(*, role: str, gym_id, email: str, password: str = "StrongPass123!"):
    return User(
        id=uuid4(),
        gym_id=gym_id,
        email=email,
        full_name="Test Account",
        hashed_password=hash_password(password),
        role=role,
        is_active=True,
        is_email_verified=True,
        profile={},
        created_at=datetime.now(UTC),
        updated_at=datetime.now(UTC),
    )


def _make_member(*, gym_id, user_id, expiry_date: date | None, status: str = "active"):
    return Member(
        id=uuid4(),
        gym_id=gym_id,
        user_id=user_id,
        member_code=f"MBR-{str(uuid4())[:8].upper()}",
        first_name="Asha",
        last_name="Patil",
        email="asha@example.com",
        status=status,
        joined_at=datetime.now(UTC),
        membership_starts_at=expiry_date - timedelta(days=29) if expiry_date else None,
        membership_ends_at=expiry_date,
        emergency_contact={},
        extra_data={},
        is_active=True,
        created_at=datetime.now(UTC),
        updated_at=datetime.now(UTC),
    )


def _make_platform_plan(name: str = "Pro Plan", price_cents: int = 199900):
    return PlatformPlan(
        id=uuid4(),
        name=name,
        slug=name.lower().replace(" ", "-"),
        description="Full SaaS features",
        price_cents=price_cents,
        currency="INR",
        billing_period="month",
        member_limit="Up to 500 members",
        cta_label="Renew",
        trial_days=14,
        features=["All modules"],
        is_active=True,
        created_at=datetime.now(UTC),
        updated_at=datetime.now(UTC),
    )


class StatefulAccessDB:
    """In-memory session double supporting User, Gym, Member, Subscription, PlatformPlan."""

    def __init__(self, *, users=None, gyms=None, members=None, subscriptions=None, plans=None):
        self.users = list(users or [])
        self.gyms = {g.id: g for g in (gyms or [])}
        self.members = list(members or [])
        self.subscriptions = {s.gym_id: s for s in (subscriptions or [])}
        self.plans = {p.id: p for p in (plans or [])}
        self.added = []
        self.commits = 0

    def get(self, model, pk):
        if model is Gym:
            return self.gyms.get(pk)
        if model is PlatformPlan:
            return self.plans.get(pk)
        return None

    def scalar(self, stmt):
        sql = str(stmt)
        params = list(stmt.compile().params.values())
        if "FROM users" in sql:
            for u in self.users:
                if (u.id in params or u.email.lower() in [str(p).lower() for p in params]) and u.is_active:
                    return u
            return None
        if "FROM gyms" in sql:
            for g in self.gyms.values():
                if g.id in params:
                    if "gyms.is_active IS true" in sql and not g.is_active:
                        return None
                    return g
            return None
        if "FROM members" in sql:
            for m in self.members:
                if (m.user_id in params or m.id in params) and m.is_active:
                    return m
            return None
        if "FROM subscriptions" in sql:
            for s in self.subscriptions.values():
                if s.gym_id in params:
                    return s
            return None
        if "FROM platform_plans" in sql:
            for p in self.plans.values():
                if p.id in params and p.is_active:
                    return p
            return None
        return None

    def scalars(self, stmt):
        return SimpleNamespace(all=lambda: [])

    def add(self, obj):
        self.added.append(obj)
        if isinstance(obj, Subscription):
            self.subscriptions[obj.gym_id] = obj

    def commit(self):
        self.commits += 1

    def refresh(self, obj):
        pass


def _fake_request(method: str, path: str):
    return SimpleNamespace(method=method, url=SimpleNamespace(path=path))


# ---------------------------------------------------------------------------
# 1. Route allowlist helpers
# ---------------------------------------------------------------------------
def test_route_allowlists_cover_activation_only_and_block_operational_routes():
    # Expired Member allowlist
    for method, path in [
        ("GET", "/api/v1/auth/me"),
        ("POST", "/api/v1/auth/logout"),
        ("GET", "/api/v1/member/membership"),
        ("GET", "/api/v1/member/payments"),
        ("GET", f"/api/v1/member/payments/{uuid4()}/receipt"),
        ("GET", "/api/v1/member/notifications"),
        ("GET", "/api/v1/membership-checkout/member"),
        ("POST", "/api/v1/membership-checkout/member"),
        ("POST", f"/api/v1/membership-checkout/member/{uuid4()}/check"),
    ]:
        assert auth_dep.is_expired_member_allowed_route(method, path) is True, f"Should allow {method} {path}"

    for method, path in [
        ("GET", "/api/v1/member/dashboard"),
        ("GET", "/api/v1/member/workouts"),
        ("GET", "/api/v1/member/meals"),
        ("GET", "/api/v1/member/attendance"),
        ("POST", "/api/v1/member/attendance/check-in"),
        ("GET", "/api/v1/member/classes"),
        ("GET", "/api/v1/member/progress"),
        ("GET", "/api/v1/member/goals"),
        ("GET", "/api/v1/member/rewards"),
        ("GET", "/api/v1/member/trainer"),
        ("GET", "/api/v1/member/activity"),
        ("POST", "/api/v1/attendance/member-pass/qr"),
    ]:
        assert auth_dep.is_expired_member_allowed_route(method, path) is False, f"Should block {method} {path}"

    # Expired Gym Owner allowlist
    for method, path in [
        ("GET", "/api/v1/auth/me"),
        ("POST", "/api/v1/auth/logout"),
        ("GET", "/api/v1/gyms/me"),
        ("GET", "/api/v1/gyms/me/subscription"),
        ("POST", "/api/v1/gyms/me/subscription/renewal-request"),
        ("GET", "/api/v1/gyms/me/support-tickets"),
        ("POST", "/api/v1/gyms/me/support-tickets"),
    ]:
        assert auth_dep.is_expired_owner_allowed_route(method, path) is True, f"Should allow {method} {path}"

    for method, path in [
        ("GET", "/api/v1/members"),
        ("POST", "/api/v1/members"),
        ("GET", "/api/v1/payments"),
        ("GET", "/api/v1/attendance"),
        ("GET", "/api/v1/trainers"),
        ("GET", "/api/v1/reports/overview"),
        ("PATCH", "/api/v1/gyms/me"),
        ("GET", "/api/v1/staff"),
    ]:
        assert auth_dep.is_expired_owner_allowed_route(method, path) is False, f"Should block {method} {path}"


# ---------------------------------------------------------------------------
# 2. Expired Member lock & automatic unlock after reactivation/resubscription
# ---------------------------------------------------------------------------
def test_expired_member_is_locked_to_activation_routes_and_unlocks_on_reactivation():
    gym = _make_gym()
    user = _make_user(role=RoleName.MEMBER.value, gym_id=gym.id, email="member@example.com")
    expired_on = date.today() - timedelta(days=3)
    member = _make_member(gym_id=gym.id, user_id=user.id, expiry_date=expired_on, status="active")
    db = StatefulAccessDB(users=[user], gyms=[gym], members=[member])

    token = create_token(
        subject=user.id,
        gym_id=gym.id,
        role=user.role,
        token_type="access",
        permissions=[],
        expires_delta=timedelta(minutes=30),
    )
    creds = HTTPAuthorizationCredentials(scheme="Bearer", credentials=token)

    # 1. `/auth/me` works and reports `access_restricted=True, restriction_reason="member_plan_expired"`
    resolved_user = auth_dep.get_current_user(creds, db, _fake_request("GET", "/api/v1/auth/me"))
    me = auth_service.get_authenticated_user(resolved_user, db=db)
    assert me.access_restricted is True
    assert me.restriction_reason == "member_plan_expired"
    assert me.plan_expiry_date == expired_on.isoformat()

    # 2. Membership & checkout endpoints succeed while expired
    assert auth_dep.get_current_user(creds, db, _fake_request("GET", "/api/v1/member/membership")).id == user.id
    assert auth_dep.get_current_user(creds, db, _fake_request("POST", "/api/v1/membership-checkout/member")).id == user.id

    # 3. Operational member routes (workouts, meals, attendance, dashboard) are BLOCKED with 403 + X-Plan-Restriction
    for blocked_path in [
        "/api/v1/member/dashboard",
        "/api/v1/member/workouts",
        "/api/v1/member/meals",
        "/api/v1/member/attendance",
        "/api/v1/member/classes",
    ]:
        with pytest.raises(HTTPException) as exc:
            auth_dep.get_current_user(creds, db, _fake_request("GET", blocked_path))
        assert exc.value.status_code == 403
        assert exc.value.headers["X-Plan-Restriction"] == "member_plan_expired"

    # 4. Member resubscribes / gym approves payment -> activate() extends membership_ends_at into future
    payment = Payment(
        id=uuid4(),
        gym_id=gym.id,
        member_id=member.id,
        membership_plan_id=uuid4(),
        amount_cents=150000,
        currency="INR",
        method="manual_qr",
        status="pending",
        provider_reference="UTR123456",
        extra_data={"duration_days": 30, "plan_name": "Monthly Pro", "gym_timezone": "UTC"},
    )
    checkout_endpoint.activate(db, payment, actor_id=uuid4())
    assert member.status == "active"
    assert member.membership_ends_at >= date.today()

    # 5. All previously disabled routes immediately UNLOCK and `/auth/me` clears restriction
    me_after = auth_service.get_authenticated_user(resolved_user, db=db)
    assert me_after.access_restricted is False
    assert me_after.restriction_reason is None
    assert auth_dep.get_current_user(creds, db, _fake_request("GET", "/api/v1/member/dashboard")).id == user.id
    assert auth_dep.get_current_user(creds, db, _fake_request("GET", "/api/v1/member/workouts")).id == user.id
    assert auth_dep.get_current_user(creds, db, _fake_request("GET", "/api/v1/member/attendance")).id == user.id


# ---------------------------------------------------------------------------
# 3. Expired Gym Owner lock, renewal request & Super Admin reactivation unlock
# ---------------------------------------------------------------------------
def test_expired_gym_owner_can_only_use_activation_window_and_unlocks_on_reactivation():
    plan = _make_platform_plan("Pro Club", 299900)
    gym = _make_gym(status=GymStatus.ACTIVE.value)
    expired_sub = Subscription(
        id=uuid4(),
        gym_id=gym.id,
        platform_plan_id=plan.id,
        plan_name=plan.name,
        status="active",
        amount_cents=plan.price_cents,
        current_period_ends_at=datetime.now(UTC) - timedelta(days=2),
        is_active=True,
        created_at=datetime.now(UTC) - timedelta(days=32),
        updated_at=datetime.now(UTC) - timedelta(days=32),
    )
    owner = _make_user(role=RoleName.GYM_OWNER.value, gym_id=gym.id, email="owner@apex.example.com")
    staff = _make_user(role=RoleName.RECEPTIONIST.value, gym_id=gym.id, email="desk@apex.example.com")
    super_admin = _make_user(role=RoleName.SUPER_ADMIN.value, gym_id=None, email="sa@pulsefit.io")
    db = StatefulAccessDB(
        users=[owner, staff, super_admin],
        gyms=[gym],
        subscriptions=[expired_sub],
        plans=[plan],
    )

    # 1. Expired gym owner CAN log in and receives `access_restricted=True, restriction_reason="gym_plan_expired"`
    auth_res = auth_service.login(db, LoginRequest(email=owner.email, password="StrongPass123!"))
    assert auth_res.user.access_restricted is True
    assert auth_res.user.restriction_reason == "gym_plan_expired"
    assert gym.status == GymStatus.SUSPENDED.value

    # Non-owner staff of an expired gym are STILL blocked from logging in!
    with pytest.raises(HTTPException) as staff_exc:
        auth_service.login(db, LoginRequest(email=staff.email, password="StrongPass123!"))
    assert staff_exc.value.status_code == 403

    owner_creds = HTTPAuthorizationCredentials(scheme="Bearer", credentials=auth_res.tokens.access_token)

    # 2. Owner CAN access activation endpoints (/auth/me, /gyms/me/subscription, /gyms/me/subscription/renewal-request)
    assert auth_dep.get_current_user(owner_creds, db, _fake_request("GET", "/api/v1/auth/me")).id == owner.id
    assert auth_dep.get_current_user(owner_creds, db, _fake_request("GET", "/api/v1/gyms/me/subscription")).id == owner.id
    assert auth_dep.get_current_user(
        owner_creds, db, _fake_request("POST", "/api/v1/gyms/me/subscription/renewal-request")
    ).id == owner.id

    # 3. Owner CANNOT access operational endpoints (members, payments, attendance, PATCH /gyms/me)
    for method, blocked_path in [
        ("GET", "/api/v1/members"),
        ("GET", "/api/v1/payments"),
        ("GET", "/api/v1/attendance"),
        ("PATCH", "/api/v1/gyms/me"),
    ]:
        with pytest.raises(HTTPException) as exc:
            auth_dep.get_current_user(owner_creds, db, _fake_request(method, blocked_path))
        assert exc.value.status_code == 403
        assert exc.value.headers["X-Plan-Restriction"] == "gym_plan_expired"

    # 4. Owner submits renewal request -> persisted in gym.settings & visible on /gyms/me/subscription
    renewal_res = gyms_endpoint.request_subscription_renewal(
        GymSubscriptionRenewalRequest(
            platform_plan_id=plan.id,
            payment_reference="UTR-RENEW-9988",
            note="Paid via UPI for monthly renewal",
        ),
        gym_id=gym.id,
        db=db,
        current_user=owner,
    )
    assert renewal_res.status == "pending_review"
    assert renewal_res.plan_name == "Pro Club"
    assert gym.settings["platform_renewal_request"]["ticket_id"] == renewal_res.ticket_id

    sub_read = gyms_endpoint.get_my_subscription(gym_id=gym.id, db=db, current_user=owner)
    assert sub_read.pending_renewal_request["ticket_id"] == renewal_res.ticket_id

    # 5. Super Admin reactivates gym -> clears suspension & pending renewal request -> ALL routes unlock!
    gyms_endpoint.reactivate_gym(
        gym.id,
        gyms_endpoint.GymActivation(platform_plan_id=plan.id, activation_type="paid"),
        db=db,
        current_user=super_admin,
    )
    assert gym.status == GymStatus.ACTIVE.value
    assert "platform_renewal_request" not in gym.settings

    me_unlocked = auth_service.get_authenticated_user(owner, db=db)
    assert me_unlocked.access_restricted is False
    assert me_unlocked.restriction_reason is None
    assert auth_dep.get_current_user(owner_creds, db, _fake_request("GET", "/api/v1/members")).id == owner.id
    assert auth_dep.get_current_user(owner_creds, db, _fake_request("PATCH", "/api/v1/gyms/me")).id == owner.id


def test_manually_suspended_gym_still_blocks_owner_completely():
    gym = _make_gym(status=GymStatus.SUSPENDED.value, settings={"suspension_reason": "manual"})
    owner = _make_user(role=RoleName.GYM_OWNER.value, gym_id=gym.id, email="blocked@apex.example.com")
    db = StatefulAccessDB(users=[owner], gyms=[gym])

    with pytest.raises(HTTPException) as exc:
        auth_service.login(db, LoginRequest(email=owner.email, password="StrongPass123!"))
    assert exc.value.status_code == 403
    assert "Contact the application owner" in exc.value.detail


def test_direct_get_current_user_without_request_still_works_for_websockets():
    gym = _make_gym(status=GymStatus.ACTIVE.value)
    owner = _make_user(role=RoleName.GYM_OWNER.value, gym_id=gym.id, email="ws@apex.example.com")
    db = StatefulAccessDB(users=[owner], gyms=[gym])
    token = create_token(
        subject=owner.id,
        gym_id=gym.id,
        role=owner.role,
        token_type="access",
        permissions=[],
        expires_delta=timedelta(minutes=30),
    )
    creds = HTTPAuthorizationCredentials(scheme="Bearer", credentials=token)

    # Positional 2-arg call matching `notifications._authenticate_socket`
    user = auth_dep.get_current_user(creds, db)
    assert user.id == owner.id
