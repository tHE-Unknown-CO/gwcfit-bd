"""Integration tests for instant single-use Attendance QR rotation, live status row, and duplicate check-in guard."""
from __future__ import annotations

from datetime import UTC, date, datetime, timedelta
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient
from sqlalchemy.orm import Session

from app.auth.passwords import hash_password
from app.database.session import engine, get_db
from app.main import app
from app.models.enums import GymStatus, RoleName
from app.models.gym import Gym
from app.models.member import Member
from app.models.plans import MembershipPlan
from app.models.user import User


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


def _create_gym_setup(db: Session, suffix: str):
    gym = Gym(
        name=f"ZD Rotation Gym {suffix}",
        code=f"ZDR-{uuid4().hex[:6]}",
        email=f"gym-{suffix}-{uuid4().hex[:5]}@example.com",
        phone="+919800010001",
        status=GymStatus.ACTIVE.value,
        is_active=True,
    )
    db.add(gym)
    db.flush()

    owner = User(
        gym_id=gym.id,
        email=f"owner-{suffix}-{uuid4().hex[:5]}@example.com",
        phone=f"+9198{uuid4().int % 100_000_000:08d}",
        full_name="Gym Owner",
        role=RoleName.GYM_OWNER.value,
        hashed_password=hash_password("Pass1234!"),
        is_active=True,
    )
    db.add(owner)

    plan = MembershipPlan(
        gym_id=gym.id,
        name="Monthly",
        duration_days=30,
        price_cents=99900,
        currency="INR",
        is_active=True,
    )
    db.add(plan)
    db.flush()

    def make_member(first: str, last: str):
        u = User(
            gym_id=gym.id,
            email=f"{first.lower()}-{uuid4().hex[:6]}@example.com",
            phone=f"+9197{uuid4().int % 100_000_000:08d}",
            full_name=f"{first} {last}",
            role=RoleName.MEMBER.value,
            hashed_password=hash_password("Pass1234!"),
            is_active=True,
        )
        db.add(u)
        db.flush()
        today = date.today()
        m = Member(
            gym_id=gym.id,
            user_id=u.id,
            member_code=f"MBR-{u.id.hex[:8].upper()}",
            first_name=first,
            last_name=last,
            email=u.email,
            phone=u.phone,
            membership_plan_id=plan.id,
            status="active",
            joined_at=datetime.now(UTC),
            membership_starts_at=today - timedelta(days=1),
            membership_ends_at=today + timedelta(days=29),
            emergency_contact={},
            extra_data={},
            is_active=True,
        )
        db.add(m)
        db.flush()
        return u, m

    member_a_user, member_a = make_member("Aarav", "Sharma")
    member_b_user, member_b = make_member("Vikram", "Patel")
    db.commit()
    return gym, owner, member_a_user, member_b_user


def _login_headers(client: TestClient, email: str) -> dict[str, str]:
    res = client.post("/api/v1/auth/login", json={"email": email, "password": "Pass1234!"})
    assert res.status_code == 200, res.text
    return {"Authorization": f"Bearer {res.json()['tokens']['access_token']}"}


def test_qr_instant_rotation_duplicate_checkin_preserves_qr_for_next_member(db_session: Session) -> None:
    gym, owner, member_a, member_b = _create_gym_setup(db_session, "main")
    other_gym, other_owner, _, _ = _create_gym_setup(db_session, "other")

    def override_db():
        yield db_session

    app.dependency_overrides[get_db] = override_db
    try:
        client = TestClient(app)
        owner_headers = _login_headers(client, owner.email)
        other_owner_headers = _login_headers(client, other_owner.email)
        member_a_headers = _login_headers(client, member_a.email)
        member_b_headers = _login_headers(client, member_b.email)

        # 1. Owner issues rotating 45s single-use desk QR #1
        res_qr1 = client.post(
            "/api/v1/attendance/qr/issue",
            headers=owner_headers,
            json={"mode": "gym_session", "action_hint": "auto", "device_identifier": "owner-desk-web-01"},
        )
        assert res_qr1.status_code == 201, res_qr1.text
        qr1 = res_qr1.json()
        assert qr1["expires_in_seconds"] == 45

        # Live status is "active" before anyone scans
        st1_before = client.get(f"/api/v1/attendance/qr/{qr1['qr_token_id']}/status", headers=owner_headers)
        assert st1_before.status_code == 200
        assert st1_before.json()["status"] == "active"
        assert st1_before.json()["member_name"] is None

        # Cross-tenant owner cannot inspect QR #1 status
        st_other = client.get(f"/api/v1/attendance/qr/{qr1['qr_token_id']}/status", headers=other_owner_headers)
        assert st_other.status_code == 404

        # 2. Member A scans QR #1 -> check-in succeeds
        redeem_a1 = client.post(
            "/api/v1/attendance/qr/redeem",
            headers=member_a_headers,
            json={"token": qr1["token"]},
        )
        assert redeem_a1.status_code == 200, redeem_a1.text
        assert redeem_a1.json()["action"] == "check_in"

        # Status immediately reports redeemed + member name so Owner UI shows inline toast & rotates QR!
        st1_after = client.get(f"/api/v1/attendance/qr/{qr1['qr_token_id']}/status", headers=owner_headers)
        assert st1_after.status_code == 200
        body1 = st1_after.json()
        assert body1["status"] == "redeemed"
        assert body1["member_name"] == "Aarav Sharma"
        assert body1["action"] == "check_in"

        # 3. Owner UI immediately issues fresh QR #2
        res_qr2 = client.post(
            "/api/v1/attendance/qr/issue",
            headers=owner_headers,
            json={"mode": "gym_session", "action_hint": "auto", "device_identifier": "owner-desk-web-01"},
        )
        assert res_qr2.status_code == 201
        qr2 = res_qr2.json()
        assert qr2["token"] != qr1["token"]

        # 4. Same Member A tries scanning QR #2 right away -> 409 "already checked in"
        redeem_a2 = client.post(
            "/api/v1/attendance/qr/redeem",
            headers=member_a_headers,
            json={"token": qr2["token"]},
        )
        assert redeem_a2.status_code == 409, redeem_a2.text
        assert redeem_a2.headers.get("X-Attendance-Error-Code") == "CHECKOUT_TOO_EARLY"
        assert "already checked in" in redeem_a2.text.lower()

        # CRITICAL: QR #2 MUST STILL BE ACTIVE (NOT consumed by Member A's duplicate scan!)
        st2_still_active = client.get(f"/api/v1/attendance/qr/{qr2['qr_token_id']}/status", headers=owner_headers)
        assert st2_still_active.status_code == 200
        assert st2_still_active.json()["status"] == "active"

        # 5. Another user (Member B) scans that EXACT SAME QR #2 -> succeeds!
        redeem_b = client.post(
            "/api/v1/attendance/qr/redeem",
            headers=member_b_headers,
            json={"token": qr2["token"]},
        )
        assert redeem_b.status_code == 200, redeem_b.text
        assert redeem_b.json()["action"] == "check_in"

        st2_after_b = client.get(f"/api/v1/attendance/qr/{qr2['qr_token_id']}/status", headers=owner_headers)
        assert st2_after_b.status_code == 200
        assert st2_after_b.json()["status"] == "redeemed"
        assert st2_after_b.json()["member_name"] == "Vikram Patel"
        assert st2_after_b.json()["action"] == "check_in"
    finally:
        app.dependency_overrides.clear()
