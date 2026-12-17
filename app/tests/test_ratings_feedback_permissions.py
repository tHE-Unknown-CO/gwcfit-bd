from datetime import UTC, date, datetime
from types import SimpleNamespace
from uuid import uuid4

from fastapi.testclient import TestClient

from app.api.v1 import reports as reports_router
from app.auth.passwords import hash_password
from app.database.session import get_db
from app.dependencies.auth import get_current_user
from app.dependencies.tenant import get_current_gym_id
from app.main import app
from app.models.enums import PermissionCode, RoleName
from app.models.gym_feedback import GymFeedback
from app.models.user import User
from app.schemas.gym_feedback import GymFeedbackSummary
from app.schemas.ratings import ManagedReview, RatingsDashboard


class FakeScalarResult:
    def __init__(self, values):
        self.values = values

    def all(self):
        return self.values


class FakeSession:
    def __init__(self, *, scalar_results=None, scalars_results=None):
        self.scalar_results = list(scalar_results or [])
        self.scalars_results = list(scalars_results or [])
        self.committed = False

    def scalar(self, _statement):
        if self.scalar_results:
            return self.scalar_results.pop(0)
        return None

    def scalars(self, _statement):
        if self.scalars_results:
            return FakeScalarResult(self.scalars_results.pop(0))
        return FakeScalarResult([])

    def commit(self):
        self.committed = True


def _make_user(role: RoleName, gym_id):
    return User(
        id=uuid4(),
        gym_id=gym_id,
        full_name=f"Test {role.value}",
        email=f"{role.value}_{uuid4().hex[:6]}@pulsefit.example",
        phone="9876543210",
        hashed_password=hash_password("Secret123!"),
        role=role.value,
        is_email_verified=True,
        is_active=True,
    )


def _sample_review(review_id, member_id, owner_reply: str | None = None) -> ManagedReview:
    now = datetime.now(UTC)
    return ManagedReview(
        id=review_id,
        review_type="gym",
        member_id=member_id,
        member_name="Aarti Deshmukh",
        trainer_id=None,
        trainer_name=None,
        review_month=date(2026, 12, 1),
        rating=5,
        feedback="Clean equipment and helpful front desk.",
        owner_reply=owner_reply,
        replied_at=now if owner_reply else None,
        created_at=now,
        updated_at=now,
    )


def test_receptionist_has_view_only_ratings_access(monkeypatch) -> None:
    gym_id = uuid4()
    member_id = uuid4()
    review_id = uuid4()
    receptionist = _make_user(RoleName.RECEPTIONIST, gym_id)
    fake_db = FakeSession()

    monkeypatch.setattr(
        reports_router,
        "get_ratings_dashboard",
        lambda _db, _gym_id: RatingsDashboard(
            gym_average_rating=5.0,
            gym_total_reviews=1,
            combined_average_rating=5.0,
            total_reviews=1,
            response_rate=0.0,
            reviews=[_sample_review(review_id, member_id)],
        ),
    )
    monkeypatch.setattr(
        reports_router,
        "get_gym_feedback_summary",
        lambda _db, _gym_id: GymFeedbackSummary(average_rating=5.0, total_reviews=1),
    )

    app.dependency_overrides[get_db] = lambda: fake_db
    app.dependency_overrides[get_current_user] = lambda: receptionist
    app.dependency_overrides[get_current_gym_id] = lambda: gym_id

    try:
        client = TestClient(app)

        res_ratings = client.get("/api/v1/reports/ratings")
        assert res_ratings.status_code == 200
        assert res_ratings.json()["total_reviews"] == 1

        res_feedback = client.get("/api/v1/reports/gym-feedback")
        assert res_feedback.status_code == 200
        assert res_feedback.json()["total_reviews"] == 1

        res_reply = client.put(
            f"/api/v1/reports/ratings/gym/{review_id}/reply",
            json={"reply": "Thank you for visiting!"},
        )
        assert res_reply.status_code == 403

        # Financial/operational reports must remain blocked for receptionist
        assert client.get("/api/v1/reports/dashboard").status_code == 403
        assert client.get("/api/v1/reports/attendance-methods").status_code == 403

        # Even with a manage_reports override, receptionist cannot reply
        receptionist_with_override = SimpleNamespace(
            id=receptionist.id,
            gym_id=gym_id,
            role=RoleName.RECEPTIONIST.value,
            is_active=True,
            permission_overrides=[
                SimpleNamespace(permission=PermissionCode.MANAGE_REPORTS.value, allowed=True)
            ],
        )
        app.dependency_overrides[get_current_user] = lambda: receptionist_with_override
        res_reply_override = client.put(
            f"/api/v1/reports/ratings/gym/{review_id}/reply",
            json={"reply": "Attempted override reply"},
        )
        assert res_reply_override.status_code == 403
    finally:
        app.dependency_overrides.clear()


def test_gym_owner_can_view_and_reply_while_trainer_and_member_are_blocked(monkeypatch) -> None:
    gym_id = uuid4()
    member_id = uuid4()
    review_id = uuid4()
    owner = _make_user(RoleName.GYM_OWNER, gym_id)
    trainer = _make_user(RoleName.TRAINER, gym_id)
    member = _make_user(RoleName.MEMBER, gym_id)

    review_record = GymFeedback(
        id=review_id,
        gym_id=gym_id,
        member_id=member_id,
        review_month=date(2026, 12, 1),
        rating=5,
        feedback_text="Great gym!",
        is_active=True,
    )
    fake_db = FakeSession(scalar_results=[review_record])

    monkeypatch.setattr(
        reports_router,
        "get_ratings_dashboard",
        lambda _db, _gym_id: RatingsDashboard(
            gym_average_rating=5.0,
            gym_total_reviews=1,
            combined_average_rating=5.0,
            total_reviews=1,
            response_rate=100.0,
            reviews=[_sample_review(review_id, member_id, owner_reply=review_record.owner_reply)],
        ),
    )

    app.dependency_overrides[get_db] = lambda: fake_db
    app.dependency_overrides[get_current_gym_id] = lambda: gym_id

    try:
        client = TestClient(app)

        app.dependency_overrides[get_current_user] = lambda: owner
        res_ratings = client.get("/api/v1/reports/ratings")
        assert res_ratings.status_code == 200

        res_reply = client.put(
            f"/api/v1/reports/ratings/gym/{review_id}/reply",
            json={"reply": "Thanks for the great feedback!"},
        )
        assert res_reply.status_code == 200
        assert res_reply.json()["owner_reply"] == "Thanks for the great feedback!"
        assert fake_db.committed is True

        for blocked_user in (trainer, member):
            app.dependency_overrides[get_current_user] = lambda u=blocked_user: u
            assert client.get("/api/v1/reports/ratings").status_code == 403
            assert (
                client.put(
                    f"/api/v1/reports/ratings/gym/{review_id}/reply",
                    json={"reply": "Unauthorized"},
                ).status_code
                == 403
            )
    finally:
        app.dependency_overrides.clear()
