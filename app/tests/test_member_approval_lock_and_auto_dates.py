"""Unit and integration tests for Invitation Auto-Dates, Reception/Owner Approval, and Member Pending-Approval Lock."""
from __future__ import annotations

from datetime import UTC, date, datetime, timedelta
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.database.session import engine, get_db
from app.main import app
from app.models.enums import GymStatus, RoleName
from app.models.gym import Gym
from app.models.member import Member
from app.models.plans import MembershipPlan
from app.models.user import User
from app.schemas.existing_member_onboarding import ExistingMemberInviteCreateRequest
from app.services import existing_member_onboarding as onboarding_service
from app.services import invitations as invitation_service
from app.schemas.invitation import InvitationCreateRequest
from app.auth.passwords import hash_password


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


def _make_gym(db: Session) -> Gym:
    gym = Gym(
        name="ZD Fitness Approval Gym",
        code=f"ZD-{uuid4().hex[:6]}",
        email=f"gym-{uuid4().hex[:6]}@example.com",
        phone="+919800000001",
        status=GymStatus.ACTIVE.value,
        is_active=True,
        settings={
            "membership_payment_qr": {
                "payee_name": "ZD Fitness",
                "upi_id": "zdfitness@upi",
                "qr_image_url": "https://cdn.example.com/qr.png",
                "enabled": True,
            }
        },
    )
    db.add(gym)
    db.flush()
    return gym


def _make_staff(db: Session, gym: Gym, role: str) -> User:
    user = User(
        gym_id=gym.id,
        email=f"{role}-{uuid4().hex[:6]}@example.com",
        phone=f"+9198{uuid4().int % 100_000_000:08d}",
        full_name=f"ZD {role.title()}",
        role=role,
        hashed_password=hash_password("StaffPass123!"),
        is_active=True,
    )
    db.add(user)
    db.flush()
    return user


def _make_plan(db: Session, gym: Gym, *, name: str = "Basic Plan", duration_days: int = 30, price_cents: int = 99900) -> MembershipPlan:
    plan = MembershipPlan(
        gym_id=gym.id,
        name=name,
        duration_days=duration_days,
        price_cents=price_cents,
        currency="INR",
        is_active=True,
    )
    db.add(plan)
    db.flush()
    return plan


def test_new_member_claim_auto_dates_locked_until_receptionist_approval(db_session: Session) -> None:
    gym = _make_gym(db_session)
    owner = _make_staff(db_session, gym, RoleName.GYM_OWNER.value)
    receptionist = _make_staff(db_session, gym, RoleName.RECEPTIONIST.value)
    plan = _make_plan(db_session, gym, name="Basic Plan", duration_days=30, price_cents=99900)

    invite = onboarding_service.create_existing_member_invitation(
        db_session,
        owner,
        ExistingMemberInviteCreateRequest(phone="+919876500111", invited_name="Rohan Member"),
    )

    def override_db():
        yield db_session

    app.dependency_overrides[get_db] = override_db
    try:
        client = TestClient(app)

        # 1. New member signs up with plan ONLY (no manual start/expiry dates supplied!)
        member_email = f"rohan-{uuid4().hex[:6]}@example.com"
        res_submit = client.post(
            "/api/v1/invitations/claims/submit",
            json={
                "invitation_token": invite.token,
                "full_name": "Rohan Member",
                "email": member_email,
                "phone": "+919876500111",
                "password": "MemberPass123!",
                "membership_plan_id": str(plan.id),
                "has_receipt": False,
            },
        )
        assert res_submit.status_code == 201, res_submit.text
        submit_body = res_submit.json()
        claim = submit_body["claim"]
        auth = submit_body["auth"]

        # Auto-calculated dates and plan fee
        today = date.today()
        expected_end = today + timedelta(days=29)
        assert claim["original_join_date"] == today.isoformat()
        assert claim["claimed_expiry_date"] == expected_end.isoformat()
        assert claim["amount_paid_cents"] == 99900
        assert claim["currency"] == "INR"

        # Immediate auth response locks all operational features
        assert auth["user"]["access_restricted"] is True
        assert auth["user"]["restriction_reason"] == "member_pending_approval"

        # 2. Member CAN log in successfully, still receives access_restricted=True
        res_login = client.post(
            "/api/v1/auth/login",
            json={"email": member_email, "password": "MemberPass123!"},
        )
        assert res_login.status_code == 200, res_login.text
        login_body = res_login.json()
        assert login_body["user"]["access_restricted"] is True
        assert login_body["user"]["restriction_reason"] == "member_pending_approval"
        member_headers = {"Authorization": f"Bearer {login_body['tokens']['access_token']}"}

        # 3. Operational member functions are LOCKED (403 + X-Plan-Restriction: member_pending_approval)
        for blocked_path in ["/api/v1/member/dashboard", "/api/v1/member/workouts", "/api/v1/member/meals"]:
            res_blocked = client.get(blocked_path, headers=member_headers)
            assert res_blocked.status_code == 403, f"{blocked_path} should be locked"
            assert res_blocked.headers.get("X-Plan-Restriction") == "member_pending_approval"

        # 4. Activation / payment / profile status endpoints remain accessible while locked
        for allowed_path in [
            "/api/v1/auth/me",
            "/api/v1/member/profile",
            "/api/v1/member/membership",
            "/api/v1/membership-checkout/member",
        ]:
            res_allowed = client.get(allowed_path, headers=member_headers)
            assert res_allowed.status_code == 200, f"{allowed_path} failed: {res_allowed.text}"

        # 5. Receptionist logs in and approves claim starting TOMORROW (without manually passing end date!)
        res_rec_login = client.post(
            "/api/v1/auth/login",
            json={"email": receptionist.email, "password": "StaffPass123!"},
        )
        assert res_rec_login.status_code == 200
        rec_headers = {"Authorization": f"Bearer {res_rec_login.json()['tokens']['access_token']}"}

        tomorrow = today + timedelta(days=1)
        res_approve = client.post(
            f"/api/v1/invitations/claims/{claim['id']}/review",
            headers=rec_headers,
            json={
                "decision": "approve",
                "verified_plan_id": str(plan.id),
                "verified_join_date": tomorrow.isoformat(),
                "verified_amount_cents": 99900,
            },
        )
        assert res_approve.status_code == 200, res_approve.text
        approved_claim = res_approve.json()
        expected_approved_end = tomorrow + timedelta(days=29)
        assert approved_claim["status"] == "approved"
        assert approved_claim["verified_join_date"] == tomorrow.isoformat()
        assert approved_claim["verified_expiry_date"] == expected_approved_end.isoformat()

        # 6. Member is now UNLOCKED and can access operational app functions!
        res_me_after = client.get("/api/v1/auth/me", headers=member_headers)
        assert res_me_after.status_code == 200
        assert res_me_after.json()["access_restricted"] is False
        assert res_me_after.json()["restriction_reason"] is None

        res_dash_after = client.get("/api/v1/member/dashboard", headers=member_headers)
        assert res_dash_after.status_code == 200
    finally:
        app.dependency_overrides.clear()


def test_standard_invite_member_locked_until_qr_checkout_approved_with_start_date(db_session: Session) -> None:
    gym = _make_gym(db_session)
    owner = _make_staff(db_session, gym, RoleName.GYM_OWNER.value)
    plan = _make_plan(db_session, gym, name="Standard Plan", duration_days=90, price_cents=400000)

    created_inv = invitation_service.create_invitation(
        db_session,
        owner,
        InvitationCreateRequest(role=RoleName.MEMBER, expires_in_hours=48),
    )

    def override_db():
        yield db_session

    app.dependency_overrides[get_db] = override_db
    try:
        client = TestClient(app)
        member_email = f"stdmember-{uuid4().hex[:6]}@example.com"

        # 1. Member registers with standard invitation + selected plan -> immediately locked
        res_reg = client.post(
            "/api/v1/auth/register",
            json={
                "full_name": "Kiran Member",
                "email": member_email,
                "phone": "+919876500222",
                "password": "MemberPass123!",
                "invitation_token": created_inv.token,
                "membership_plan_id": str(plan.id),
            },
        )
        assert res_reg.status_code == 201, res_reg.text
        reg_body = res_reg.json()
        assert reg_body["user"]["access_restricted"] is True
        assert reg_body["user"]["restriction_reason"] == "member_pending_approval"
        member_headers = {"Authorization": f"Bearer {reg_body['tokens']['access_token']}"}

        # Dashboard is locked
        assert client.get("/api/v1/member/dashboard", headers=member_headers).status_code == 403

        # 2. Member submits UPI/QR payment while locked
        res_pay = client.post(
            "/api/v1/membership-checkout/member",
            headers=member_headers,
            json={
                "plan_uuid": str(plan.id),
                "method": "manual_qr",
                "quoted_amount_cents": 400000,
                "quoted_currency": "INR",
                "transaction_reference": "UTR987654321",
            },
        )
        assert res_pay.status_code == 201, res_pay.text
        payment_id = res_pay.json()["id"]

        # 3. Gym Owner approves QR payment starting tomorrow -> auto 90-day end date & member unlocked!
        owner_login = client.post(
            "/api/v1/auth/login",
            json={"email": owner.email, "password": "StaffPass123!"},
        )
        owner_headers = {"Authorization": f"Bearer {owner_login.json()['tokens']['access_token']}"}
        tomorrow = date.today() + timedelta(days=1)

        res_rev = client.post(
            f"/api/v1/membership-checkout/reviews/{payment_id}",
            headers=owner_headers,
            json={
                "decision": "approve",
                "verified_reference": "UTR987654321",
                "verified_amount_cents": 400000,
                "start_date": tomorrow.isoformat(),
            },
        )
        assert res_rev.status_code == 200, res_rev.text
        assert res_rev.json()["start_date"] == tomorrow.isoformat()
        assert res_rev.json()["expiry_date"] == (tomorrow + timedelta(days=89)).isoformat()

        # Member is now unlocked
        res_me = client.get("/api/v1/auth/me", headers=member_headers)
        assert res_me.status_code == 200
        assert res_me.json()["access_restricted"] is False
    finally:
        app.dependency_overrides.clear()


def test_pending_member_shows_in_payment_verification_requests_and_notifies_owner(db_session: Session) -> None:
    gym = _make_gym(db_session)
    owner = _make_staff(db_session, gym, RoleName.GYM_OWNER.value)
    plan = _make_plan(db_session, gym, name="Basic Plan", duration_days=30, price_cents=99900)

    invite = onboarding_service.create_existing_member_invitation(
        db_session,
        owner,
        ExistingMemberInviteCreateRequest(phone="+919876500333", invited_name="Suresh Pending"),
    )

    def override_db():
        yield db_session

    app.dependency_overrides[get_db] = override_db
    try:
        client = TestClient(app)
        member_email = f"suresh-{uuid4().hex[:6]}@example.com"

        # 1. New member submits onboarding profile (PENDING PAYMENT & APPROVAL)
        res_submit = client.post(
            "/api/v1/invitations/claims/submit",
            json={
                "invitation_token": invite.token,
                "full_name": "Suresh Pending",
                "email": member_email,
                "phone": "+919876500333",
                "password": "MemberPass123!",
                "membership_plan_id": str(plan.id),
                "has_receipt": False,
            },
        )
        assert res_submit.status_code == 201, res_submit.text
        member_headers = {"Authorization": f"Bearer {res_submit.json()['auth']['tokens']['access_token']}"}
        claim_id = res_submit.json()["claim"]["id"]

        # 2. Gym Owner logs in -> sees request in Payment verification requests (1)
        owner_login = client.post(
            "/api/v1/auth/login",
            json={"email": owner.email, "password": "StaffPass123!"},
        )
        assert owner_login.status_code == 200
        owner_headers = {"Authorization": f"Bearer {owner_login.json()['tokens']['access_token']}"}

        res_reviews = client.get("/api/v1/membership-checkout/reviews", headers=owner_headers)
        assert res_reviews.status_code == 200, res_reviews.text
        pending_reviews = res_reviews.json()
        assert len(pending_reviews) == 1
        req = pending_reviews[0]
        assert req["member_name"] == "Suresh Pending"
        assert req["plan_name"] == "Basic Plan"
        assert req["amount_cents"] == 99900
        assert req["method"] == "invitation_checkout"
        assert req["request_type"] == "new_member_approval"
        assert req["requires_reference_match"] is False

        # 3. Gym Owner received an unread notification routing to Payments
        res_notifs = client.get("/api/v1/notifications?unread_only=true", headers=owner_headers)
        assert res_notifs.status_code == 200, res_notifs.text
        notifs = res_notifs.json()
        assert any(
            n["route"] == "Payments"
            and "Suresh Pending" in n["body"]
            and "Basic Plan" in n["body"]
            for n in notifs
        ), f"Expected owner payment approval notification, got: {notifs}"

        # 4. Gym Owner approves directly under Payment verification requests starting tomorrow
        tomorrow = date.today() + timedelta(days=1)
        res_approve = client.post(
            f"/api/v1/membership-checkout/reviews/{req['id']}",
            headers=owner_headers,
            json={
                "decision": "approve",
                "verified_reference": "",
                "verified_amount_cents": 99900,
                "note": "Cash collected at front desk",
                "start_date": tomorrow.isoformat(),
            },
        )
        assert res_approve.status_code == 200, res_approve.text
        assert res_approve.json()["status"] == "paid"
        assert res_approve.json()["start_date"] == tomorrow.isoformat()
        assert res_approve.json()["expiry_date"] == (tomorrow + timedelta(days=29)).isoformat()

        # 5. Payment verification requests is now empty (0)
        res_reviews_after = client.get("/api/v1/membership-checkout/reviews", headers=owner_headers)
        assert res_reviews_after.status_code == 200
        assert res_reviews_after.json() == []

        # 6. Member is unlocked & linked claim is marked approved
        res_me = client.get("/api/v1/auth/me", headers=member_headers)
        assert res_me.status_code == 200
        assert res_me.json()["access_restricted"] is False

        res_claim = client.get(f"/api/v1/invitations/claims/{claim_id}", headers=owner_headers)
        assert res_claim.status_code == 200
        assert res_claim.json()["status"] == "approved"
    finally:
        app.dependency_overrides.clear()


def test_qr_submission_deduplicates_onboarding_placeholder_and_notifies_owner(db_session: Session) -> None:
    gym = _make_gym(db_session)
    owner = _make_staff(db_session, gym, RoleName.GYM_OWNER.value)
    plan = _make_plan(db_session, gym, name="Monthly Pro", duration_days=30, price_cents=149900)

    created_inv = invitation_service.create_invitation(
        db_session,
        owner,
        InvitationCreateRequest(role=RoleName.MEMBER, expires_in_hours=48),
    )

    def override_db():
        yield db_session

    app.dependency_overrides[get_db] = override_db
    try:
        client = TestClient(app)
        member_email = f"qrdedup-{uuid4().hex[:6]}@example.com"

        res_reg = client.post(
            "/api/v1/auth/register",
            json={
                "full_name": "Priya QR",
                "email": member_email,
                "phone": "+919876500444",
                "password": "MemberPass123!",
                "invitation_token": created_inv.token,
                "membership_plan_id": str(plan.id),
            },
        )
        assert res_reg.status_code == 201, res_reg.text
        member_headers = {"Authorization": f"Bearer {res_reg.json()['tokens']['access_token']}"}

        owner_login = client.post(
            "/api/v1/auth/login",
            json={"email": owner.email, "password": "StaffPass123!"},
        )
        owner_headers = {"Authorization": f"Bearer {owner_login.json()['tokens']['access_token']}"}

        # Before QR submission: onboarding placeholder shows up (1)
        rev_before = client.get("/api/v1/membership-checkout/reviews", headers=owner_headers).json()
        assert len(rev_before) == 1
        assert rev_before[0]["method"] == "invitation_checkout"

        # Member submits manual_qr UTR -> replaces placeholder so count stays 1 (no duplicate!)
        res_pay = client.post(
            "/api/v1/membership-checkout/member",
            headers=member_headers,
            json={
                "plan_uuid": str(plan.id),
                "method": "manual_qr",
                "quoted_amount_cents": 149900,
                "quoted_currency": "INR",
                "transaction_reference": "UTR555666777",
            },
        )
        assert res_pay.status_code == 201, res_pay.text

        rev_after = client.get("/api/v1/membership-checkout/reviews", headers=owner_headers).json()
        assert len(rev_after) == 1
        assert rev_after[0]["method"] == "manual_qr"
        assert rev_after[0]["transaction_reference"] == "UTR555666777"

        # Owner received notification for both signup and QR submission
        notifs = client.get("/api/v1/notifications", headers=owner_headers).json()
        assert any("UTR555666777" in n["body"] and n["route"] == "Payments" for n in notifs)
    finally:
        app.dependency_overrides.clear()


def test_preexisting_pending_payment_member_backfills_into_reviews(db_session: Session) -> None:
    gym = _make_gym(db_session)
    owner = _make_staff(db_session, gym, RoleName.GYM_OWNER.value)
    plan = _make_plan(db_session, gym, name="Legacy Plan", duration_days=30, price_cents=120000)

    legacy_user = User(
        gym_id=gym.id,
        email=f"legacy-{uuid4().hex[:6]}@example.com",
        phone="+919876500555",
        full_name="Legacy Pending",
        role=RoleName.MEMBER.value,
        hashed_password=hash_password("MemberPass123!"),
        is_active=True,
    )
    db_session.add(legacy_user)
    db_session.flush()

    legacy_member = Member(
        gym_id=gym.id,
        user_id=legacy_user.id,
        member_code=f"MBR-{legacy_user.id.hex[:8].upper()}",
        first_name="Legacy",
        last_name="Pending",
        email=legacy_user.email,
        phone=legacy_user.phone,
        membership_plan_id=plan.id,
        status="pending_payment",
        joined_at=datetime.now(UTC),
        emergency_contact={},
        extra_data={},
        is_active=True,
    )
    db_session.add(legacy_member)
    db_session.commit()

    def override_db():
        yield db_session

    app.dependency_overrides[get_db] = override_db
    try:
        client = TestClient(app)
        owner_login = client.post(
            "/api/v1/auth/login",
            json={"email": owner.email, "password": "StaffPass123!"},
        )
        owner_headers = {"Authorization": f"Bearer {owner_login.json()['tokens']['access_token']}"}

        res_reviews = client.get("/api/v1/membership-checkout/reviews", headers=owner_headers)
        assert res_reviews.status_code == 200, res_reviews.text
        rows = res_reviews.json()
        assert len(rows) == 1
        assert rows[0]["member_name"] == "Legacy Pending"
        assert rows[0]["plan_name"] == "Legacy Plan"
        assert rows[0]["amount_cents"] == 120000
    finally:
        app.dependency_overrides.clear()
