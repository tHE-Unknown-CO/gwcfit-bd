from types import SimpleNamespace
from uuid import uuid4
from datetime import datetime, UTC
import pytest
from fastapi import HTTPException
from app.api.v1 import member as endpoint
from app.schemas.member_dashboard import RedeemPerkRequest
from app.tests.test_rbac_endpoints import make_member


def test_get_member_gamification_dynamic(monkeypatch):
    gym_id = uuid4()
    member = make_member(gym_id=gym_id)
    gym = SimpleNamespace(id=gym_id, name="ZD Fitness Moshi")

    monkeypatch.setattr(endpoint, "_get_current_member", lambda db, user: member)
    monkeypatch.setattr(endpoint, "_get_gym", lambda db, user: gym)
    monkeypatch.setattr(endpoint, "_get_attendance_records", lambda db, m: [
        SimpleNamespace(check_in_at=datetime(2026, 11, 7, 7, 30, tzinfo=UTC)),
        SimpleNamespace(check_in_at=datetime(2026, 11, 6, 9, 0, tzinfo=UTC)),
    ])
    monkeypatch.setattr(endpoint, "_get_workout_plans", lambda db, m: [])
    monkeypatch.setattr(endpoint, "_get_meal_plans", lambda db, m: [])

    class FakeSession:
        def scalar(self, statement):
            return None

    result = endpoint.get_member_gamification(db=FakeSession(), current_user=SimpleNamespace(gym_id=gym_id))
    assert result.streak_days == 2
    assert result.pass_status == "Active Pass"
    assert len(result.badges) == 6
    assert len(result.challenges) == 3
    assert len(result.perks) == 3
    assert result.challenges[0].current_progress == 2
    assert result.challenges[0].badge_tag == "IN_PROGRESS"


def test_redeem_member_perk_insufficient_points(monkeypatch):
    gym_id = uuid4()
    member = make_member(gym_id=gym_id)
    member.extra_data = {"gamification": {"points": 50}}
    gym = SimpleNamespace(id=gym_id, name="ZD Fitness Moshi")

    monkeypatch.setattr(endpoint, "_get_current_member", lambda db, user: member)
    monkeypatch.setattr(endpoint, "_get_gym", lambda db, user: gym)
    monkeypatch.setattr(endpoint, "_get_attendance_records", lambda db, m: [])
    monkeypatch.setattr(endpoint, "_get_workout_plans", lambda db, m: [])

    class FakeSession:
        def scalar(self, statement):
            return None

    with pytest.raises(HTTPException) as exc_info:
        endpoint.redeem_member_perk(
            payload=RedeemPerkRequest(perk_id="perk-shake"),
            db=FakeSession(),
            current_user=SimpleNamespace(id=uuid4(), gym_id=gym_id),
        )
    assert exc_info.value.status_code == 400
    assert "Insufficient points" in exc_info.value.detail


def test_redeem_member_perk_success(monkeypatch):
    gym_id = uuid4()
    user_id = uuid4()
    member = make_member(gym_id=gym_id)
    member.extra_data = {"gamification": {"points": 300}}
    gym = SimpleNamespace(id=gym_id, name="ZD Fitness Moshi")

    monkeypatch.setattr(endpoint, "_get_current_member", lambda db, user: member)
    monkeypatch.setattr(endpoint, "_get_gym", lambda db, user: gym)
    monkeypatch.setattr(endpoint, "_get_attendance_records", lambda db, m: [])
    monkeypatch.setattr(endpoint, "_get_workout_plans", lambda db, m: [])

    class FakeSession:
        def scalar(self, statement):
            return None
        def commit(self):
            pass
        def refresh(self, obj):
            pass

    response = endpoint.redeem_member_perk(
        payload=RedeemPerkRequest(perk_id="perk-shake"),
        db=FakeSession(),
        current_user=SimpleNamespace(id=user_id, gym_id=gym_id),
    )
    assert response.success is True
    assert response.remaining_points == 150
    assert "Free Post-Workout Whey Shake" in response.message

