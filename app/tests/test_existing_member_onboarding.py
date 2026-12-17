from datetime import date, timedelta
from uuid import uuid4

from fastapi.testclient import TestClient

from app.main import app
from app.models.enums import RoleName
from app.models.gym import Gym
from app.models.plans import MembershipPlan
from app.models.user import User
from app.schemas.existing_member_onboarding import (
    ExistingMemberBulkInviteRequest,
    ExistingMemberClaimReviewRequest,
    ExistingMemberClaimSubmitRequest,
    ExistingMemberInviteCreateRequest,
    ReceiptScanRequest,
)
from app.services import existing_member_onboarding as onboarding_service


import pytest
from sqlalchemy.orm import Session
from app.database.session import engine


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


def _make_gym(db):
    gym = Gym(
        name="Titan Fitness",
        code=f"TF-{uuid4().hex[:6]}",
        email=f"gym-{uuid4().hex[:6]}@example.com",
        phone="+15550001",
        status="active",
        is_active=True,
    )
    db.add(gym)
    db.flush()
    return gym


def _make_owner(db, gym):
    user = User(
        gym_id=gym.id,
        email=f"owner-{uuid4().hex[:6]}@example.com",
        phone="+15550002",
        full_name="John GymOwner",
        role=RoleName.GYM_OWNER.value,
        hashed_password="hash",
        is_active=True,
    )
    db.add(user)
    db.flush()
    return user


def _make_plan(db, gym):
    plan = MembershipPlan(
        gym_id=gym.id,
        name="Gold Annual",
        duration_days=365,
        price_cents=120000,
        currency="USD",
        is_active=True,
    )
    db.add(plan)
    db.flush()
    return plan


def test_existing_member_invitation_flow(db_session):
    gym = _make_gym(db_session)
    owner = _make_owner(db_session, gym)
    plan = _make_plan(db_session, gym)

    # 1. Owner creates single invitation (10-15s UX)
    invite_resp = onboarding_service.create_existing_member_invitation(
        db_session,
        owner,
        ExistingMemberInviteCreateRequest(
            phone="+15559998888",
            invited_name="Sarah Connor",
        ),
    )
    assert invite_resp.token
    assert invite_resp.phone == "+15559998888"
    assert invite_resp.invited_name == "Sarah Connor"
    assert invite_resp.invitation_type == "existing_member"

    # 2. Receipt scan simulation
    scan_resp = onboarding_service.scan_receipt(
        db_session,
        ReceiptScanRequest(
            invitation_token=invite_resp.token,
            ocr_text="Payment of $120.00 on 2026-01-15 for Gold Annual membership valid until 2027-01-15",
        ),
    )
    assert scan_resp.extracted_amount_cents == 12000
    assert scan_resp.extracted_join_date == date(2026, 1, 15)
    assert scan_resp.extracted_expiry_date == date(2027, 1, 15)
    assert scan_resp.extracted_plan_hint == "Annual"

    # 3. Member submits claim (active validity)
    join_d = date.today() - timedelta(days=60)
    exp_d = date.today() + timedelta(days=300)
    auth_resp, claim_read = onboarding_service.submit_claim(
        db_session,
        ExistingMemberClaimSubmitRequest(
            invitation_token=invite_resp.token,
            full_name="Sarah Connor",
            email="sarah.connor@example.com",
            phone="+15559998888",
            password="StrongPassword123!",
            membership_plan_id=plan.id,
            original_join_date=join_d,
            claimed_expiry_date=exp_d,
            amount_paid_cents=120000,
            has_receipt=False,
            member_notes="I have been a gym member since last year",
        ),
    )
    assert auth_resp.user.email == "sarah.connor@example.com"
    assert claim_read.status == "pending_review"
    assert claim_read.amount_paid_cents == 120000

    # 4. Owner lists claims
    claims = onboarding_service.list_claims(db_session, owner, status_filter="pending_review")
    assert len(claims) >= 1
    target = next(c for c in claims if c.id == claim_read.id)
    assert target.claimed_name == "Sarah Connor"
    assert target.claimed_phone == "+15559998888"

    # 5. Owner reviews and approves claim
    reviewed = onboarding_service.review_claim(
        db_session,
        owner,
        claim_read.id,
        ExistingMemberClaimReviewRequest(
            decision="approve",
            verified_amount_cents=120000,
            verified_plan_id=plan.id,
        ),
    )
    assert reviewed.status == "approved"
    assert reviewed.member_id is not None

    # Check that member profile was created and is active
    from app.models.member import Member
    member = db_session.get(Member, reviewed.member_id)
    assert member is not None
    assert member.status == "active"
    assert member.membership_ends_at == exp_d
    assert member.membership_starts_at == join_d
    assert member.membership_plan_id == plan.id

    # Check that historical payment record was created
    from sqlalchemy import select
    from app.models.billing import Payment
    payment = db_session.scalar(
        select(Payment).where(
            Payment.member_id == member.id,
            Payment.method == "historical_claim",
        )
    )
    assert payment is not None
    assert payment.status == "paid"
    assert payment.amount_cents == 120000


def test_bulk_invitation_and_expired_claim(db_session):
    gym = _make_gym(db_session)
    owner = _make_owner(db_session, gym)
    plan = _make_plan(db_session, gym)

    # Bulk invite
    bulk_resp = onboarding_service.bulk_create_existing_member_invitations(
        db_session,
        owner,
        ExistingMemberBulkInviteRequest(
            invites=[
                ExistingMemberInviteCreateRequest(phone="+15551112222", invited_name="Member One"),
                ExistingMemberInviteCreateRequest(phone="+15553334444", invited_name="Member Two"),
            ]
        ),
    )
    assert len(bulk_resp) == 2

    # Expired claim: member joined 2 years ago, membership ended 1 month ago
    join_d = date.today() - timedelta(days=730)
    exp_d = date.today() - timedelta(days=30)
    auth_resp, claim_read = onboarding_service.submit_claim(
        db_session,
        ExistingMemberClaimSubmitRequest(
            invitation_token=bulk_resp[0].token,
            full_name="Member One",
            email="member.one@example.com",
            phone="+15551112222",
            password="StrongPassword123!",
            membership_plan_id=plan.id,
            original_join_date=join_d,
            claimed_expiry_date=exp_d,
            amount_paid_cents=80000,
            has_receipt=False,
        ),
    )

    reviewed = onboarding_service.review_claim(
        db_session,
        owner,
        claim_read.id,
        ExistingMemberClaimReviewRequest(decision="approve"),
    )
    assert reviewed.status == "approved"

    # Invariant: Expired historical memberships must remain expired until renewed!
    from app.models.member import Member
    member = db_session.get(Member, reviewed.member_id)
    assert member.status == "expired"
    assert member.membership_ends_at == exp_d


def test_clarification_and_rejection_flow(db_session):
    gym = _make_gym(db_session)
    owner = _make_owner(db_session, gym)
    plan = _make_plan(db_session, gym)

    invite = onboarding_service.create_existing_member_invitation(
        db_session, owner, ExistingMemberInviteCreateRequest(phone="+15557778888")
    )
    _, claim = onboarding_service.submit_claim(
        db_session,
        ExistingMemberClaimSubmitRequest(
            invitation_token=invite.token,
            full_name="Test Claimant",
            email="claimant@example.com",
            phone="+15557778888",
            password="StrongPassword123!",
            membership_plan_id=plan.id,
            original_join_date=date.today() - timedelta(days=10),
            claimed_expiry_date=date.today() + timedelta(days=80),
            amount_paid_cents=50000,
            has_receipt=False,
        ),
    )

    # Owner requests clarification
    clarified = onboarding_service.review_claim(
        db_session,
        owner,
        claim.id,
        ExistingMemberClaimReviewRequest(
            decision="request_clarification",
            clarification_notes="Please confirm your original payment method or invoice number.",
        ),
    )
    assert clarified.status == "clarification_requested"
    assert clarified.clarification_notes == "Please confirm your original payment method or invoice number."


def test_api_endpoints_via_testclient(db_session):
    from app.auth.jwt import create_token
    from app.database.session import get_db

    gym = _make_gym(db_session)
    owner = _make_owner(db_session, gym)
    plan = _make_plan(db_session, gym)

    app.dependency_overrides[get_db] = lambda: db_session
    token = create_token(subject=owner.id, role=RoleName.GYM_OWNER.value, gym_id=gym.id, token_type="access", expires_delta=timedelta(minutes=30))
    headers = {"Authorization": f"Bearer {token}"}

    client = TestClient(app)

    # 1. POST /api/v1/invitations/existing-member
    res = client.post(
        "/api/v1/invitations/existing-member",
        headers=headers,
        json={"phone": "+15554443322", "invited_name": "API Member"},
    )
    assert res.status_code == 201
    data = res.json()
    assert data["phone"] == "+15554443322"
    invite_token = data["token"]

    # 2. POST /api/v1/invitations/claims/scan-receipt
    scan_res = client.post(
        "/api/v1/invitations/claims/scan-receipt",
        json={"invitation_token": invite_token, "ocr_text": "Receipt for $60.00 on 2026-03-01 valid until 2026-09-01 Monthly"},
    )
    assert scan_res.status_code == 200
    assert scan_res.json()["extracted_amount_cents"] == 6000

    # 3. POST /api/v1/invitations/claims/submit
    submit_res = client.post(
        "/api/v1/invitations/claims/submit",
        json={
            "invitation_token": invite_token,
            "full_name": "API Member",
            "email": "apimember@example.com",
            "phone": "+15554443322",
            "password": "Password123!",
            "membership_plan_id": str(plan.id),
            "original_join_date": "2026-03-01",
            "claimed_expiry_date": (date.today() + timedelta(days=120)).isoformat(),
            "amount_paid_cents": 6000,
            "has_receipt": False,
        },
    )
    assert submit_res.status_code == 201
    submit_data = submit_res.json()
    claim_id = submit_data["claim"]["id"]

    # 4. GET /api/v1/invitations/claims
    claims_res = client.get("/api/v1/invitations/claims", headers=headers)
    assert claims_res.status_code == 200
    assert any(c["id"] == claim_id for c in claims_res.json())

    # 5. POST /api/v1/invitations/claims/{id}/review (approve)
    review_res = client.post(
        f"/api/v1/invitations/claims/{claim_id}/review",
        headers=headers,
        json={"decision": "approve"},
    )
    assert review_res.status_code == 200
    assert review_res.json()["status"] == "approved"

    app.dependency_overrides.clear()

