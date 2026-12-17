"""Unit and integration tests for Attendance Reader Authorization, Open API Security, and Database Hardening."""
from __future__ import annotations

from datetime import UTC, date, datetime, timedelta
from unittest.mock import MagicMock
from uuid import uuid4

import pytest
from fastapi import HTTPException
from fastapi.routing import APIRoute
from fastapi.testclient import TestClient
from pydantic import ValidationError
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError, OperationalError
from sqlalchemy.orm import Session

from app.database import session as db_session_module
from app.database.session import engine, get_db
from app.dependencies.auth import get_current_user
from app.dependencies.tenant import get_current_gym_id
from app.main import app
from app.models.attendance import AttendanceReaderDevice
from app.models.audit import AuditLog
from app.models.enums import GymStatus, ReaderDeviceStatus, RoleName
from app.models.gym import Gym
from app.models.plans import MembershipPlan
from app.models.user import User
from app.schemas.existing_member_onboarding import (
    ExistingMemberClaimSubmitRequest,
    ExistingMemberClaimUpdateRequest,
    ExistingMemberInviteCreateRequest,
    ReceiptScanRequest,
)
from app.services import attendance_verification as att_service
from app.services import existing_member_onboarding as onboarding_service
from app.services.attendance_crypto import hash_device_identifier


# ---------------------------------------------------------------------------
# Fixtures & Helpers
# ---------------------------------------------------------------------------

@pytest.fixture
def db_session():
    connection = engine.connect()
    transaction = connection.begin()
    session = Session(bind=connection, join_transaction_mode="create_savepoint", expire_on_commit=False)
    try:
        yield session
    finally:
        session.close()
        transaction.rollback()
        connection.close()


def _make_gym(db: Session, *, require_authorized_reader: bool = False, name: str = "Security Test Gym") -> Gym:
    gym = Gym(
        name=name,
        code=f"SG-{uuid4().hex[:6]}",
        email=f"gym-{uuid4().hex[:6]}@example.com",
        phone="+15550001000",
        status=GymStatus.ACTIVE.value,
        is_active=True,
        settings={
            "attendance_policy": {
                "nfc_enabled": True,
                "qr_enabled": True,
                "require_authorized_reader": require_authorized_reader,
            }
        },
    )
    db.add(gym)
    db.flush()
    return gym


def _make_user(
    db: Session,
    *,
    gym_id,
    role: str,
    email_verified: bool = True,
    profile: dict | None = None,
) -> User:
    user = User(
        gym_id=gym_id,
        email=f"{role}-{uuid4().hex[:6]}@example.com",
        phone=f"+1555{uuid4().int % 10_000_000:07d}",
        full_name=f"Test {role.title()}",
        role=role,
        hashed_password="not-a-real-bcrypt-hash",
        is_email_verified=email_verified,
        is_active=True,
        profile=dict(profile or {}),
    )
    db.add(user)
    db.flush()
    return user


def _make_plan(db: Session, gym: Gym, name: str = "Pro Annual") -> MembershipPlan:
    plan = MembershipPlan(
        gym_id=gym.id,
        name=name,
        duration_days=365,
        price_cents=99900,
        currency="USD",
        is_active=True,
    )
    db.add(plan)
    db.flush()
    return plan


def _reset_rate_limiter_storage() -> None:
    middleware = getattr(app, "middleware_stack", None)
    visited = set()
    cur = middleware
    while cur is not None and id(cur) not in visited:
        visited.add(id(cur))
        storage = getattr(cur, "storage", None)
        if storage is not None:
            in_mem = getattr(storage, "in_memory", storage)
            if hasattr(in_mem, "requests"):
                in_mem.requests.clear()
            if hasattr(in_mem, "last_seen"):
                in_mem.last_seen.clear()
            break
        cur = getattr(cur, "app", None)


# ---------------------------------------------------------------------------
# UNIT TESTS
# ---------------------------------------------------------------------------

def test_unit_resolve_reader_owner_auto_authorizes_unregistered_device(db_session: Session) -> None:
    gym = _make_gym(db_session, require_authorized_reader=True)
    owner = _make_user(db_session, gym_id=gym.id, role=RoleName.GYM_OWNER.value)
    policy = att_service.get_gym_attendance_policy(gym)
    device_id = f"owner-browser-{uuid4()}"

    reader, err_code, err_msg = att_service._resolve_reader_device(
        db_session,
        gym_id=gym.id,
        policy=policy,
        reader_device_id=None,
        device_identifier=device_id,
        actor=owner,
        audit_ctx=att_service.RequestAuditContext(user_agent="Mozilla/5.0 (Windows NT 10.0)"),
    )

    assert err_code is None
    assert err_msg is None
    assert reader is not None
    assert reader.status == ReaderDeviceStatus.ACTIVE.value
    assert reader.authorized_by_user_id == owner.id
    assert reader.platform == "web"

    audit = db_session.scalar(
        select(AuditLog).where(
            AuditLog.gym_id == gym.id,
            AuditLog.action == "attendance.reader.auto_authorized_owner",
            AuditLog.resource_id == reader.id,
        )
    )
    assert audit is not None


def test_unit_resolve_reader_owner_auto_upgrades_pending_device(db_session: Session) -> None:
    gym = _make_gym(db_session, require_authorized_reader=True)
    owner = _make_user(db_session, gym_id=gym.id, role=RoleName.GYM_OWNER.value)
    policy = att_service.get_gym_attendance_policy(gym)
    device_id = f"pending-device-{uuid4()}"

    pending_reader = AttendanceReaderDevice(
        gym_id=gym.id,
        device_identifier_hash=hash_device_identifier(device_id),
        device_label="Reception Desk",
        platform="android",
        status=ReaderDeviceStatus.PENDING.value,
        is_active=True,
    )
    db_session.add(pending_reader)
    db_session.flush()

    reader, err_code, _ = att_service._resolve_reader_device(
        db_session,
        gym_id=gym.id,
        policy=policy,
        reader_device_id=None,
        device_identifier=device_id,
        actor=owner,
    )

    assert err_code is None
    assert reader is not None
    assert reader.id == pending_reader.id
    assert reader.status == ReaderDeviceStatus.ACTIVE.value
    assert reader.authorized_by_user_id == owner.id


def test_unit_resolve_reader_revoked_device_blocked_even_for_owner(db_session: Session) -> None:
    gym = _make_gym(db_session, require_authorized_reader=True)
    owner = _make_user(db_session, gym_id=gym.id, role=RoleName.GYM_OWNER.value)
    policy = att_service.get_gym_attendance_policy(gym)
    device_id = f"revoked-device-{uuid4()}"

    revoked_reader = AttendanceReaderDevice(
        gym_id=gym.id,
        device_identifier_hash=hash_device_identifier(device_id),
        device_label="Stolen Tablet",
        platform="android",
        status=ReaderDeviceStatus.REVOKED.value,
        revoked_at=datetime.now(UTC),
        revoked_by=owner.id,
        is_active=True,
    )
    db_session.add(revoked_reader)
    db_session.flush()

    reader, err_code, err_msg = att_service._resolve_reader_device(
        db_session,
        gym_id=gym.id,
        policy=policy,
        reader_device_id=None,
        device_identifier=device_id,
        actor=owner,
    )

    assert reader is not None
    assert err_code == "READER_REVOKED"
    assert "revoked" in (err_msg or "").lower()


def test_unit_resolve_reader_non_owner_unregistered_blocked_until_approved(db_session: Session) -> None:
    gym = _make_gym(db_session, require_authorized_reader=True)
    owner = _make_user(db_session, gym_id=gym.id, role=RoleName.GYM_OWNER.value)
    receptionist = _make_user(db_session, gym_id=gym.id, role=RoleName.RECEPTIONIST.value)
    policy = att_service.get_gym_attendance_policy(gym)
    device_id = f"staff-phone-{uuid4()}"

    # 1. Unregistered staff device is blocked
    reader, err_code, _ = att_service._resolve_reader_device(
        db_session,
        gym_id=gym.id,
        policy=policy,
        reader_device_id=None,
        device_identifier=device_id,
        actor=receptionist,
    )
    assert reader is None
    assert err_code == "READER_NOT_AUTHORIZED"

    # 2. Owner registers & approves the device -> staff passes
    approved = AttendanceReaderDevice(
        gym_id=gym.id,
        authorized_by_user_id=owner.id,
        assigned_user_id=receptionist.id,
        device_identifier_hash=hash_device_identifier(device_id),
        device_label="Front Desk Android",
        platform="android",
        status=ReaderDeviceStatus.ACTIVE.value,
        authorized_at=datetime.now(UTC),
        is_active=True,
    )
    db_session.add(approved)
    db_session.flush()

    reader2, err_code2, _ = att_service._resolve_reader_device(
        db_session,
        gym_id=gym.id,
        policy=policy,
        reader_device_id=None,
        device_identifier=device_id,
        actor=receptionist,
    )
    assert err_code2 is None
    assert reader2 is not None
    assert reader2.id == approved.id


def test_unit_receipt_scan_and_claim_url_and_size_validation() -> None:
    # Malicious schemes must be rejected
    for bad_url in [
        "javascript:alert(1)",
        "vbscript:msgbox(1)",
        "data:text/html;base64,PHNjcmlwdD4=",
        "file:///etc/passwd",
        "//evil.example.com/phish.png",
    ]:
        with pytest.raises(ValidationError):
            ReceiptScanRequest(invitation_token="t" * 32, receipt_url=bad_url)
        with pytest.raises(ValidationError):
            ExistingMemberClaimUpdateRequest(receipt_url=bad_url)

    # Oversized OCR payload rejected (DoS / regex backtracking protection)
    with pytest.raises(ValidationError):
        ReceiptScanRequest(invitation_token="t" * 32, ocr_text="A" * 10001)

    # Safe URLs accepted
    ok1 = ReceiptScanRequest(invitation_token="t" * 32, receipt_url="https://cdn.pulsefit.app/receipts/123.png", ocr_text="Paid $50")
    assert ok1.receipt_url == "https://cdn.pulsefit.app/receipts/123.png"
    ok2 = ExistingMemberClaimUpdateRequest(receipt_url="/uploads/receipt-1.jpg")
    assert ok2.receipt_url == "/uploads/receipt-1.jpg"


def test_unit_get_db_rolls_back_on_exception_and_always_closes(monkeypatch: pytest.MonkeyPatch) -> None:
    fake_session = MagicMock()
    monkeypatch.setattr(db_session_module, "SessionLocal", lambda: fake_session)

    gen = db_session_module.get_db()
    yielded = next(gen)
    assert yielded is fake_session

    with pytest.raises(RuntimeError, match="boom"):
        gen.throw(RuntimeError("boom"))

    fake_session.rollback.assert_called_once()
    fake_session.close.assert_called_once()


def test_unit_require_gym_scope_blocks_super_admin_without_gym_id() -> None:
    sa = User(
        id=uuid4(),
        gym_id=None,
        email="sa@example.com",
        full_name="Super Admin",
        role=RoleName.SUPER_ADMIN.value,
        hashed_password="hash",
    )
    with pytest.raises(HTTPException) as exc:
        onboarding_service._require_gym_scope(sa)
    assert exc.value.status_code == 409


# ---------------------------------------------------------------------------
# INTEGRATION TESTS
# ---------------------------------------------------------------------------

def test_integration_open_api_route_audit_and_auth_enforcement() -> None:
    """Verify the exact set of open routes matches the security allowlist and protected routes reject anonymous callers."""
    auth_dep_names = {
        "get_current_user",
        "get_current_gym_id",
        "require_super_admin",
        "require_member_user",
        "require_permission",
        "oauth2_scheme",
    }
    expected_public_routes = {
        ("GET", "/"),
        ("GET", "/health"),
        ("GET", "/ready"),
        ("GET", "/favicon.ico"),
        ("GET", "/api/v1/"),
        ("POST", "/api/v1/auth/register/owner"),
        ("POST", "/api/v1/auth/register"),
        ("POST", "/api/v1/auth/login"),
        ("POST", "/api/v1/auth/super-admin/login"),
        ("POST", "/api/v1/auth/refresh"),
        ("POST", "/api/v1/auth/super-admin/refresh"),
        ("POST", "/api/v1/auth/forgot-password"),
        ("POST", "/api/v1/auth/reset-password"),
        ("POST", "/api/v1/auth/verify-email"),
        ("POST", "/api/v1/invitations/validate"),
        ("POST", "/api/v1/invitations/claims/scan-receipt"),
        ("POST", "/api/v1/invitations/claims/submit"),
        ("GET", "/api/v1/platform-plans/public"),
        ("POST", "/api/v1/gym-inquiries"),
        ("GET", "/api/v1/gyms/public/options"),
        ("GET", "/api/v1/gyms/public/directory"),
        ("GET", "/api/v1/gyms/public/{gym_id}/website"),
        ("POST", "/api/v1/gyms/public/{gym_id}/inquiries"),
    }

    def collect_dep_names(dependant) -> set[str]:
        names = set()
        if dependant.call is not None:
            names.add(getattr(dependant.call, "__name__", str(dependant.call)))
        for sub in dependant.dependencies:
            names |= collect_dep_names(sub)
        return names

    discovered_open: set[tuple[str, str]] = set()
    for route in app.routes:
        if not isinstance(route, APIRoute):
            continue
        if route.path in {"/docs", "/docs/oauth2-redirect", "/redoc", "/api/v1/openapi.json"}:
            continue
        dep_names = collect_dep_names(route.dependant)
        if not (dep_names & auth_dep_names):
            for method in sorted(route.methods - {"HEAD", "OPTIONS"}):
                discovered_open.add((method, route.path))

    # No undocumented / accidentally unauthenticated route may exist!
    unexpected_open = discovered_open - expected_public_routes
    assert unexpected_open == set(), f"Unexpected unauthenticated routes detected: {unexpected_open}"

    # Verify representative sensitive endpoints reject unauthenticated callers with 401
    protected_probes = [
        ("GET", "/api/v1/auth/me"),
        ("GET", "/api/v1/auth/security-events"),
        ("GET", "/api/v1/members"),
        ("GET", "/api/v1/attendance"),
        ("POST", "/api/v1/attendance/qr/issue"),
        ("GET", "/api/v1/payments"),
        ("GET", "/api/v1/diet-plans"),
        ("GET", "/api/v1/users"),
        ("GET", "/api/v1/reports/dashboard"),
        ("GET", "/api/v1/member/dashboard"),
        ("GET", "/api/v1/gyms"),
        ("GET", "/api/v1/auth/super-admin/me"),
        ("GET", "/api/v1/invitations"),
        ("GET", "/api/v1/invitations/claims"),
    ]
    with TestClient(app) as client:
        for method, path in protected_probes:
            resp = client.request(method, path)
            assert resp.status_code == 401, f"{method} {path} returned {resp.status_code} without auth"


def test_integration_attendance_qr_issue_owner_auto_authorizes_and_staff_enforced(db_session: Session) -> None:
    gym = _make_gym(db_session, require_authorized_reader=True)
    owner = _make_user(db_session, gym_id=gym.id, role=RoleName.GYM_OWNER.value)
    receptionist = _make_user(db_session, gym_id=gym.id, role=RoleName.RECEPTIONIST.value)

    active_user = {"user": owner}

    def override_db():
        yield db_session

    app.dependency_overrides[get_db] = override_db
    app.dependency_overrides[get_current_user] = lambda: active_user["user"]
    app.dependency_overrides[get_current_gym_id] = lambda: gym.id

    try:
        client = TestClient(app)

        # 1. Gym Owner scans/issues desk QR from unregistered browser -> auto-authorized (201)
        owner_dev = f"owner-desk-{uuid4()}"
        res_owner = client.post(
            "/api/v1/attendance/qr/issue",
            json={"mode": "gym_session", "action_hint": "auto", "device_identifier": owner_dev},
        )
        assert res_owner.status_code == 201, res_owner.text
        assert res_owner.json()["token"].startswith("pfqr1:")

        # 2. Receptionist with unregistered device -> 403 READER_NOT_AUTHORIZED
        active_user["user"] = receptionist
        staff_dev = f"frontdesk-{uuid4()}"
        res_staff_blocked = client.post(
            "/api/v1/attendance/qr/issue",
            json={"mode": "gym_session", "action_hint": "auto", "device_identifier": staff_dev},
        )
        assert res_staff_blocked.status_code == 403
        assert res_staff_blocked.headers.get("X-Attendance-Error-Code") == "READER_NOT_AUTHORIZED"

        # 3. Receptionist registers device -> status="pending"
        res_reg = client.post(
            "/api/v1/attendance/readers/register",
            json={
                "device_identifier": staff_dev,
                "device_label": "Reception Android",
                "platform": "android",
                "supports_nfc_reader": True,
                "supports_qr_scanner": True,
            },
        )
        assert res_reg.status_code == 201
        reader_id = res_reg.json()["id"]
        assert res_reg.json()["status"] == "pending"

        # 4. Owner authorizes the reception device -> status="active"
        active_user["user"] = owner
        res_auth = client.post(f"/api/v1/attendance/readers/{reader_id}/authorize")
        assert res_auth.status_code == 200
        assert res_auth.json()["status"] == "active"

        # 5. Receptionist can now issue desk QR seamlessly -> 201
        active_user["user"] = receptionist
        res_staff_ok = client.post(
            "/api/v1/attendance/qr/issue",
            json={"mode": "gym_session", "action_hint": "auto", "device_identifier": staff_dev},
        )
        assert res_staff_ok.status_code == 201
    finally:
        app.dependency_overrides.clear()


def test_integration_confirm_pending_contact_blocks_hardcoded_otp_and_super_admin(
    db_session: Session, monkeypatch
) -> None:
    gym = _make_gym(db_session)
    owner = _make_user(
        db_session,
        gym_id=gym.id,
        role=RoleName.GYM_OWNER.value,
        email_verified=True,
        profile={"pending_email": "attacker@example.com"},
    )
    super_admin = _make_user(
        db_session,
        gym_id=None,
        role=RoleName.SUPER_ADMIN.value,
        email_verified=True,
        profile={"pending_email": "sa-new@example.com", "email_otp": "654321"},
    )
    active_user = {"user": owner}

    def override_db():
        yield db_session

    app.dependency_overrides[get_db] = override_db
    app.dependency_overrides[get_current_user] = lambda: active_user["user"]

    try:
        client = TestClient(app)

        # 1. Hardcoded "123456" bypass MUST FAIL when no OTP is stored
        res_bypass = client.post(
            "/api/v1/auth/confirm-pending-contact",
            json={"contact_type": "email", "otp_code": "123456"},
        )
        assert res_bypass.status_code == 400
        assert owner.email != "attacker@example.com"

        # 2. Super Admin MUST be blocked (403)
        active_user["user"] = super_admin
        res_sa = client.post(
            "/api/v1/auth/confirm-pending-contact",
            json={"contact_type": "email", "otp_code": "654321"},
        )
        assert res_sa.status_code == 403

        # 3. Genuine flow: PATCH /auth/me generates a hashed 6-digit OTP and confirm accepts it
        from app.api.v1 import auth as auth_router

        monkeypatch.setattr(auth_router.secrets, "randbelow", lambda _n: 482913)
        active_user["user"] = owner
        new_email = f"verified-{uuid4().hex[:6]}@example.com"
        res_patch = client.patch("/api/v1/auth/me", json={"email": new_email})
        assert res_patch.status_code == 200
        assert owner.profile.get("email_otp") is None
        assert str(owner.profile.get("email_otp_hash", "")).startswith("sha256$")
        assert owner.profile.get("email_otp_expires_at") is not None
        assert "email_otp_hash" not in res_patch.json()["profile"]

        res_confirm = client.post(
            "/api/v1/auth/confirm-pending-contact",
            json={"contact_type": "email", "otp_code": "482913"},
        )
        assert res_confirm.status_code == 200
        assert res_confirm.json()["email"] == new_email
    finally:
        app.dependency_overrides.clear()


def test_integration_security_events_and_public_directory_query_bounds(db_session: Session) -> None:
    gym = _make_gym(db_session)
    owner = _make_user(db_session, gym_id=gym.id, role=RoleName.GYM_OWNER.value)

    def override_db():
        yield db_session

    app.dependency_overrides[get_db] = override_db
    app.dependency_overrides[get_current_user] = lambda: owner

    try:
        client = TestClient(app)
        assert client.get("/api/v1/auth/security-events?limit=999").status_code == 422
        assert client.get("/api/v1/auth/security-events?limit=0").status_code == 422
        assert client.get("/api/v1/gyms/public/directory?limit=999").status_code == 422
        assert client.get("/api/v1/gyms/public/directory?skip=-1").status_code == 422
        assert client.get("/api/v1/gyms/public/options?limit=999").status_code == 422
        assert client.get("/api/v1/auth/gyms").status_code == 404
    finally:
        app.dependency_overrides.clear()


def test_integration_scan_receipt_validation_and_rate_limit(db_session: Session) -> None:
    gym = _make_gym(db_session, name="Receipt Scan Gym")
    owner = _make_user(db_session, gym_id=gym.id, role=RoleName.GYM_OWNER.value)
    invite = onboarding_service.create_existing_member_invitation(
        db_session,
        owner,
        ExistingMemberInviteCreateRequest(phone="+15557778899", invited_name="Receipt Member"),
    )

    def override_db():
        yield db_session

    app.dependency_overrides[get_db] = override_db
    try:
        with TestClient(app) as client:
            # Warm middleware stack then reset rate limiter buckets
            client.get("/health")
            _reset_rate_limiter_storage()

            # Missing invitation_token rejected with 422
            r_missing_token = client.post(
                "/api/v1/invitations/claims/scan-receipt",
                json={"ocr_text": "Paid $50.00 on 2026-01-10"},
            )
            assert r_missing_token.status_code == 422

            # Bogus/unknown invitation_token rejected with 400
            r_bad_token = client.post(
                "/api/v1/invitations/claims/scan-receipt",
                json={"invitation_token": "x" * 32, "ocr_text": "Paid $50.00 on 2026-01-10"},
            )
            assert r_bad_token.status_code == 400

            # Unsafe scheme rejected with 422
            r_bad_url = client.post(
                "/api/v1/invitations/claims/scan-receipt",
                json={"invitation_token": invite.token, "receipt_url": "javascript:alert(1)"},
            )
            assert r_bad_url.status_code == 422

            # Oversized OCR text rejected with 422
            r_huge = client.post(
                "/api/v1/invitations/claims/scan-receipt",
                json={"invitation_token": invite.token, "ocr_text": "X" * 10001},
            )
            assert r_huge.status_code == 422

            # Dedicated 20/min rate limit enforced (reset bucket after validation checks)
            _reset_rate_limiter_storage()
            for idx in range(20):
                resp = client.post(
                    "/api/v1/invitations/claims/scan-receipt",
                    json={"invitation_token": invite.token, "ocr_text": f"Paid $50.00 on 2026-01-10 #{idx}"},
                )
                assert resp.status_code == 200
                assert resp.headers.get("X-RateLimit-Limit") == "20"

            blocked = client.post(
                "/api/v1/invitations/claims/scan-receipt",
                json={"invitation_token": invite.token, "ocr_text": "Paid $50.00 on 2026-01-10 #overflow"},
            )
            assert blocked.status_code == 429
            assert blocked.json()["error"]["code"] == "RATE_LIMIT_EXCEEDED"
            _reset_rate_limiter_storage()
    finally:
        app.dependency_overrides.clear()


def test_integration_cross_tenant_claim_plan_idor_blocked(db_session: Session) -> None:
    gym_a = _make_gym(db_session, name="Gym Alpha")
    gym_b = _make_gym(db_session, name="Gym Beta")
    owner_a = _make_user(db_session, gym_id=gym_a.id, role=RoleName.GYM_OWNER.value)
    plan_a = _make_plan(db_session, gym_a, name="Alpha Annual")
    plan_b = _make_plan(db_session, gym_b, name="Beta Annual")

    invite = onboarding_service.create_existing_member_invitation(
        db_session,
        owner_a,
        ExistingMemberInviteCreateRequest(phone="+15557770001", invited_name="IDOR Tester"),
    )
    _, claim = onboarding_service.submit_claim(
        db_session,
        ExistingMemberClaimSubmitRequest(
            invitation_token=invite.token,
            full_name="IDOR Tester",
            email=f"idor-{uuid4().hex[:6]}@example.com",
            phone="+15557770001",
            password="StrongPassword123!",
            membership_plan_id=plan_a.id,
            original_join_date=date.today() - timedelta(days=30),
            claimed_expiry_date=date.today() + timedelta(days=180),
            amount_paid_cents=99900,
        ),
    )

    member_user = db_session.scalar(select(User).where(User.id == claim.user_id))
    assert member_user is not None

    active_user = {"user": owner_a}

    def override_db():
        yield db_session

    app.dependency_overrides[get_db] = override_db
    app.dependency_overrides[get_current_user] = lambda: active_user["user"]
    app.dependency_overrides[get_current_gym_id] = lambda: gym_a.id

    try:
        client = TestClient(app)

        # 1. Owner tries to approve claim with Gym B's plan_id -> blocked (400)
        res_bad_review = client.post(
            f"/api/v1/invitations/claims/{claim.id}/review",
            json={"decision": "approve", "verified_plan_id": str(plan_b.id)},
        )
        assert res_bad_review.status_code == 400
        assert "not found in this gym" in res_bad_review.json()["detail"].lower()

        # 2. Owner requests clarification
        res_clar = client.post(
            f"/api/v1/invitations/claims/{claim.id}/review",
            json={"decision": "request_clarification", "clarification_notes": "Please upload receipt"},
        )
        assert res_clar.status_code == 200

        # 3. Member tries to inject Gym B's plan_id during clarification update -> blocked (400)
        active_user["user"] = member_user
        res_idor = client.patch(
            f"/api/v1/invitations/claims/{claim.id}",
            json={"membership_plan_id": str(plan_b.id)},
        )
        assert res_idor.status_code == 400
        assert "not valid for this gym" in res_idor.json()["detail"].lower()

        # 4. Member tries to set expiry earlier than join date -> blocked (400)
        res_bad_dates = client.patch(
            f"/api/v1/invitations/claims/{claim.id}",
            json={
                "original_join_date": str(date.today()),
                "claimed_expiry_date": str(date.today() - timedelta(days=10)),
            },
        )
        assert res_bad_dates.status_code == 400
    finally:
        app.dependency_overrides.clear()


def test_integration_database_error_handler_sanitizes_responses() -> None:
    class FailingOperationalDb:
        def scalars(self, *_args, **_kwargs):
            raise OperationalError(
                "SELECT * FROM secret_internal_table",
                {},
                RuntimeError("password=supersecret_db_pw"),
            )

        def execute(self, *_args, **_kwargs):
            raise OperationalError(
                "SELECT * FROM secret_internal_table",
                {},
                RuntimeError("password=supersecret_db_pw"),
            )

    class FailingIntegrityDb:
        def scalars(self, *_args, **_kwargs):
            raise IntegrityError(
                "INSERT INTO secret_table",
                {},
                RuntimeError("duplicate key value violates unique constraint secret_idx"),
            )

        def execute(self, *_args, **_kwargs):
            raise IntegrityError(
                "INSERT INTO secret_table",
                {},
                RuntimeError("duplicate key value violates unique constraint secret_idx"),
            )

    try:
        # 1. OperationalError -> sanitized 503 DATABASE_UNAVAILABLE
        app.dependency_overrides[get_db] = lambda: (yield FailingOperationalDb())
        with TestClient(app, raise_server_exceptions=False) as client:
            res_op = client.get("/api/v1/gyms/public/options")
        assert res_op.status_code == 503
        body_op = res_op.json()
        assert body_op["error"]["code"] == "DATABASE_UNAVAILABLE"
        assert body_op["error"]["requestId"]
        assert "secret_internal_table" not in res_op.text
        assert "supersecret_db_pw" not in res_op.text

        # 2. IntegrityError -> sanitized 409 DATABASE_CONFLICT
        app.dependency_overrides[get_db] = lambda: (yield FailingIntegrityDb())
        with TestClient(app, raise_server_exceptions=False) as client:
            res_int = client.get("/api/v1/gyms/public/options")
        assert res_int.status_code == 409
        body_int = res_int.json()
        assert body_int["error"]["code"] == "DATABASE_CONFLICT"
        assert "secret_idx" not in res_int.text
    finally:
        app.dependency_overrides.clear()


def test_integration_web_auth_refresh_uses_httponly_cookie(db_session: Session) -> None:
    from app.auth.passwords import hash_password

    gym = _make_gym(db_session, name="Cookie Auth Gym")
    raw_password = "StrongCookiePass123!"
    user = User(
        gym_id=gym.id,
        email=f"cookie-{uuid4().hex[:6]}@example.com",
        hashed_password=hash_password(raw_password),
        full_name="Cookie Owner",
        role=RoleName.GYM_OWNER.value,
        is_active=True,
    )
    db_session.add(user)
    db_session.commit()

    def override_db():
        yield db_session

    app.dependency_overrides[get_db] = override_db
    try:
        with TestClient(app) as client:
            client.get("/health")
            _reset_rate_limiter_storage()

            login_res = client.post(
                "/api/v1/auth/login",
                json={"email": user.email, "password": raw_password},
            )
            assert login_res.status_code == 200
            set_cookie_header = login_res.headers.get("set-cookie", "")
            assert "pulsefit_refresh_token=" in set_cookie_header
            assert "httponly" in set_cookie_header.lower()
            access_token = login_res.json()["tokens"]["access_token"]

            # Empty body relies on HttpOnly cookie automatically stored in TestClient cookie jar.
            refresh_res = client.post("/api/v1/auth/refresh", json={})
            assert refresh_res.status_code == 200
            refreshed = refresh_res.json()
            assert refreshed["access_token"]
            assert refreshed["refresh_token"]

            logout_res = client.post(
                "/api/v1/auth/logout",
                headers={"Authorization": f"Bearer {refreshed['access_token']}"},
            )
            assert logout_res.status_code == 200
            clear_cookie_header = logout_res.headers.get("set-cookie", "")
            assert "pulsefit_refresh_token=" in clear_cookie_header

            # Reusing revoked cookie or empty body now fails with 401
            post_logout_refresh = client.post("/api/v1/auth/refresh", json={})
            assert post_logout_refresh.status_code == 401
            _reset_rate_limiter_storage()
    finally:
        app.dependency_overrides.clear()
