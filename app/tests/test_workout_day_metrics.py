from __future__ import annotations

from datetime import UTC, date, datetime
from types import SimpleNamespace
from uuid import uuid4

from app.api.v1 import member as member_api
from app.schemas.member_dashboard import MemberWorkoutComplete
from app.services.workout_metrics import (
    compute_monthly_workout_consistency,
    estimate_workout_duration_minutes,
    estimate_workout_energy_kcal,
    is_plan_scheduled_for_date,
)


def _make_plan(**overrides):
    defaults = {
        "id": uuid4(),
        "gym_id": uuid4(),
        "gym_name": "PulseFit Gym",
        "member_id": uuid4(),
        "member_name": "Mahesh Member",
        "trainer_id": uuid4(),
        "trainer_name": "Coach Rohit",
        "title": "Back Workout",
        "goal": "Back Strength",
        "level": "First Level",
        "starts_at": None,
        "ends_at": None,
        "sessions": [
            {"name": "Lat Pulldown", "sets": 4, "reps": "10-12"},
            {"name": "Barbell Row", "sets": 4, "reps": "8-10"},
            {"name": "Seated Cable Row", "sets": 3, "reps": "12"},
            {"name": "Single Arm DB Row", "sets": 3, "reps": "12"},
            {"name": "Face Pull", "sets": 3, "reps": "15"},
            {"name": "Back Extension", "sets": 3, "reps": "15"},
        ],
    }
    defaults.update(overrides)
    return SimpleNamespace(**defaults)


def test_plan_schedule_respects_date_bounds_and_weekday_splits():
    wed = date(2026, 12, 9)  # Wednesday
    thu = date(2026, 12, 10)  # Thursday

    # Flat untagged plan is assigned daily within date bounds
    assert is_plan_scheduled_for_date(
        starts_at=date(2026, 12, 1),
        ends_at=date(2026, 12, 31),
        sessions=[{"name": "Lat Pulldown", "sets": 4, "reps": 10}],
        target_date=wed,
    ) is True

    # Future plan is NOT assigned today
    assert is_plan_scheduled_for_date(
        starts_at=date(2026, 12, 15),
        ends_at=None,
        sessions=[{"name": "Squat", "sets": 4, "reps": 8}],
        target_date=wed,
    ) is False

    # Ended plan is NOT assigned today
    assert is_plan_scheduled_for_date(
        starts_at=date(2026, 11, 1),
        ends_at=date(2026, 12, 5),
        sessions=[{"name": "Squat", "sets": 4, "reps": 8}],
        target_date=wed,
    ) is False

    # Mon/Wed/Fri split is scheduled on Wednesday, rest day on Thursday
    split_sessions = [
        {"day": "Monday", "duration_minutes": 45, "exercises": [{"name": "Bench Press"}]},
        {"day": "Wednesday", "duration_minutes": 50, "exercises": [{"name": "Deadlift"}]},
        {"day": "Friday", "duration_minutes": 40, "exercises": [{"name": "Squat"}]},
    ]
    assert is_plan_scheduled_for_date(
        starts_at=None, ends_at=None, sessions=split_sessions, target_date=wed
    ) is True
    assert is_plan_scheduled_for_date(
        starts_at=None, ends_at=None, sessions=split_sessions, target_date=thu
    ) is False


def test_today_workout_duration_and_active_energy_calculation():
    # 6 flat exercises -> 48 mins -> moderate gym workout at 70 kg => round(4.5 * 3.5 * 70 / 200 * 48) = 265 kcal
    six_exercises = [{"name": f"Ex {i}", "sets": 3, "reps": 12} for i in range(6)]
    duration = estimate_workout_duration_minutes(
        today_workout=six_exercises[0],
        sessions=six_exercises,
        is_assigned_today=True,
    )
    assert duration == 48

    energy_70 = estimate_workout_energy_kcal(
        duration_minutes=duration,
        today_workout=six_exercises[0],
        level="First Level",
        goal="Back Workout",
        weight_kg=70.0,
    )
    assert energy_70 == 265

    # Heavier member & vigorous HIIT burns proportionally more active energy
    energy_hiit_80 = estimate_workout_energy_kcal(
        duration_minutes=45,
        today_workout={"duration_minutes": 45},
        level="Advanced HIIT",
        goal="Fat Loss",
        weight_kg=80.0,
    )
    # 7.0 * 3.5 * 80 / 200 * 45 = 441 kcal
    assert energy_hiit_80 == 441

    # Explicit duration & calories on today_workout take priority
    explicit_item = {"duration_minutes": 55, "calories_kcal": 390}
    assert estimate_workout_duration_minutes(
        today_workout=explicit_item, sessions=[explicit_item], is_assigned_today=True
    ) == 55
    assert estimate_workout_energy_kcal(
        duration_minutes=55,
        today_workout=explicit_item,
        level="Beginner",
        goal="Mobility",
        weight_kg=60.0,
    ) == 390

    # Off day returns 0 duration
    assert estimate_workout_duration_minutes(
        today_workout=explicit_item, sessions=[explicit_item], is_assigned_today=False
    ) == 0


def test_monthly_workout_consistency_is_strictly_month_wise_and_deduplicates_days():
    today = date(2026, 12, 9)  # Dec 2026 has 31 calendar days
    daily_plan = _make_plan(starts_at=None, ends_at=None)

    completions = [
        # Previous month completion MUST NOT count toward December
        {"completed_at": "2026-11-29T10:00:00+00:00", "status": "completed"},
        # 4 distinct days in December (with 2 sessions on Dec 9 counted as 1 unique day)
        {"completed_at": "2026-12-01T08:00:00+00:00", "status": "completed"},
        {"completed_at": "2026-12-03T08:00:00+00:00", "status": "completed"},
        {"completed_at": "2026-12-05T08:00:00+00:00", "status": "completed"},
        {"completed_at": "2026-12-09T07:30:00+00:00", "status": "completed"},
        {"completed_at": "2026-12-09T18:00:00+00:00", "status": "completed"},
    ]

    monthly = compute_monthly_workout_consistency(
        completions=completions,
        plans=[daily_plan],
        today=today,
        tz=UTC,
    )
    assert monthly["monthly_completed_days"] == 4
    assert monthly["monthly_target_days"] == 31
    assert monthly["monthly_elapsed_target_days"] == 9
    assert monthly["monthly_consistency"] == 12.9
    assert monthly["monthly_month_label"] == "Dec 2026"

    # Mid-month start date (Dec 5 -> 27 scheduled days in Dec 5..31, NOT just 5 elapsed days!)
    mid_plan = _make_plan(starts_at=date(2026, 12, 5), ends_at=None)
    mid_monthly = compute_monthly_workout_consistency(
        completions=[
            {"completed_at": "2026-12-05T08:00:00+00:00", "status": "completed"},
            {"completed_at": "2026-12-07T08:00:00+00:00", "status": "completed"},
            {"completed_at": "2026-12-09T08:00:00+00:00", "status": "completed"},
        ],
        plans=[mid_plan],
        today=today,
        tz=UTC,
    )
    assert mid_monthly["monthly_completed_days"] == 3
    assert mid_monthly["monthly_target_days"] == 27
    assert mid_monthly["monthly_elapsed_target_days"] == 5
    assert mid_monthly["monthly_consistency"] == 11.1

    # Regression test: member starting Dec 9 on Mon/Wed/Fri/Sat split viewed on Dec 10 (rest day)
    # MUST show full December scheduled days (13 days: Dec 9..Dec 31), NEVER 0/1 days!
    dec9_split_plan = _make_plan(
        starts_at=date(2026, 12, 9),
        ends_at=date(2027, 1, 7),
        sessions=[
            {"day": "Monday, Wednesday, Friday, Saturday", "exercises": [{"name": "Goblet Squat"}]},
        ],
    )
    dec10_monthly = compute_monthly_workout_consistency(
        completions=[],
        plans=[dec9_split_plan],
        today=date(2026, 12, 10),
        tz=UTC,
    )
    assert dec10_monthly["monthly_completed_days"] == 0
    assert dec10_monthly["monthly_target_days"] == 13
    assert dec10_monthly["monthly_consistency"] == 0.0
    assert dec10_monthly["monthly_month_label"] == "Dec 2026"


def test_workout_response_tracks_today_completion_separately_from_yesterday(monkeypatch):
    fixed_now = datetime(2026, 12, 9, 10, 0, tzinfo=UTC)
    monkeypatch.setattr(member_api, "_now", lambda: fixed_now)
    monkeypatch.setattr(member_api, "gym_local_today", lambda gym: date(2026, 12, 9))

    plan = _make_plan(starts_at=date(2026, 12, 1))
    member = SimpleNamespace(
        id=plan.member_id,
        gym_id=plan.gym_id,
        member_name="Mahesh Member",
        extra_data={
            "weight": 70,
            "workout_completions": [
                {
                    "workout_plan_uuid": str(plan.id),
                    "completed_at": "2026-12-08T09:00:00+00:00",
                    "status": "completed",
                    "duration_minutes": 48,
                    "calories_burned": 265,
                }
            ],
        },
    )
    gym = SimpleNamespace(id=plan.gym_id, timezone="UTC")

    # Yesterday's completion counts toward full December monthly consistency (1/31 days),
    # while TODAY's workout starts fresh at 0m / 0 kcal / not_started!
    before_today = member_api._workout_response(plan, member, gym=gym, all_plans=[plan])
    assert before_today.is_assigned_today is True
    assert before_today.completed_today is False
    assert before_today.completion_status == "not_started"
    # 48 min Back Workout + 7 min Upper Body Warm-Up = 55 min total planned Workout Goal duration
    assert before_today.warmup is not None
    assert before_today.warmup.duration_minutes == 7
    assert before_today.today_duration_minutes == 55
    assert before_today.today_completed_duration_minutes == 0
    assert before_today.today_calories_kcal == 303
    assert before_today.today_completed_calories_kcal == 0
    assert before_today.monthly_completed_days == 1
    assert before_today.monthly_target_days == 31
    assert before_today.monthly_consistency == 3.2
    assert before_today.monthly_month_label == "Dec 2026"

    # After completing today's workout (42 min timed session -> 232 kcal)
    member.extra_data["workout_completions"].insert(
        0,
        {
            "workout_plan_uuid": str(plan.id),
            "completed_at": fixed_now.isoformat(),
            "status": "completed",
            "duration_minutes": 42,
            "calories_burned": 232,
        },
    )
    after_today = member_api._workout_response(plan, member, gym=gym, all_plans=[plan])
    assert after_today.completed_today is True
    assert after_today.completion_status == "completed"
    assert after_today.today_completed_duration_minutes == 42
    assert after_today.today_completed_calories_kcal == 232
    assert after_today.monthly_completed_days == 2
    assert after_today.monthly_target_days == 31
    assert after_today.monthly_consistency == 6.5


def test_complete_workout_schema_accepts_optional_duration_and_calories():
    payload = MemberWorkoutComplete(
        notes="Finished Back Workout",
        exercises=[{"name": "Lat Pulldown", "completed": True}],
        duration_minutes=46,
        calories_burned=254,
    )
    assert payload.duration_minutes == 46
    assert payload.calories_burned == 254

    minimal = MemberWorkoutComplete()
    assert minimal.duration_minutes is None
    assert minimal.calories_burned is None
