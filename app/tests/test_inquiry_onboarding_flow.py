"""Integration tests for the Inquiries -> Invitations -> Member Claims -> Joined lifecycle."""
from __future__ import annotations

from datetime import date, timedelta
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient
from sqlalchemy.orm import Session

from app.database.session import engine, get_db
from app.dependencies.auth import get_current_user
from app.dependencies.tenant import get_current_gym_id
from app.main import app
from app.models.enums import GymStatus, RoleName
from app.models.gym import Gym
from app.models.plans import MembershipPlan
from app.models.user import User
from app.schemas.existing_member_onboarding import (
    ExistingMemberClaimReviewRequest,
    ExistingMemberClaimSubmitRequest,
)
from app.services import existing_member_onboarding as onboarding_service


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


def _make_gym(db: Session, name: str) -> Gym:
    gym = Gym(
        name=name,
        code=f"INQ-{uuid4().hex[:6]}",
        email=f"gym-{uuid4().hex[:6]}@example.com",
        phone="+15550009999",
        status=GymStatus.ACTIVE.value,
        is_active=True,
    )
    db.add(gym)
    db.flush()
    return gym


def _make_owner(db: Session, gym: Gym) -> User:
    owner = User(
        gym_id=gym.id,
        email=f"owner-{uuid4().hex[:6]}@example.com",
        phone="+15550008888",
        full_name="ZD Owner",
        role=RoleName.GYM_OWNER.value,
        hashed_password="hash",
        is_active=True,
    )
    db.add(owner)
    db.flush()
    return owner


def _make_plan(db: Session, gym: Gym) -> MembershipPlan:
    plan = MembershipPlan(
        gym_id=gym.id,
        name="Quarterly Pro",
        duration_days=90,
        price_cents=299900,
        currency="INR",
        is_active=True,
    )
    db.add(plan)
    db.flush()
    return plan


def test_inquiry_tracks_invitation_sent_claim_pending_and_member_joined(db_session: Session) -> None:
    gym = _make_gym(db_session, "ZD Fitness")
    owner = _make_owner(db_session, gym)
    plan = _make_plan(db_session, gym)

    def override_db():
        yield db_session

    app.dependency_overrides[get_db] = override_db
    app.dependency_overrides[get_current_user] = lambda: owner
    app.dependency_overrides[get_current_gym_id] = lambda: gym.id

    try:
        client = TestClient(app)

        # 1. Create inquiry -> not_invited
        res_create = client.post(
            "/api/v1/member-inquiries",
            json={
                "full_name": "Ganesh Raskar",
                "phone": "+913021456987",
                "email": "ganesh.lead@example.com",
                "primary_goal": "muscle_gain",
                "message": "Interested in evening batch",
            },
        )
        assert res_create.status_code == 201, res_create.text
        inquiry = res_create.json()
        inquiry_id = inquiry["id"]
        assert inquiry["invitation_sent"] is False
        assert inquiry["member_joined"] is False
        assert inquiry["onboarding_stage"] == "not_invited"

        # 2. Owner creates Member Invitation (phone formatted with spaces / without +91 prefix)
        res_inv = client.post(
            "/api/v1/invitations/existing-member",
            json={
                "phone": "30214 56987",
                "invited_name": "Ganesh Raskar",
                "expires_in_hours": 168,
            },
        )
        assert res_inv.status_code == 201, res_inv.text
        invite_data = res_inv.json()

        # Inquiry list & detail immediately show Invitation Sent (not joined yet)
        res_detail_after_inv = client.get(f"/api/v1/member-inquiries/{inquiry_id}")
        assert res_detail_after_inv.status_code == 200
        inq_after_inv = res_detail_after_inv.json()
        assert inq_after_inv["invitation_sent"] is True
        assert inq_after_inv["invitation_id"] == invite_data["id"]
        assert inq_after_inv["invitation_status"] == "active"
        assert inq_after_inv["member_joined"] is False
        assert inq_after_inv["onboarding_stage"] == "invitation_sent"

        # 3. Lead submits claim -> inquiry shows claim_pending (not yet approved/joined)
        _, claim_read = onboarding_service.submit_claim(
            db_session,
            ExistingMemberClaimSubmitRequest(
                invitation_token=invite_data["token"],
                full_name="Ganesh Raskar",
                email="ganesh.lead@example.com",
                phone="+913021456987",
                password="StrongPassword123!",
                membership_plan_id=plan.id,
                original_join_date=date.today() - timedelta(days=5),
                claimed_expiry_date=date.today() + timedelta(days=85),
                amount_paid_cents=299900,
                currency="INR",
            ),
        )

        res_after_claim = client.get(f"/api/v1/member-inquiries/{inquiry_id}")
        assert res_after_claim.status_code == 200
        inq_after_claim = res_after_claim.json()
        assert inq_after_claim["invitation_sent"] is True
        assert inq_after_claim["claim_id"] == str(claim_read.id)
        assert inq_after_claim["claim_status"] == "pending_review"
        assert inq_after_claim["member_joined"] is False
        assert inq_after_claim["onboarding_stage"] == "claim_pending"

        # 4. Owner approves claim -> inquiry immediately reports member_joined=True & onboarding_stage="joined"
        onboarding_service.review_claim(
            db_session,
            owner,
            claim_read.id,
            ExistingMemberClaimReviewRequest(
                decision="approve",
                verified_plan_id=plan.id,
                verified_join_date=date.today() - timedelta(days=5),
                verified_expiry_date=date.today() + timedelta(days=85),
                verified_amount_cents=299900,
            ),
        )

        res_list_after_join = client.get("/api/v1/member-inquiries")
        assert res_list_after_join.status_code == 200
        matched = next(item for item in res_list_after_join.json() if item["id"] == inquiry_id)
        assert matched["invitation_sent"] is True
        assert matched["claim_id"] == str(claim_read.id)
        assert matched["claim_status"] == "approved"
        assert matched["member_joined"] is True
        assert matched["member_id"] is not None
        assert matched["onboarding_stage"] == "joined"
    finally:
        app.dependency_overrides.clear()


def test_inquiry_onboarding_status_is_strictly_tenant_isolated(db_session: Session) -> None:
    gym_a = _make_gym(db_session, "Gym Alpha")
    gym_b = _make_gym(db_session, "Gym Beta")
    owner_a = _make_owner(db_session, gym_a)
    owner_b = _make_owner(db_session, gym_b)

    active = {"user": owner_a, "gym_id": gym_a.id}

    def override_db():
        yield db_session

    app.dependency_overrides[get_db] = override_db
    app.dependency_overrides[get_current_user] = lambda: active["user"]
    app.dependency_overrides[get_current_gym_id] = lambda: active["gym_id"]

    try:
        client = TestClient(app)

        # Gym A logs an inquiry for +919876543210
        res_a = client.post(
            "/api/v1/member-inquiries",
            json={"full_name": "Shared Phone Lead", "phone": "+919876543210"},
        )
        assert res_a.status_code == 201
        inq_a_id = res_a.json()["id"]

        # Gym B invites the SAME phone number
        active["user"] = owner_b
        active["gym_id"] = gym_b.id
        res_inv_b = client.post(
            "/api/v1/invitations/existing-member",
            json={"phone": "+919876543210", "invited_name": "Shared Phone Lead"},
        )
        assert res_inv_b.status_code == 201

        # Gym A's inquiry must STILL show not_invited (zero cross-tenant leakage)
        active["user"] = owner_a
        active["gym_id"] = gym_a.id
        res_check = client.get(f"/api/v1/member-inquiries/{inq_a_id}")
        assert res_check.status_code == 200
        assert res_check.json()["invitation_sent"] is False
        assert res_check.json()["member_joined"] is False
        assert res_check.json()["onboarding_stage"] == "not_invited"
    finally:
        app.dependency_overrides.clear()
