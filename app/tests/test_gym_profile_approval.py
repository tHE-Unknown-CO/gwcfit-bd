from datetime import UTC, datetime
from types import SimpleNamespace
from uuid import uuid4

from fastapi.testclient import TestClient

from app.database.session import get_db
from app.dependencies.auth import get_current_user
from app.main import app


def _make_fake_gym(gym_id):
    now = datetime.now(UTC)
    return SimpleNamespace(
        id=gym_id,
        created_at=now,
        updated_at=now,
        is_active=True,
        name="ZD Fitness",
        code="PF-ZDF",
        status="active",
        email="owner@zdfitness.test",
        phone="9876543210",
        address="123 Main St",
        timezone="Asia/Kolkata",
        updated_by=None,
        settings={
            "city": "Pune",
            "opening_time": "06:00 AM",
            "closing_time": "10:00 PM",
            "weekly_off": ["Sunday"],
            "platform_access_override": "paid",
            "gstin": "27AABCU9603R1ZM",
        },
    )


class _FakeSession:
    def __init__(self, gym, owners):
        self.gym = gym
        self.owners = owners
        self.added = []
        self.committed = 0

    def scalar(self, statement):
        sql = str(statement)
        if "FROM gyms" in sql:
            return self.gym
        return None

    def scalars(self, statement):
        sql = str(statement)
        if "FROM users" in sql:
            return SimpleNamespace(all=lambda: self.owners)
        return SimpleNamespace(all=lambda: [])

    def add(self, obj):
        self.added.append(obj)

    def commit(self):
        self.committed += 1

    def refresh(self, _obj):
        return None


def _run_with_actor(actor, db):
    previous = app.dependency_overrides.copy()
    app.dependency_overrides[get_db] = lambda: db
    app.dependency_overrides[get_current_user] = lambda: actor
    return previous


def _restore_overrides(previous):
    app.dependency_overrides.clear()
    app.dependency_overrides.update(previous)


def test_receptionist_cannot_directly_patch_gym_me() -> None:
    gym_id = uuid4()
    gym = _make_fake_gym(gym_id)
    receptionist = SimpleNamespace(
        id=uuid4(),
        gym_id=gym_id,
        role="receptionist",
        full_name="Riya Reception",
        email="riya@zdfitness.test",
        permission_overrides=[],
    )
    db = _FakeSession(gym, [])
    prev = _run_with_actor(receptionist, db)
    try:
        resp = TestClient(app).patch("/api/v1/gyms/me", json={"name": "Hijacked Name"})
        assert resp.status_code == 403
        assert gym.name == "ZD Fitness"
    finally:
        _restore_overrides(prev)


def test_receptionist_submit_creates_pending_request_without_mutating_live_gym() -> None:
    gym_id = uuid4()
    gym = _make_fake_gym(gym_id)
    owner = SimpleNamespace(id=uuid4(), gym_id=gym_id, role="gym_owner", full_name="Owner", is_active=True)
    receptionist = SimpleNamespace(
        id=uuid4(),
        gym_id=gym_id,
        role="receptionist",
        full_name="Riya Reception",
        email="riya@zdfitness.test",
        permission_overrides=[],
    )
    db = _FakeSession(gym, [owner])
    prev = _run_with_actor(receptionist, db)
    try:
        resp = TestClient(app).post(
            "/api/v1/gyms/me/profile-change-requests",
            json={
                "name": "ZD Fitness Pro",
                "phone": "9999999999",
                "settings": {
                    "city": "Mumbai",
                    "opening_time": "05:30 AM",
                    "platform_access_override": "free_forever",
                    "payment_grace_ends_at": "2099-01-01",
                    "gstin": "FAKEGSTIN",
                },
            },
        )
        assert resp.status_code == 201
        data = resp.json()
        assert data["status"] == "pending"
        assert data["requested_by_name"] == "Riya Reception"
        assert "platform_access_override" not in str(data["proposed_data"])
        assert "payment_grace_ends_at" not in str(data["proposed_data"])
        assert "gstin" not in str(data["proposed_data"])
        changed_fields = {d["field"] for d in data["changes"]}
        assert changed_fields == {"name", "phone", "settings.city", "settings.opening_time"}

        # Live gym data must remain untouched until owner approves
        assert gym.name == "ZD Fitness"
        assert gym.phone == "9876543210"
        assert gym.settings["city"] == "Pune"
        assert gym.settings["opening_time"] == "06:00 AM"
        assert gym.settings["platform_access_override"] == "paid"
        assert gym.settings["gstin"] == "27AABCU9603R1ZM"

        # Notification created for gym owner + AuditLog recorded
        notifications = [o for o in db.added if getattr(o, "__tablename__", "") == "notifications"]
        audits = [o for o in db.added if getattr(o, "__tablename__", "") == "audit_logs"]
        assert len(notifications) == 1
        assert notifications[0].user_id == owner.id
        assert len(audits) == 1
        assert audits[0].action == "gym.profile_change_requested"
    finally:
        _restore_overrides(prev)


def test_receptionist_cannot_approve_or_reject_own_request() -> None:
    gym_id = uuid4()
    gym = _make_fake_gym(gym_id)
    receptionist = SimpleNamespace(
        id=uuid4(),
        gym_id=gym_id,
        role="receptionist",
        full_name="Riya Reception",
        email="riya@zdfitness.test",
        permission_overrides=[],
    )
    db = _FakeSession(gym, [])
    prev = _run_with_actor(receptionist, db)
    try:
        client = TestClient(app)
        assert client.post("/api/v1/gyms/me/profile-change-requests/GPR-12345678/approve").status_code == 403
        assert client.post("/api/v1/gyms/me/profile-change-requests/GPR-12345678/reject").status_code == 403
    finally:
        _restore_overrides(prev)


def test_owner_approve_applies_whitelisted_changes_and_notifies_receptionist() -> None:
    gym_id = uuid4()
    gym = _make_fake_gym(gym_id)
    owner = SimpleNamespace(
        id=uuid4(),
        gym_id=gym_id,
        role="gym_owner",
        full_name="Ganesh Owner",
        email="owner@zdfitness.test",
        permission_overrides=[],
        is_active=True,
    )
    receptionist = SimpleNamespace(
        id=uuid4(),
        gym_id=gym_id,
        role="receptionist",
        full_name="Riya Reception",
        email="riya@zdfitness.test",
        permission_overrides=[],
    )
    db = _FakeSession(gym, [owner])

    prev = _run_with_actor(receptionist, db)
    try:
        create_resp = TestClient(app).post(
            "/api/v1/gyms/me/profile-change-requests",
            json={
                "name": "ZD Fitness Elite",
                "address": "456 Park Ave",
                "settings": {"city": "Nashik", "weekly_off": ["Monday"]},
            },
        )
        assert create_resp.status_code == 201
        req_id = create_resp.json()["id"]
    finally:
        _restore_overrides(prev)

    db.added.clear()
    prev = _run_with_actor(owner, db)
    try:
        approve_resp = TestClient(app).post(
            f"/api/v1/gyms/me/profile-change-requests/{req_id}/approve",
            json={"review_note": "Looks good!"},
        )
        assert approve_resp.status_code == 200
        body = approve_resp.json()
        assert body["request"]["status"] == "approved"
        assert body["request"]["review_note"] == "Looks good!"
        assert body["gym"]["name"] == "ZD Fitness Elite"
        assert body["gym"]["address"] == "456 Park Ave"
        assert gym.settings["city"] == "Nashik"
        assert gym.settings["weekly_off"] == ["Monday"]
        # Reserved/other settings preserved
        assert gym.settings["platform_access_override"] == "paid"
        assert gym.settings["gstin"] == "27AABCU9603R1ZM"

        notifications = [o for o in db.added if getattr(o, "__tablename__", "") == "notifications"]
        audits = [o for o in db.added if getattr(o, "__tablename__", "") == "audit_logs"]
        assert len(notifications) == 1
        assert notifications[0].user_id == receptionist.id
        assert "Approved" in notifications[0].title
        assert len(audits) == 1
        assert audits[0].action == "gym.profile_change_approved"
    finally:
        _restore_overrides(prev)


def test_owner_reject_leaves_live_gym_untouched() -> None:
    gym_id = uuid4()
    gym = _make_fake_gym(gym_id)
    owner = SimpleNamespace(
        id=uuid4(),
        gym_id=gym_id,
        role="gym_owner",
        full_name="Ganesh Owner",
        email="owner@zdfitness.test",
        permission_overrides=[],
        is_active=True,
    )
    receptionist = SimpleNamespace(
        id=uuid4(),
        gym_id=gym_id,
        role="receptionist",
        full_name="Riya Reception",
        email="riya@zdfitness.test",
        permission_overrides=[],
    )
    db = _FakeSession(gym, [owner])

    prev = _run_with_actor(receptionist, db)
    try:
        req_id = TestClient(app).post(
            "/api/v1/gyms/me/profile-change-requests",
            json={"name": "Temporary Name"},
        ).json()["id"]
    finally:
        _restore_overrides(prev)

    db.added.clear()
    prev = _run_with_actor(owner, db)
    try:
        reject_resp = TestClient(app).post(
            f"/api/v1/gyms/me/profile-change-requests/{req_id}/reject",
            json={"review_note": "Keep existing name"},
        )
        assert reject_resp.status_code == 200
        body = reject_resp.json()
        assert body["request"]["status"] == "rejected"
        assert body["request"]["review_note"] == "Keep existing name"
        assert gym.name == "ZD Fitness"

        notifications = [o for o in db.added if getattr(o, "__tablename__", "") == "notifications"]
        assert len(notifications) == 1
        assert notifications[0].user_id == receptionist.id
        assert "Rejected" in notifications[0].title
    finally:
        _restore_overrides(prev)


def test_receptionist_can_cancel_own_pending_request() -> None:
    gym_id = uuid4()
    gym = _make_fake_gym(gym_id)
    receptionist = SimpleNamespace(
        id=uuid4(),
        gym_id=gym_id,
        role="receptionist",
        full_name="Riya Reception",
        email="riya@zdfitness.test",
        permission_overrides=[],
    )
    db = _FakeSession(gym, [])
    prev = _run_with_actor(receptionist, db)
    try:
        client = TestClient(app)
        req_id = client.post(
            "/api/v1/gyms/me/profile-change-requests",
            json={"phone": "1112223334"},
        ).json()["id"]
        cancel_resp = client.post(f"/api/v1/gyms/me/profile-change-requests/{req_id}/cancel")
        assert cancel_resp.status_code == 200
        assert cancel_resp.json()["status"] == "cancelled"
        assert gym.phone == "9876543210"
    finally:
        _restore_overrides(prev)


def test_submitting_identical_values_returns_400() -> None:
    gym_id = uuid4()
    gym = _make_fake_gym(gym_id)
    receptionist = SimpleNamespace(
        id=uuid4(),
        gym_id=gym_id,
        role="receptionist",
        full_name="Riya Reception",
        email="riya@zdfitness.test",
        permission_overrides=[],
    )
    db = _FakeSession(gym, [])
    prev = _run_with_actor(receptionist, db)
    try:
        resp = TestClient(app).post(
            "/api/v1/gyms/me/profile-change-requests",
            json={
                "name": "ZD Fitness",
                "phone": "9876543210",
                "settings": {"city": "Pune"},
            },
        )
        assert resp.status_code == 400
    finally:
        _restore_overrides(prev)
