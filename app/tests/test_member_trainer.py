from types import SimpleNamespace
from uuid import uuid4
from app.api.v1 import member as endpoint
from app.tests.test_rbac_endpoints import make_member


def test_get_member_trainer_returns_none_if_unassigned(monkeypatch):
    gym_id = uuid4()
    member = make_member(gym_id=gym_id)
    member.trainer_id = None
    monkeypatch.setattr(endpoint, "_get_current_member", lambda db, user: member)

    result = endpoint.get_member_trainer(db=SimpleNamespace(), current_user=SimpleNamespace(gym_id=gym_id))
    assert result is None


def test_get_member_trainer_dynamic_stats_and_schedule(monkeypatch):
    gym_id = uuid4()
    trainer_id = uuid4()
    member = make_member(gym_id=gym_id)
    member.trainer_id = trainer_id

    trainer = SimpleNamespace(
        id=trainer_id,
        gym_id=gym_id,
        full_name="Trainer Rohit",
        email="rohit@gym.com",
        phone="+91 98765-43210",
        bio="Lead strength coach",
        specialties=["Head Strength Coach", "Certified Master Personal Trainer • 6+ Yrs Experience", "6+ Yrs Experience"],
        extra_data={},
    )

    monkeypatch.setattr(endpoint, "_get_current_member", lambda db, user: member)
    monkeypatch.setattr(endpoint, "_get_workout_plans", lambda db, m: [])
    monkeypatch.setattr(endpoint, "_get_meal_plans", lambda db, m: [])

    class FakeSession:
        def scalar(self, statement):
            stmt_str = str(statement)
            if "FROM trainers" in stmt_str:
                return trainer
            if "count(members.id)" in stmt_str or "count(" in stmt_str:
                # Active clients query
                return 42
            return None

        def execute(self, statement):
            # Review count & avg query
            class RowResult:
                def first(self):
                    return (15, 4.8)
            return RowResult()

    result = endpoint.get_member_trainer(db=FakeSession(), current_user=SimpleNamespace(gym_id=gym_id))
    assert result is not None
    assert result.trainer_uuid == trainer_id
    assert result.trainer_name == "Trainer Rohit"
    assert result.email == "rohit@gym.com"
    assert result.phone == "+91 98765-43210"
    assert result.role == "Head Strength Coach"
    # Verify duplicate qualification bug is fixed:
    assert result.qualifications == ["Certified Master Personal Trainer", "6+ Yrs Experience"]
    # Verify dynamic stats
    assert result.total_reviews == 15
    assert result.average_rating == 4.8
    assert result.active_clients == 42
    # Verify weekly schedule Mon-Sun
    assert len(result.schedule) == 7
    days = [item["day"] for item in result.schedule]
    assert days == ["Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun"]
    assert result.availability_status is not None
    assert result.next_available_slot is not None

