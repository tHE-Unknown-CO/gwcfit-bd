import uuid
from datetime import UTC, datetime
from fastapi.testclient import TestClient
import pytest
from pydantic import ValidationError

from app.database.session import get_db
from app.dependencies.auth import get_current_user
from app.dependencies.tenant import get_current_gym_id
from app.main import app
from app.models.enums import GymStatus, RoleName
from app.models.gym import Gym
from app.models.login_event import LoginEvent
from app.models.user import User
from app.models.audit import AuditLog
from app.schemas.auth import (
    UpdateProfileRequest,
    StepUpVerifyRequest,
    ConfirmContactVerificationRequest,
)
from app.schemas.gym import GymDeletionRequest
from app.auth.passwords import hash_password


class FakeScalarResult:
    def __init__(self, values):
        self.values = values

    def all(self):
        return self.values


class FakeExecuteResult:
    def __init__(self, rows):
        self.rows = rows

    def all(self):
        return self.rows


class FakeSession:
    def __init__(self, *, scalar_results=None, scalars_results=None, execute_results=None):
        self.scalar_results = list(scalar_results or [])
        self.scalars_results = list(scalars_results or [])
        self.execute_results = list(execute_results or [])
        self.added = []
        self.committed = False
        self.rolled_back = False

    def scalar(self, _statement):
        if self.scalar_results:
            return self.scalar_results.pop(0)
        return None

    def scalars(self, _statement):
        if self.scalars_results:
            return FakeScalarResult(self.scalars_results.pop(0))
        return FakeScalarResult([])

    def execute(self, _statement):
        if self.execute_results:
            return FakeExecuteResult(self.execute_results.pop(0))
        return FakeExecuteResult([])

    def add(self, record):
        self._apply_defaults(record)
        self.added.append(record)

    def flush(self):
        for record in self.added:
            self._apply_defaults(record)

    def commit(self):
        self.flush()
        self.committed = True

    def rollback(self):
        self.rolled_back = True

    def refresh(self, record):
        self._apply_defaults(record)

    def _apply_defaults(self, record):
        now = datetime.now(UTC)
        if getattr(record, "id", None) is None:
            record.id = uuid.uuid4()
        if getattr(record, "created_at", None) is None:
            record.created_at = now
        if getattr(record, "updated_at", None) is None:
            record.updated_at = now
        if getattr(record, "is_active", None) is None:
            record.is_active = True
        if isinstance(record, Gym) and getattr(record, "settings", None) is None:
            record.settings = {}
        if isinstance(record, Gym) and getattr(record, "status", None) is None:
            record.status = GymStatus.ACTIVE.value
        if isinstance(record, User) and getattr(record, "profile", None) is None:
            record.profile = {}
        if isinstance(record, User) and getattr(record, "role", None) is None:
            record.role = RoleName.GYM_OWNER.value


def make_test_owner(gym_id=None, email="owner@test.com", full_name="Owner Person", password="ownerPassword123"):
    return User(
        id=uuid.uuid4(),
        gym_id=gym_id or uuid.uuid4(),
        email=email,
        phone="9021329710",
        full_name=full_name,
        role=RoleName.GYM_OWNER.value,
        hashed_password=hash_password(password),
        is_active=True,
        is_email_verified=True,
        profile={"phone_verified": True},
    )


def test_schema_validations():
    # UpdateProfileRequest valid
    req = UpdateProfileRequest(full_name="Raj Raskar", phone="9021329710", email="raj@pulsefit.in")
    assert req.full_name == "Raj Raskar"
    assert req.phone == "9021329710"

    # StepUpVerifyRequest
    step = StepUpVerifyRequest(password="secret123")
    assert step.password == "secret123"

    # ConfirmContactVerificationRequest
    confirm = ConfirmContactVerificationRequest(contact_type="email", otp_code="123456")
    assert confirm.contact_type == "email"
    assert confirm.otp_code == "123456"

    # Invalid OTP code length
    with pytest.raises(ValidationError):
        ConfirmContactVerificationRequest(contact_type="email", otp_code="12")

    # GymDeletionRequest requires exact confirmation text
    del_req = GymDeletionRequest(reason="Moving abroad", confirmation_text="REQUEST DELETION", password="pass")
    assert del_req.confirmation_text == "REQUEST DELETION"


def test_patch_profile_preserves_verified_email_until_otp():
    gym_id = uuid.uuid4()
    owner = make_test_owner(
        gym_id=gym_id,
        email="current_owner@example.com",
        full_name="Owner Person",
        password="ownerPassword123",
    )

    fake_db = FakeSession()

    def override_get_db():
        yield fake_db

    def override_get_current_user():
        return owner

    def override_get_current_gym_id():
        return gym_id

    app.dependency_overrides[get_db] = override_get_db
    app.dependency_overrides[get_current_user] = override_get_current_user
    app.dependency_overrides[get_current_gym_id] = override_get_current_gym_id

    try:
        client = TestClient(app)
        response = client.patch(
            "/api/v1/auth/me",
            json={"email": "new_email@example.com", "full_name": "Updated Owner Name"},
        )
        assert response.status_code == 200
        data = response.json()

        # Name is updated immediately
        assert data["full_name"] == "Updated Owner Name"
        # Current verified email remains unchanged
        assert data["email"] == "current_owner@example.com"
        assert owner.email == "current_owner@example.com"
        # Pending email is registered in profile
        assert owner.profile.get("pending_email") == "new_email@example.com"
        assert data["profile"].get("pending_email") == "new_email@example.com"
    finally:
        app.dependency_overrides.clear()


def test_confirm_pending_contact_otp():
    gym_id = uuid.uuid4()
    owner = make_test_owner(
        gym_id=gym_id,
        email="active_owner@example.com",
        password="ownerPassword123",
    )
    owner.profile["pending_email"] = "replacement@example.com"
    owner.profile["email_otp"] = "654321"

    fake_db = FakeSession()

    def override_get_db():
        yield fake_db

    def override_get_current_user():
        return owner

    def override_get_current_gym_id():
        return gym_id

    app.dependency_overrides[get_db] = override_get_db
    app.dependency_overrides[get_current_user] = override_get_current_user
    app.dependency_overrides[get_current_gym_id] = override_get_current_gym_id

    try:
        client = TestClient(app)
        # 1. Invalid OTP
        res_fail = client.post(
            "/api/v1/auth/confirm-pending-contact",
            json={"contact_type": "email", "otp_code": "000000"},
        )
        assert res_fail.status_code == 400

        # 2. Valid OTP
        res_ok = client.post(
            "/api/v1/auth/confirm-pending-contact",
            json={"contact_type": "email", "otp_code": "654321"},
        )
        assert res_ok.status_code == 200
        data = res_ok.json()
        assert data["email"] == "replacement@example.com"
        assert owner.email == "replacement@example.com"
        assert owner.profile.get("pending_email") is None
    finally:
        app.dependency_overrides.clear()


def test_step_up_authentication():
    gym_id = uuid.uuid4()
    owner = make_test_owner(
        gym_id=gym_id,
        email="owner@test.com",
        password="correctPassword!",
    )

    fake_db = FakeSession()

    def override_get_db():
        yield fake_db

    def override_get_current_user():
        return owner

    def override_get_current_gym_id():
        return gym_id

    app.dependency_overrides[get_db] = override_get_db
    app.dependency_overrides[get_current_user] = override_get_current_user
    app.dependency_overrides[get_current_gym_id] = override_get_current_gym_id

    try:
        client = TestClient(app)
        # Invalid password
        res_fail = client.post(
            "/api/v1/auth/step-up",
            json={"password": "wrongPassword"},
        )
        assert res_fail.status_code == 401

        # Valid password
        res_ok = client.post(
            "/api/v1/auth/step-up",
            json={"password": "correctPassword!"},
        )
        assert res_ok.status_code == 200
        assert res_ok.json()["verified"] is True
    finally:
        app.dependency_overrides.clear()


def test_security_events_and_revoke_other_sessions():
    gym_id = uuid.uuid4()
    owner = make_test_owner(gym_id=gym_id)

    now = datetime.now(UTC)
    event1 = LoginEvent(
        id=uuid.uuid4(),
        email=owner.email.lower(),
        user_id=owner.id,
        ip_address="192.168.1.5",
        user_agent="Mozilla/5.0 (iPhone; CPU iPhone OS 18_1)",
        success=True,
        created_at=now,
    )
    fake_db = FakeSession(scalars_results=[[event1]])

    def override_get_db():
        yield fake_db

    def override_get_current_user():
        return owner

    def override_get_current_gym_id():
        return gym_id

    app.dependency_overrides[get_db] = override_get_db
    app.dependency_overrides[get_current_user] = override_get_current_user
    app.dependency_overrides[get_current_gym_id] = override_get_current_gym_id

    try:
        client = TestClient(app)
        # GET security events
        res = client.get("/api/v1/auth/security-events")
        assert res.status_code == 200
        events = res.json()
        assert len(events) >= 1
        assert "iPhone" in events[0]["device_name"]

        # POST revoke other sessions
        res_revoke = client.post("/api/v1/auth/revoke-other-sessions")
        assert res_revoke.status_code == 200
        assert "sessions have been signed out" in res_revoke.json()["message"]
    finally:
        app.dependency_overrides.clear()


def test_security_events_deduplicates_same_device_and_handles_revocation():
    gym_id = uuid.uuid4()
    owner = make_test_owner(gym_id=gym_id)

    now = datetime.now(UTC)
    win_chrome_latest = LoginEvent(
        id=uuid.uuid4(),
        email=owner.email.lower(),
        user_id=owner.id,
        ip_address="192.168.1.10",
        user_agent="Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 Chrome/131.0.0.0 Safari/537.36",
        success=True,
        created_at=now,
    )
    win_chrome_older = LoginEvent(
        id=uuid.uuid4(),
        email=owner.email.lower(),
        user_id=owner.id,
        ip_address="192.168.1.10",
        user_agent="Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 Chrome/131.0.0.0 Safari/537.36",
        success=True,
        created_at=now,
    )
    iphone_other = LoginEvent(
        id=uuid.uuid4(),
        email=owner.email.lower(),
        user_id=owner.id,
        ip_address="192.168.1.25",
        user_agent="Mozilla/5.0 (iPhone; CPU iPhone OS 18_1 like Mac OS X)",
        success=True,
        created_at=now,
    )
    # Call 1: no revocation yet, 3 login events across 2 unique devices
    # Call 2: revocation timestamp present, no logins after revocation
    fake_db = FakeSession(
        scalar_results=[None, now],
        scalars_results=[[win_chrome_latest, win_chrome_older, iphone_other], []],
    )

    def override_get_db():
        yield fake_db

    def override_get_current_user():
        return owner

    def override_get_current_gym_id():
        return gym_id

    app.dependency_overrides[get_db] = override_get_db
    app.dependency_overrides[get_current_user] = override_get_current_user
    app.dependency_overrides[get_current_gym_id] = override_get_current_gym_id

    try:
        client = TestClient(app)
        res = client.get(
            "/api/v1/auth/security-events",
            headers={"user-agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) Chrome/131.0.0.0"},
        )
        assert res.status_code == 200
        events = res.json()
        assert len(events) == 2
        assert events[0]["device_name"] == "Windows PC • Chrome"
        assert events[0]["is_current"] is True
        assert events[1]["device_name"] == "iPhone • iOS"
        assert events[1]["is_current"] is False

        res_after_revoke = client.get(
            "/api/v1/auth/security-events",
            headers={"user-agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) Chrome/131.0.0.0"},
        )
        assert res_after_revoke.status_code == 200
        revoked_events = res_after_revoke.json()
        assert len(revoked_events) == 1
        assert revoked_events[0]["device_name"] == "Windows PC • Chrome"
        assert revoked_events[0]["is_current"] is True
    finally:
        app.dependency_overrides.clear()


def test_gym_subscription_and_support_tickets():
    gym_id = uuid.uuid4()
    owner = make_test_owner(gym_id=gym_id)
    gym = Gym(
        id=gym_id,
        name="ZD Fitness",
        settings={"support_tickets": []},
        status=GymStatus.ACTIVE.value,
    )

    fake_db = FakeSession(scalar_results=[None, gym, gym, gym])

    def override_get_db():
        yield fake_db

    def override_get_current_user():
        return owner

    def override_get_current_gym_id():
        return gym_id

    app.dependency_overrides[get_db] = override_get_db
    app.dependency_overrides[get_current_user] = override_get_current_user
    app.dependency_overrides[get_current_gym_id] = override_get_current_gym_id

    try:
        client = TestClient(app)
        # 1. GET subscription
        res_sub = client.get("/api/v1/gyms/me/subscription")
        assert res_sub.status_code == 200
        sub_data = res_sub.json()
        assert "tier_slug" in sub_data
        assert "invoices" in sub_data

        # 2. POST support ticket
        res_ticket = client.post(
            "/api/v1/gyms/me/support-tickets",
            json={
                "category": "billing",
                "summary": "Need GST tax breakdown",
                "description": "Please provide invoice with breakdown",
            },
        )
        assert res_ticket.status_code == 201
        t_data = res_ticket.json()
        assert t_data["summary"] == "Need GST tax breakdown"

        # 3. GET support tickets
        res_tickets = client.get("/api/v1/gyms/me/support-tickets")
        assert res_tickets.status_code == 200
        all_tickets = res_tickets.json()
        assert len(all_tickets) >= 1
    finally:
        app.dependency_overrides.clear()


def test_gym_deletion_request():
    gym_id = uuid.uuid4()
    owner = make_test_owner(
        gym_id=gym_id,
        password="ownerSecretPass!",
    )
    gym = Gym(
        id=gym_id,
        name="ZD Fitness",
        settings={},
        status=GymStatus.ACTIVE.value,
        is_active=True,
    )

    fake_db = FakeSession(scalar_results=[gym])

    def override_get_db():
        yield fake_db

    def override_get_current_user():
        return owner

    def override_get_current_gym_id():
        return gym_id

    app.dependency_overrides[get_db] = override_get_db
    app.dependency_overrides[get_current_user] = override_get_current_user
    app.dependency_overrides[get_current_gym_id] = override_get_current_gym_id

    try:
        client = TestClient(app)
        # 1. Incorrect confirmation phrase
        res_bad_phrase = client.post(
            "/api/v1/gyms/me/deletion-request",
            json={
                "reason": "Business closure",
                "confirmation_text": "WRONG TEXT",
                "password": "ownerSecretPass!",
            },
        )
        assert res_bad_phrase.status_code == 400

        # 2. Incorrect password
        res_bad_pw = client.post(
            "/api/v1/gyms/me/deletion-request",
            json={
                "reason": "Business closure",
                "confirmation_text": "REQUEST DELETION",
                "password": "wrongPassword",
            },
        )
        assert res_bad_pw.status_code == 401

        # 3. Valid deletion request
        res_ok = client.post(
            "/api/v1/gyms/me/deletion-request",
            json={
                "reason": "Business closure",
                "confirmation_text": "REQUEST DELETION",
                "password": "ownerSecretPass!",
            },
        )
        assert res_ok.status_code == 200
        body = res_ok.json()
        assert "Account deletion request submitted" in body["message"]
        assert gym.settings.get("deletion_request") is not None
        # Invariant: data is not immediately deleted
        assert gym.is_active is True
    finally:
        app.dependency_overrides.clear()
