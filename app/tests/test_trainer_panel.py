from contextlib import contextmanager
from datetime import UTC, date, datetime, timedelta
from types import SimpleNamespace
from uuid import uuid4

from fastapi.testclient import TestClient

from app.database.session import get_db
from app.dependencies.auth import get_current_user
from app.dependencies.tenant import get_current_gym_id
from app.main import app
from app.models.attendance import Attendance
from app.models.enums import AttendanceSource, GymStatus, RoleName
from app.models.gym import Gym
from app.models.member import Member
from app.models.trainer import Trainer
from app.models.trainer_feedback import TrainerFeedback
from app.models.user import User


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
    def __init__(self, *, get_map=None, scalar_results=None, scalars_results=None, execute_results=None):
        self.get_map = dict(get_map or {})
        self.scalar_results = list(scalar_results or [])
        self.scalars_results = list(scalars_results or [])
        self.execute_results = list(execute_results or [])
        self.statements = []
        self.added = []
        self.committed = False

    def get(self, model, pk):
        return self.get_map.get((model, pk))

    def scalar(self, statement):
        self.statements.append(str(statement))
        if self.scalar_results:
            return self.scalar_results.pop(0)
        return None

    def scalars(self, statement):
        self.statements.append(str(statement))
        if self.scalars_results:
            return FakeScalarResult(self.scalars_results.pop(0))
        return FakeScalarResult([])

    def execute(self, statement):
        self.statements.append(str(statement))
        if self.execute_results:
            return FakeExecuteResult(self.execute_results.pop(0))
        return FakeExecuteResult([])

    def add(self, record):
        now = datetime.now(UTC)
        if getattr(record, "id", None) is None:
            record.id = uuid4()
        if getattr(record, "created_at", None) is None:
            record.created_at = now
        if getattr(record, "updated_at", None) is None:
            record.updated_at = now
        if getattr(record, "is_active", None) is None:
            record.is_active = True
        self.added.append(record)

    def flush(self):
        pass

    def commit(self):
        self.committed = True

    def refresh(self, _record):
        pass


def make_user(role: RoleName, *, gym_id):
    return SimpleNamespace(
        id=uuid4(),
        gym_id=gym_id,
        role=role.value,
        email=f"{role.value}-{uuid4()}@example.com",
        full_name=f"{role.value.title()} User",
        phone="9999999999",
        is_active=True,
        is_email_verified=True,
        profile={},
        permission_overrides=[],
    )


def make_trainer(*, gym_id, user_id, full_name="Coach Sam"):
    now = datetime.now(UTC)
    return Trainer(
        id=uuid4(),
        gym_id=gym_id,
        user_id=user_id,
        full_name=full_name,
        email="coach@example.com",
        phone="9876543210",
        bio="Certified strength coach",
        specialties=["Strength", "Mobility"],
        hourly_rate_cents=150000,
        commission_rate=15.0,
        extra_data={},
        created_at=now,
        updated_at=now,
        created_by=None,
        updated_by=None,
        is_active=True,
    )


def make_gym(*, gym_id):
    now = datetime.now(UTC)
    return Gym(
        id=gym_id,
        name="Iron Peak Gym",
        code="PULS-IRON01",
        status=GymStatus.ACTIVE.value,
        email="owner@ironpeak.com",
        phone="9876500000",
        address="10 Main Street",
        timezone="UTC",
        settings={},
        created_at=now,
        updated_at=now,
        created_by=None,
        updated_by=None,
        is_active=True,
    )


@contextmanager
def client_as(user, db, gym_id):
    app.dependency_overrides[get_current_user] = lambda: user
    app.dependency_overrides[get_db] = lambda: db
    app.dependency_overrides[get_current_gym_id] = lambda: gym_id
    try:
        with TestClient(app) as client:
            yield client
    finally:
        app.dependency_overrides.clear()


def test_trainer_today_attendance_scoped_and_computes_limit():
    gym_id = uuid4()
    trainer_user = make_user(RoleName.TRAINER, gym_id=gym_id)
    trainer = make_trainer(gym_id=gym_id, user_id=trainer_user.id)
    gym = make_gym(gym_id=gym_id)
    member_id = uuid4()
    now = datetime.now(UTC)

    records = [
        Attendance(
            id=uuid4(),
            gym_id=gym_id,
            member_id=member_id,
            trainer_id=trainer.id,
            check_in_at=now - timedelta(hours=4),
            check_out_at=now - timedelta(hours=3),
            source=AttendanceSource.MANUAL.value,
            notes=None,
            device_payload={},
            created_at=now,
            updated_at=now,
            is_active=True,
        ),
        Attendance(
            id=uuid4(),
            gym_id=gym_id,
            member_id=member_id,
            trainer_id=trainer.id,
            check_in_at=now - timedelta(hours=3),
            check_out_at=now - timedelta(hours=2),
            source=AttendanceSource.MANUAL.value,
            notes=None,
            device_payload={},
            created_at=now,
            updated_at=now,
            is_active=True,
        ),
        Attendance(
            id=uuid4(),
            gym_id=gym_id,
            member_id=member_id,
            trainer_id=trainer.id,
            check_in_at=now - timedelta(hours=2),
            check_out_at=now - timedelta(hours=1),
            source=AttendanceSource.MANUAL.value,
            notes=None,
            device_payload={},
            created_at=now,
            updated_at=now,
            is_active=True,
        ),
        Attendance(
            id=uuid4(),
            gym_id=gym_id,
            member_id=member_id,
            trainer_id=trainer.id,
            check_in_at=now - timedelta(minutes=10),
            check_out_at=None,
            source=AttendanceSource.MANUAL.value,
            notes=None,
            device_payload={},
            created_at=now,
            updated_at=now,
            is_active=True,
        ),
    ]
    db = FakeSession(
        get_map={(Gym, gym_id): gym},
        scalar_results=[trainer],
        scalars_results=[records],
    )

    with client_as(trainer_user, db, gym_id) as client:
        res = client.get("/api/v1/attendance/daily/today")

    assert res.status_code == 200
    body = res.json()
    assert body["total_check_ins"] == 4
    assert body["total_check_outs"] == 3
    assert body["currently_checked_in"] == 1
    assert body["members_at_limit"] == 1
    assert any("attendance.trainer_id" in stmt for stmt in db.statements)


def test_trainer_today_attendance_rejects_unconfigured_trainer():
    gym_id = uuid4()
    trainer_user = make_user(RoleName.TRAINER, gym_id=gym_id)
    gym = make_gym(gym_id=gym_id)
    db = FakeSession(get_map={(Gym, gym_id): gym}, scalar_results=[None])

    with client_as(trainer_user, db, gym_id) as client:
        res = client.get("/api/v1/attendance/daily/today")

    assert res.status_code == 403
    assert "Trainer profile is not configured" in res.json()["detail"]


def test_trainer_me_profile_get_and_safe_patch():
    gym_id = uuid4()
    trainer_user = make_user(RoleName.TRAINER, gym_id=gym_id)
    trainer = make_trainer(gym_id=gym_id, user_id=trainer_user.id)

    db = FakeSession(
        scalar_results=[trainer, trainer],
        execute_results=[[(trainer.id, 4.75, 4)], [(trainer.id, 4.75, 4)]],
    )

    with client_as(trainer_user, db, gym_id) as client:
        res_get = client.get("/api/v1/trainers/me")
        assert res_get.status_code == 200
        assert res_get.json()["full_name"] == "Coach Sam"
        assert res_get.json()["average_rating"] == 4.8
        assert res_get.json()["total_reviews"] == 4

        res_patch = client.patch(
            "/api/v1/trainers/me",
            json={
                "bio": " Updated bio for strength coaching ",
                "specialties": [" Powerlifting ", "", "Mobility"],
                "phone": "9988776655",
                "hourly_rate_cents": 999999,
            },
        )
        assert res_patch.status_code == 200
        patched = res_patch.json()
        assert patched["bio"] == "Updated bio for strength coaching"
        assert patched["specialties"] == ["Powerlifting", "Mobility"]
        assert patched["phone"] == "9988776655"
        assert patched["hourly_rate_cents"] == 150000


def test_trainer_me_feedback_returns_reviews_and_blocks_non_trainers():
    gym_id = uuid4()
    trainer_user = make_user(RoleName.TRAINER, gym_id=gym_id)
    trainer = make_trainer(gym_id=gym_id, user_id=trainer_user.id)
    member_id = uuid4()
    now = datetime.now(UTC)

    feedback_row = TrainerFeedback(
        id=uuid4(),
        gym_id=gym_id,
        trainer_id=trainer.id,
        member_id=member_id,
        review_month=date(2026, 12, 1),
        rating=5,
        feedback_option="Personalized my workouts",
        feedback_text="Great form coaching every session.",
        created_at=now,
        updated_at=now,
        is_active=True,
    )
    member = SimpleNamespace(id=member_id, member_name="Priya Sharma")

    db = FakeSession(
        scalar_results=[trainer],
        scalars_results=[[feedback_row], [member]],
    )
    with client_as(trainer_user, db, gym_id) as client:
        res = client.get("/api/v1/trainers/me/feedback")

    assert res.status_code == 200
    data = res.json()
    assert data["average_rating"] == 5.0
    assert data["total_reviews"] == 1
    assert data["star_distribution"]["5"] == 1
    assert data["reviews"][0]["member_name"] == "Priya Sharma"

    member_user = make_user(RoleName.MEMBER, gym_id=gym_id)
    with client_as(member_user, FakeSession(), gym_id) as client:
        denied = client.get("/api/v1/trainers/me/feedback")
    assert denied.status_code == 403


def test_trainer_list_trainers_scoped_to_self():
    gym_id = uuid4()
    trainer_user = make_user(RoleName.TRAINER, gym_id=gym_id)
    trainer = make_trainer(gym_id=gym_id, user_id=trainer_user.id)
    db = FakeSession(
        scalar_results=[trainer],
        execute_results=[[(trainer.id, 4.5, 2)]],
    )

    with client_as(trainer_user, db, gym_id) as client:
        res = client.get("/api/v1/trainers")

    assert res.status_code == 200
    rows = res.json()
    assert len(rows) == 1
    assert rows[0]["id"] == str(trainer.id)


def test_trainer_blocked_from_owner_subscription_and_support_tickets_and_no_mock_defaults():
    gym_id = uuid4()
    trainer_user = make_user(RoleName.TRAINER, gym_id=gym_id)

    with client_as(trainer_user, FakeSession(), gym_id) as client:
        assert client.get("/api/v1/gyms/me/subscription").status_code == 403
        assert client.get("/api/v1/gyms/me/support-tickets").status_code == 403
        assert (
            client.post(
                "/api/v1/gyms/me/support-tickets",
                json={"category": "billing", "summary": "Test", "description": "Test desc"},
            ).status_code
            == 403
        )

    owner_user = make_user(RoleName.GYM_OWNER, gym_id=gym_id)
    gym = make_gym(gym_id=gym_id)
    db = FakeSession(scalar_results=[None, gym, gym])
    with client_as(owner_user, db, gym_id) as client:
        sub_res = client.get("/api/v1/gyms/me/subscription")
        assert sub_res.status_code == 200
        sub_body = sub_res.json()
        assert sub_body["tier_slug"] == "none"
        assert sub_body["status"] == "inactive"
        assert sub_body["amount_cents"] == 0
        assert sub_body["plan_name"] == "No active plan"

        tickets_res = client.get("/api/v1/gyms/me/support-tickets")
        assert tickets_res.status_code == 200
        assert tickets_res.json() == []
