from __future__ import annotations

from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from uuid import uuid4

import pytest
from fastapi import HTTPException

from app.api.v1 import member as member_api
from app.api.v1 import workout_plans as workout_plans_api
from app.models.enums import RoleName
from app.schemas.member_dashboard import DefaultWorkoutProgramSelect, MemberWorkoutComplete
from app.schemas.plans import DayWiseWorkoutAssignCreate, WeeklyProgramAssignCreate
from app.services.default_workouts import (
    DEFAULT_WEEKLY_PROGRAMS,
    DEFAULT_WORKOUT_TYPES,
    WEEKDAYS_ORDERED,
    build_default_workout_plans,
    build_weekly_schedule_overview,
    default_workout_uuid,
    recommend_program_for_member,
)


def _make_member(
    *,
    plan_name: str | None = "Basic Monthly Plan",
    duration_days: int | None = 30,
    fitness_goal: str | None = None,
    gender: str | None = "Male",
    extra_data: dict | None = None,
):
    gym_id = uuid4()
    member_id = uuid4()
    membership_plan = (
        SimpleNamespace(
            id=uuid4(),
            gym_id=gym_id,
            name=plan_name,
            duration_days=duration_days,
            price_cents=150000,
            currency="INR",
            features=["Gym Access"],
        )
        if plan_name is not None
        else None
    )
    merged_extra = {"weight": 72, "height": 175}
    if gender:
        merged_extra["gender"] = gender
    if fitness_goal:
        merged_extra["fitness_goal"] = fitness_goal
    if extra_data:
        merged_extra.update(extra_data)

    return SimpleNamespace(
        id=member_id,
        gym_id=gym_id,
        gym_name="PulseFit Studio",
        user_id=uuid4(),
        member_name="Aarav Sharma",
        member_code="MBR-001",
        email="aarav@example.com",
        phone="9876543210",
        status="active",
        trainer_id=None,
        trainer_name=None,
        membership_plan_id=membership_plan.id if membership_plan else None,
        membership_plan_name=plan_name,
        membership_plan=membership_plan,
        membership_starts_at=date(2026, 12, 1),
        membership_ends_at=date(2026, 12, 31),
        emergency_contact={},
        extra_data=merged_extra,
        updated_by=None,
    )


class _FakeDb:
    def __init__(self, gym=None, db_workout_plan=None):
        self.gym = gym
        self.db_workout_plan = db_workout_plan
        self.commits = 0

    def scalar(self, statement):
        stmt = str(statement)
        if "FROM gyms" in stmt:
            return self.gym
        if "FROM workout_plans" in stmt:
            return self.db_workout_plan
        return None

    def scalars(self, statement):
        class _Res:
            def __init__(self, items):
                self._items = items

            def all(self):
                return self._items

        return _Res([])

    def commit(self):
        self.commits += 1

    def refresh(self, obj):
        return obj


def test_all_default_workout_types_exist_with_verified_male_and_female_gif_assets():
    # First confirm all core workout types are defined cleanly
    required_types = {
        "chest",
        "back",
        "legs",
        "shoulders",
        "arms",
        "core",
        "cardio",
        "full_body",
        "push",
        "pull",
        "upper_body",
        "lower_body",
    }
    assert required_types.issubset(set(DEFAULT_WORKOUT_TYPES.keys()))

    repo_root = Path(__file__).resolve().parents[3]
    male_dir = repo_root / "frontend" / "male_image"
    female_dir = repo_root / "frontend" / "female_image"

    for key, template in DEFAULT_WORKOUT_TYPES.items():
        assert len(template.exercises) >= 6, f"{key} should define at least 6 structured exercises"
        assert template.duration_minutes >= 25
        assert template.trainer_notes.strip()
        for ex in template.exercises:
            assert ex.sets >= 1
            assert ex.reps.strip()
            assert ex.rest.strip()
            if male_dir.exists() and female_dir.exists():
                assert (male_dir / f"{ex.slug}.gif").exists(), f"Missing male GIF for {key}/{ex.slug}"
                assert (female_dir / f"{ex.slug}.gif").exists(), f"Missing female GIF for {key}/{ex.slug}"


def test_plan_based_weekly_repetition_selection_1x_2x_3x_per_week():
    # Standard / Monthly plan -> Body-Part Split (1x/week per workout, 6 workouts/wk)
    basic_member = _make_member(plan_name="Standard Monthly", duration_days=30)
    prog_key, _ = recommend_program_for_member(basic_member)
    assert prog_key == "body_part_1x"

    # Pro / Annual plan -> Push/Pull/Legs (2x/week per workout, 6 sessions/wk)
    pro_member = _make_member(plan_name="Pro Annual Plan", duration_days=365)
    prog_key, _ = recommend_program_for_member(pro_member)
    assert prog_key == "ppl_2x"

    # Muscle Gain fitness goal -> 2x/week PPL even on basic membership
    muscle_member = _make_member(plan_name="Basic Plan", duration_days=30, fitness_goal="Muscle Gain")
    prog_key, _ = recommend_program_for_member(muscle_member)
    assert prog_key == "ppl_2x"

    # Weight Loss / Fat Loss goal -> 2x/week Upper/Lower + 2x Cardio (6 sessions/wk, Sunday Rest)
    fat_loss_member = _make_member(plan_name="Basic Plan", duration_days=30, fitness_goal="Fat Loss")
    prog_key, _ = recommend_program_for_member(fat_loss_member)
    assert prog_key == "upper_lower_2x"

    # Starter / Trial plan -> 3x/week Full Body + Tue/Thu/Sat Core & Cardio (6 sessions/wk, Sunday Rest)
    trial_member = _make_member(plan_name="7-Day Starter Trial", duration_days=7)
    prog_key, _ = recommend_program_for_member(trial_member)
    assert prog_key == "full_body_3x"

    # Verify repeat frequencies inside each program definition
    assert list(DEFAULT_WEEKLY_PROGRAMS["body_part_1x"].schedule_by_day.values()).count("back") == 1
    assert list(DEFAULT_WEEKLY_PROGRAMS["ppl_2x"].schedule_by_day.values()).count("push") == 2
    assert list(DEFAULT_WEEKLY_PROGRAMS["ppl_2x"].schedule_by_day.values()).count("pull") == 2
    assert list(DEFAULT_WEEKLY_PROGRAMS["ppl_2x"].schedule_by_day.values()).count("legs") == 2
    assert list(DEFAULT_WEEKLY_PROGRAMS["upper_lower_2x"].schedule_by_day.values()).count("upper_body") == 2
    assert list(DEFAULT_WEEKLY_PROGRAMS["upper_lower_2x"].schedule_by_day.values()).count("lower_body") == 2
    assert list(DEFAULT_WEEKLY_PROGRAMS["upper_lower_2x"].schedule_by_day.values()).count("cardio") == 2
    assert list(DEFAULT_WEEKLY_PROGRAMS["full_body_3x"].schedule_by_day.values()).count("full_body") == 3
    assert list(DEFAULT_WEEKLY_PROGRAMS["full_body_3x"].schedule_by_day.values()).count("core") == 2
    assert list(DEFAULT_WEEKLY_PROGRAMS["full_body_3x"].schedule_by_day.values()).count("cardio") == 1

    # Strict rule: Rest & Recovery day is ONLY Sunday across all weekly programs
    for pkey, prog in DEFAULT_WEEKLY_PROGRAMS.items():
        for weekday in WEEKDAYS_ORDERED[:6]:
            assert prog.schedule_by_day[weekday] in DEFAULT_WORKOUT_TYPES, (
                f"{pkey} must schedule a workout on {weekday}, not Rest & Recovery"
            )
        assert prog.schedule_by_day["Sunday"] is None, f"{pkey} must keep Sunday as Rest & Recovery"


def test_member_without_trainer_workouts_gets_default_workouts_on_workouts_dashboard_and_profile(monkeypatch):
    # Tuesday, Dec 8, 2026 -> Back Workout day in Classic Body-Part Split (1x/week)
    tuesday_now = datetime(2026, 12, 8, 10, 0, tzinfo=UTC)
    monkeypatch.setattr(member_api, "_now", lambda: tuesday_now)
    monkeypatch.setattr(member_api, "gym_local_today", lambda gym: date(2026, 12, 8))

    member = _make_member(plan_name="Monthly Standard", duration_days=30, gender="Female")
    gym = SimpleNamespace(id=member.gym_id, name="PulseFit Studio", timezone="UTC", is_active=True, settings={})
    db = _FakeDb(gym=gym)
    current_user = SimpleNamespace(id=member.user_id, gym_id=member.gym_id)

    monkeypatch.setattr(member_api, "_get_current_member", lambda db, user, lock=False: member)
    monkeypatch.setattr(member_api, "_get_gym", lambda db, user: gym)
    monkeypatch.setattr(member_api, "_get_workout_plans", lambda db, m, limit=100: [])
    monkeypatch.setattr(member_api, "_get_meal_plans", lambda db, m, limit=1: [])
    monkeypatch.setattr(member_api, "_get_payments", lambda db, m: [])
    monkeypatch.setattr(member_api, "_attendance_today", lambda db, m: None)
    monkeypatch.setattr(member_api, "sync_member_expiry_notification_for_member", lambda *a, **kw: None)

    # 1. GET /member/workouts returns all 6 default workouts with Tuesday's Back Workout first
    workouts = member_api.get_member_workouts(db=db, current_user=current_user)
    assert len(workouts) == 6
    assert all(w.is_default_plan is True for w in workouts)
    assert all(w.workout_source == "default" for w in workouts)
    assert workouts[0].workout_type == "back"
    assert workouts[0].workout_plan_name == "Back Workout"
    assert workouts[0].is_assigned_today is True
    assert workouts[0].warmup is not None
    assert workouts[0].warmup.duration_minutes == 7
    # Total duration includes 48m Back Workout + 7m Upper Body Warm-Up = 55m
    assert workouts[0].today_duration_minutes == 55
    assert workouts[0].today_calories_kcal > 0
    assert workouts[0].scheduled_days == ["Tuesday"]
    assert workouts[0].weekly_frequency == 1
    # Gender personalization flows into exercise GIF metadata
    assert workouts[0].sessions[0]["exercises"][0]["gender"] == "Female"
    # Non-Tuesday workouts are NOT counted toward today's goal ring target
    other_workouts = workouts[1:]
    assert all(w.is_assigned_today is False for w in other_workouts)
    assert all(w.today_duration_minutes == 0 for w in other_workouts)
    assert all(w.today_calories_kcal == 0 for w in other_workouts)

    # 2. GET /member/dashboard returns Tuesday's Back Workout as today_workout_plan
    dashboard = member_api.get_member_dashboard(db=db, current_user=current_user)
    assert dashboard.today_workout_plan is not None
    assert dashboard.today_workout_plan.workout_plan_name == "Back Workout"
    assert dashboard.today_workout_plan.is_default_plan is True

    # 3. GET /member/profile exposes default workout plan summary on member's profile
    profile = member_api.get_member_profile(db=db, current_user=current_user)
    assert profile.workout_source == "default"
    assert profile.active_workout_program_name == "Classic Body-Part Split (1x/Week)"
    assert profile.today_workout_title == "Back Workout"
    assert "Repeats every week" in (profile.weekly_workout_repeat_rule or "")


def test_completing_all_weekly_workouts_marks_cycle_complete_and_repeats_next_week(monkeypatch):
    # Pro member -> 2x/week Push/Pull/Legs (Mon..Sat = 6 total sessions, 3 unique workouts each repeated 2x/week)
    member = _make_member(plan_name="Elite Annual", duration_days=365)
    gym = SimpleNamespace(id=member.gym_id, name="PulseFit Studio", timezone="UTC", is_active=True, settings={})
    db = _FakeDb(gym=gym)
    current_user = SimpleNamespace(id=member.user_id, gym_id=member.gym_id)

    monkeypatch.setattr(member_api, "_get_current_member", lambda db, user, lock=False: member)
    monkeypatch.setattr(member_api, "_get_workout_plans", lambda db, m, limit=100: [])

    # Complete all 6 workouts across Week 1: Mon Dec 7 .. Sat Dec 12, 2026
    week1_days = [
        (date(2026, 12, 7), "push"),
        (date(2026, 12, 8), "pull"),
        (date(2026, 12, 9), "legs"),
        (date(2026, 12, 10), "push"),
        (date(2026, 12, 11), "pull"),
        (date(2026, 12, 12), "legs"),
    ]
    for day_date, wk_key in week1_days:
        dt = datetime(day_date.year, day_date.month, day_date.day, 17, 30, tzinfo=UTC)
        monkeypatch.setattr(member_api, "_now", lambda _dt=dt: _dt)
        monkeypatch.setattr(member_api, "gym_local_today", lambda g, _d=day_date: _d)

        plan_id = default_workout_uuid(member.id, "ppl_2x", wk_key)
        completed_resp = member_api.complete_member_workout(
            plan_id=plan_id,
            payload=MemberWorkoutComplete(notes=f"Done {wk_key}", duration_minutes=45),
            db=db,
            current_user=current_user,
        )
        assert completed_resp.completed_today is True
        assert completed_resp.is_default_plan is True

    # Inspect schedule on Saturday Dec 12 (end of completed Week 1)
    monkeypatch.setattr(member_api, "_now", lambda: datetime(2026, 12, 12, 20, 0, tzinfo=UTC))
    monkeypatch.setattr(member_api, "gym_local_today", lambda g: date(2026, 12, 12))
    week1_schedule = member_api.get_member_workout_schedule(db=db, current_user=current_user)
    assert week1_schedule.source == "default"
    assert week1_schedule.active_program_key == "ppl_2x"
    assert week1_schedule.total_sessions_per_week == 6
    assert week1_schedule.completed_sessions_this_week == 6
    assert week1_schedule.week_cycle_completed is True
    assert week1_schedule.completed_cycles_total == 1
    assert week1_schedule.next_repeat_date == date(2026, 12, 14)
    # Every training slot Mon..Sat is marked completed this week; Sunday is Rest Day
    assert sum(1 for s in week1_schedule.weekly_schedule if s.completed_this_week) == 6
    assert week1_schedule.weekly_schedule[-1].is_rest_day is True

    # Advance to Monday Dec 14, 2026 (Week 2) -> Schedule automatically repeats fresh!
    monkeypatch.setattr(member_api, "_now", lambda: datetime(2026, 12, 14, 9, 0, tzinfo=UTC))
    monkeypatch.setattr(member_api, "gym_local_today", lambda g: date(2026, 12, 14))
    week2_schedule = member_api.get_member_workout_schedule(db=db, current_user=current_user)
    assert week2_schedule.week_start == date(2026, 12, 14)
    assert week2_schedule.completed_sessions_this_week == 0
    assert week2_schedule.week_cycle_completed is False
    assert week2_schedule.completed_cycles_total == 1  # Prior completed cycle preserved
    assert week2_schedule.today_workout_title == "Push Workout (Chest, Shoulders & Triceps)"

    week2_workouts = member_api.get_member_workouts(db=db, current_user=current_user)
    assert week2_workouts[0].workout_type == "push"
    assert week2_workouts[0].completed_today is False
    assert week2_workouts[0].completed_this_week == 0
    assert week2_workouts[0].completed_workouts == 2  # Completed twice in Week 1


def test_member_can_switch_default_weekly_program_and_trainer_plan_overrides_defaults(monkeypatch):
    wed_now = datetime(2026, 12, 9, 10, 0, tzinfo=UTC)
    monkeypatch.setattr(member_api, "_now", lambda: wed_now)
    monkeypatch.setattr(member_api, "gym_local_today", lambda g: date(2026, 12, 9))

    member = _make_member(plan_name="Basic Monthly", duration_days=30)
    gym = SimpleNamespace(id=member.gym_id, name="PulseFit Studio", timezone="UTC", is_active=True, settings={})
    db = _FakeDb(gym=gym)
    current_user = SimpleNamespace(id=member.user_id, gym_id=member.gym_id)

    monkeypatch.setattr(member_api, "_get_current_member", lambda db, user, lock=False: member)
    monkeypatch.setattr(member_api, "_get_workout_plans", lambda db, m, limit=100: [])

    # Initially defaults to body_part_1x (1x/week)
    initial = member_api.get_member_workout_schedule(db=db, current_user=current_user)
    assert initial.active_program_key == "body_part_1x"
    assert len(initial.available_programs) == 4

    # Member switches to upper_lower_2x (2x/week Upper/Lower + Cardio, Sunday Rest)
    switched = member_api.select_default_workout_program(
        payload=DefaultWorkoutProgramSelect(program_key="upper_lower_2x"),
        db=db,
        current_user=current_user,
    )
    assert switched.active_program_key == "upper_lower_2x"
    assert switched.total_sessions_per_week == 6
    assert switched.today_workout_title == "Cardio & Conditioning Workout"  # Wednesday!
    assert member.extra_data["default_workout_program"] == "upper_lower_2x"

    # Resetting to None falls back to auto-recommended program
    reset = member_api.select_default_workout_program(
        payload=DefaultWorkoutProgramSelect(program_key=None),
        db=db,
        current_user=current_user,
    )
    assert reset.active_program_key == "body_part_1x"
    assert "default_workout_program" not in member.extra_data

    # Now a trainer assigns a custom WorkoutPlan -> overrides defaults immediately!
    trainer_plan = SimpleNamespace(
        id=uuid4(),
        gym_id=member.gym_id,
        gym_name="PulseFit Studio",
        member_id=member.id,
        member_name=member.member_name,
        trainer_id=uuid4(),
        trainer_name="Coach Vikram",
        title="Custom Hypertrophy Plan",
        goal="Strength",
        level="Advanced",
        starts_at=date(2026, 12, 1),
        ends_at=date(2026, 12, 31),
        sessions=[{"name": "Barbell Squat", "sets": 5, "reps": "5"}],
    )
    monkeypatch.setattr(member_api, "_get_workout_plans", lambda db, m, limit=100: [trainer_plan])

    trainer_workouts = member_api.get_member_workouts(db=db, current_user=current_user)
    assert len(trainer_workouts) == 1
    assert trainer_workouts[0].workout_plan_name == "Custom Hypertrophy Plan"
    assert trainer_workouts[0].is_default_plan is False
    assert trainer_workouts[0].workout_source == "trainer"

    trainer_schedule = member_api.get_member_workout_schedule(db=db, current_user=current_user)
    assert trainer_schedule.source == "trainer"
    assert trainer_schedule.has_trainer_workouts is True
    assert trainer_schedule.available_programs == []

    # Completing an old default UUID once a trainer plan exists must 404 (cannot bypass trainer plan)
    stale_default_id = default_workout_uuid(member.id, "body_part_1x", "back")
    with pytest.raises(HTTPException) as exc_info:
        member_api.complete_member_workout(
            plan_id=stale_default_id,
            payload=MemberWorkoutComplete(),
            db=db,
            current_user=current_user,
        )
    assert exc_info.value.status_code == 404


def test_gym_owner_default_catalog_returns_all_12_workouts_and_4_weekly_programs():
    owner = SimpleNamespace(id=uuid4(), gym_id=uuid4(), role=RoleName.GYM_OWNER.value, permissions=[])
    catalog = workout_plans_api.get_default_workout_catalog(current_user=owner)
    assert len(catalog.workouts) == 12
    assert len(catalog.programs) == 4
    assert catalog.weekdays == list(WEEKDAYS_ORDERED)
    titles = {w.title for w in catalog.workouts}
    assert "Back Workout" in titles
    assert "Chest Workout" in titles
    assert "Legs & Glutes Workout" in titles
    assert "Shoulders Workout" in titles
    assert "Arms Workout (Biceps & Triceps)" in titles
    assert "Core & Abs Workout" in titles
    assert "Cardio & Conditioning Workout" in titles
    assert "Full Body Foundation Workout" in titles

    # Members without MANAGE_WORKOUTS are denied access to the staff catalog endpoint
    member_user = SimpleNamespace(id=uuid4(), gym_id=uuid4(), role=RoleName.MEMBER.value, permissions=[])
    with pytest.raises(HTTPException) as exc_info:
        workout_plans_api.get_default_workout_catalog(current_user=member_user)
    assert exc_info.value.status_code == 403


def test_day_wise_assignment_merges_assigned_days_with_default_workouts_for_unassigned_days(monkeypatch):
    # Tuesday Dec 8, 2026
    tue_now = datetime(2026, 12, 8, 10, 0, tzinfo=UTC)
    monkeypatch.setattr(member_api, "_now", lambda: tue_now)
    monkeypatch.setattr(member_api, "gym_local_today", lambda g: date(2026, 12, 8))
    monkeypatch.setattr(workout_plans_api, "gym_local_today", lambda g: date(2026, 12, 8))

    member = _make_member(plan_name="Monthly Standard", duration_days=30)
    gym = SimpleNamespace(id=member.gym_id, name="PulseFit Studio", timezone="UTC", is_active=True, settings={})
    owner_user = SimpleNamespace(id=uuid4(), gym_id=member.gym_id, role=RoleName.GYM_OWNER.value, permissions=[])
    member_user = SimpleNamespace(id=member.user_id, gym_id=member.gym_id, role=RoleName.MEMBER.value)

    created_plans: list[SimpleNamespace] = []

    class _OwnerDb:
        def __init__(self):
            self.commits = 0

        def scalar(self, statement):
            stmt = str(statement)
            if "FROM gyms" in stmt:
                return gym
            if "FROM members" in stmt:
                if "members.gym_id !=" in stmt:
                    return None
                return member
            if "FROM workout_plans" in stmt:
                return None
            return None

        def scalars(self, statement):
            class _Res:
                def __init__(self, items):
                    self._items = items

                def all(self):
                    return self._items

            return _Res(list(created_plans))

        def add(self, obj):
            if getattr(obj, "id", None) is None:
                obj.id = uuid4()
            created_plans.append(obj)

        def commit(self):
            self.commits += 1

        def refresh(self, obj):
            return obj

    db = _OwnerDb()

    # 1. Gym Owner assigns ONLY Monday with a custom Back Workout
    assigned_mon = workout_plans_api.assign_day_wise_workout(
        payload=DayWiseWorkoutAssignCreate(
            member_id=member.id,
            workout_key="back",
            days=["Monday"],
            title="Owner Monday Back Focus",
        ),
        db=db,
        gym_id=member.gym_id,
        current_user=owner_user,
    )
    assert assigned_mon.title == "Owner Monday Back Focus"
    assert assigned_mon.sessions[0]["day"] == "Monday"
    assert len(created_plans) == 1

    # 2. Gym Owner inspects Member's Mon-Sun Weekly Schedule -> Monday=trainer, Tue..Sat=default, Sun=rest!
    owner_schedule = workout_plans_api.get_member_weekly_workout_schedule_for_staff(
        member_id=member.id,
        db=db,
        gym_id=member.gym_id,
        current_user=owner_user,
    )
    assert owner_schedule.source == "hybrid"
    assert owner_schedule.has_trainer_workouts is True
    by_day = {slot.day: slot for slot in owner_schedule.weekly_schedule}
    assert by_day["Monday"].source == "trainer"
    assert by_day["Monday"].workout_title == "Owner Monday Back Focus"
    assert by_day["Tuesday"].source == "default"
    assert by_day["Tuesday"].workout_title == "Back Workout"
    assert by_day["Wednesday"].source == "default"
    assert by_day["Wednesday"].workout_title == "Legs & Glutes Workout"
    assert by_day["Thursday"].source == "default"
    assert by_day["Friday"].source == "default"
    assert by_day["Saturday"].source == "default"
    assert by_day["Sunday"].source == "rest"
    assert by_day["Sunday"].is_rest_day is True

    # 3. Member loads /member/workouts on Tuesday -> sees Tuesday's Default Back Workout FIRST + Monday's Assigned Plan + Wed..Sat Defaults!
    monkeypatch.setattr(member_api, "_get_current_member", lambda d, u, lock=False: member)
    monkeypatch.setattr(member_api, "_get_workout_plans", lambda d, m, limit=100: list(created_plans))

    member_workouts = member_api.get_member_workouts(db=db, current_user=member_user)
    assert member_workouts[0].workout_plan_name == "Back Workout"
    assert member_workouts[0].is_default_plan is True
    assert member_workouts[0].is_assigned_today is True
    assert member_workouts[0].scheduled_days == ["Tuesday"]

    assigned_item = next(w for w in member_workouts if not w.is_default_plan)
    assert assigned_item.workout_plan_name == "Owner Monday Back Focus"
    assert assigned_item.scheduled_days == ["Monday"]
    assert assigned_item.is_assigned_today is False
    # Monday's default Chest Workout is NOT duplicated because owner assigned Monday!
    assert not any(w.is_default_plan and w.workout_type == "chest" for w in member_workouts)

    # 4. Member CAN complete Tuesday's fallback default workout even in hybrid mode!
    tue_default_id = default_workout_uuid(member.id, "body_part_1x", "back")
    completed_tue = member_api.complete_member_workout(
        plan_id=tue_default_id,
        payload=MemberWorkoutComplete(duration_minutes=48),
        db=db,
        current_user=member_user,
    )
    assert completed_tue.completed_today is True
    assert completed_tue.is_default_plan is True

    # 5. Monday's overridden default Chest Workout UUID is rejected with 404 (owner assigned Monday!)
    overridden_mon_default_id = default_workout_uuid(member.id, "body_part_1x", "chest")
    with pytest.raises(HTTPException) as exc_info:
        member_api.complete_member_workout(
            plan_id=overridden_mon_default_id,
            payload=MemberWorkoutComplete(),
            db=db,
            current_user=member_user,
        )
    assert exc_info.value.status_code == 404


def test_hybrid_partial_overlap_with_2x_week_program_keeps_uncovered_repeat_day_only():
    # Pro member on ppl_2x: Push = Mon & Thu, Pull = Tue & Fri, Legs = Wed & Sat
    member = _make_member(plan_name="Elite Annual", duration_days=365)
    gym = SimpleNamespace(id=member.gym_id, name="PulseFit Studio", timezone="UTC")
    mon_trainer_plan = SimpleNamespace(
        id=uuid4(),
        gym_id=member.gym_id,
        gym_name="PulseFit Studio",
        member_id=member.id,
        member_name=member.member_name,
        trainer_id=uuid4(),
        trainer_name="Coach Rohit",
        title="Custom Monday Chest & Triceps",
        goal="Strength",
        level="Advanced",
        starts_at=None,
        ends_at=None,
        sessions=[{"day": "Monday", "days": ["Monday"], "title": "Custom Monday", "exercises": [{"name": "Bench Press"}]}],
    )
    overview = build_weekly_schedule_overview(
        member=member,
        gym=gym,
        trainer_plans=[mon_trainer_plan],
        today=date(2026, 12, 7),  # Monday
        tz=UTC,
    )
    assert overview["source"] == "hybrid"
    by_day = {slot["day"]: slot for slot in overview["weekly_schedule"]}
    assert by_day["Monday"]["source"] == "trainer"
    assert by_day["Monday"]["workout_title"] == "Custom Monday Chest & Triceps"
    # Thursday STILL gets default Push Workout (the uncovered 2nd Push day!), with NO collision on Monday
    assert by_day["Thursday"]["source"] == "default"
    assert by_day["Thursday"]["workout_key"] == "push"
    assert by_day["Thursday"]["weekly_frequency"] == 1


def test_gym_owner_can_assign_full_weekly_program_and_cross_tenant_member_is_rejected():
    member = _make_member(plan_name="Basic Monthly", duration_days=30)
    owner = SimpleNamespace(id=uuid4(), gym_id=member.gym_id, role=RoleName.GYM_OWNER.value, permissions=[])
    created: list[SimpleNamespace] = []

    class _ProgramDb:
        def scalar(self, statement):
            stmt = str(statement)
            if "members.gym_id !=" in stmt:
                return None
            if "FROM members" in stmt:
                return member
            return None

        def add(self, obj):
            if getattr(obj, "id", None) is None:
                obj.id = uuid4()
            created.append(obj)

        def commit(self):
            pass

        def refresh(self, obj):
            return obj

    plans = workout_plans_api.assign_weekly_program_to_member(
        payload=WeeklyProgramAssignCreate(member_id=member.id, program_key="ppl_2x"),
        db=_ProgramDb(),
        gym_id=member.gym_id,
        current_user=owner,
    )
    assert len(plans) == 3  # Push (Mon, Thu), Pull (Tue, Fri), Legs (Wed, Sat)
    assert plans[0].sessions[0]["day"] == "Monday, Thursday"
    assert plans[1].sessions[0]["day"] == "Tuesday, Friday"
    assert plans[2].sessions[0]["day"] == "Wednesday, Saturday"

    # Cross-tenant member returns 403
    class _OtherTenantDb:
        def scalar(self, statement):
            if "members.gym_id !=" in str(statement):
                return uuid4()
            return None

    with pytest.raises(HTTPException) as exc_info:
        workout_plans_api.assign_day_wise_workout(
            payload=DayWiseWorkoutAssignCreate(member_id=uuid4(), workout_key="back", days=["Tuesday"]),
            db=_OtherTenantDb(),
            gym_id=member.gym_id,
            current_user=owner,
        )
    assert exc_info.value.status_code == 403


def test_member_next_days_workouts_strictly_bounded_by_subscription_validity(monkeypatch):
    # Today is Wednesday Dec 9, 2026; subscription valid Dec 1 -> Dec 18, 2026 (10 valid days left)
    wed_now = datetime(2026, 12, 9, 9, 0, tzinfo=UTC)
    monkeypatch.setattr(member_api, "_now", lambda: wed_now)
    monkeypatch.setattr(member_api, "gym_local_today", lambda g: date(2026, 12, 9))

    member = _make_member(plan_name="Basic Monthly", duration_days=30)
    member.membership_starts_at = date(2026, 12, 1)
    member.membership_ends_at = date(2026, 12, 18)
    gym = SimpleNamespace(id=member.gym_id, name="PulseFit Studio", timezone="UTC", is_active=True, settings={})
    db = _FakeDb(gym=gym)
    current_user = SimpleNamespace(id=member.user_id, gym_id=member.gym_id)

    monkeypatch.setattr(member_api, "_get_current_member", lambda d, u, lock=False: member)
    monkeypatch.setattr(member_api, "_get_workout_plans", lambda d, m, limit=100: [])

    sched = member_api.get_member_workout_schedule(db=db, current_user=current_user)
    assert sched.subscription_start_date == date(2026, 12, 1)
    assert sched.subscription_end_date == date(2026, 12, 18)
    assert sched.subscription_status == "active"
    assert sched.subscription_days_remaining == 10
    assert sched.max_week_offset == 1  # This week (Dec 7-13) and Next week (Dec 14-20)
    assert sched.upcoming_days_total == 10
    assert len(sched.upcoming_days) == 10
    assert sched.upcoming_days[0].workout_date == date(2026, 12, 9)
    assert sched.upcoming_days[0].relative_label == "Today"
    assert sched.upcoming_days[0].source == "default"
    assert sched.upcoming_days[1].workout_date == date(2026, 12, 10)
    assert sched.upcoming_days[1].relative_label == "Tomorrow"
    assert sched.upcoming_days[-1].workout_date == date(2026, 12, 18)
    # Zero days returned past subscription_end_date (Dec 19+)
    assert all(slot.workout_date <= date(2026, 12, 18) for slot in sched.upcoming_days)

    # Next week (week_offset=1: Dec 14..Dec 20) -> Mon-Fri valid defaults, Sat-Sun subscription ended!
    next_wk = member_api.get_member_workout_schedule(week_offset=1, db=db, current_user=current_user)
    assert next_wk.week_start == date(2026, 12, 14)
    assert next_wk.week_end == date(2026, 12, 20)
    by_day = {s.day: s for s in next_wk.weekly_schedule}
    assert by_day["Monday"].is_subscription_valid is True
    assert by_day["Monday"].source == "default"
    assert by_day["Friday"].is_subscription_valid is True
    assert by_day["Friday"].workout_date == date(2026, 12, 18)
    assert by_day["Friday"].source == "default"
    assert by_day["Saturday"].is_subscription_valid is False
    assert by_day["Saturday"].source == "expired"
    assert by_day["Sunday"].is_subscription_valid is False
    assert by_day["Sunday"].source == "expired"

    # Expired subscription (ended Dec 5) -> 0 upcoming days, 0 default workouts
    member.membership_ends_at = date(2026, 12, 5)
    expired_sched = member_api.get_member_workout_schedule(db=db, current_user=current_user)
    assert expired_sched.subscription_status == "expired"
    assert expired_sched.subscription_days_remaining == 0
    assert expired_sched.upcoming_days == []
    expired_workouts = member_api.get_member_workouts(db=db, current_user=current_user)
    assert expired_workouts == []


def test_trainer_date_specific_assignment_overrides_only_those_dates_while_other_days_keep_defaults(monkeypatch):
    wed_now = datetime(2026, 12, 9, 10, 0, tzinfo=UTC)
    monkeypatch.setattr(member_api, "_now", lambda: wed_now)
    monkeypatch.setattr(member_api, "gym_local_today", lambda g: date(2026, 12, 9))
    monkeypatch.setattr(workout_plans_api, "gym_local_today", lambda g: date(2026, 12, 9))

    member = _make_member(plan_name="Monthly Standard", duration_days=30)
    member.membership_starts_at = date(2026, 12, 1)
    member.membership_ends_at = date(2026, 12, 31)
    gym = SimpleNamespace(id=member.gym_id, name="PulseFit Studio", timezone="UTC", is_active=True, settings={})
    owner_user = SimpleNamespace(id=uuid4(), gym_id=member.gym_id, role=RoleName.GYM_OWNER.value, permissions=[])
    member_user = SimpleNamespace(id=member.user_id, gym_id=member.gym_id, role=RoleName.MEMBER.value)

    created_plans: list[SimpleNamespace] = []

    class _DateDb:
        def scalar(self, statement):
            stmt = str(statement)
            if "FROM gyms" in stmt:
                return gym
            if "members.gym_id !=" in stmt:
                return None
            if "FROM members" in stmt:
                return member
            return None

        def scalars(self, statement):
            return SimpleNamespace(all=lambda: list(created_plans))

        def add(self, obj):
            if getattr(obj, "id", None) is None:
                obj.id = uuid4()
            created_plans.append(obj)

        def commit(self):
            pass

        def refresh(self, obj):
            return obj

    db = _DateDb()

    # Trainer assigns Back Workout specifically for Friday Dec 11 ONLY
    assigned_fri = workout_plans_api.assign_day_wise_workout(
        payload=DayWiseWorkoutAssignCreate(
            member_id=member.id,
            workout_key="back",
            specific_dates=[date(2026, 12, 11)],
            title="Trainer Dec 11 Back Session",
        ),
        db=db,
        gym_id=member.gym_id,
        current_user=owner_user,
    )
    assert assigned_fri.starts_at == date(2026, 12, 11)
    assert assigned_fri.ends_at == date(2026, 12, 11)
    assert assigned_fri.sessions[0]["dates"] == ["2026-12-11"]

    monkeypatch.setattr(member_api, "_get_current_member", lambda d, u, lock=False: member)
    monkeypatch.setattr(member_api, "_get_workout_plans", lambda d, m, limit=100: list(created_plans))

    sched = member_api.get_member_workout_schedule(db=db, current_user=member_user)
    by_iso = {slot.workout_date.isoformat(): slot for slot in sched.upcoming_days}

    # Fri Dec 11 shows Trainer workout (date-scoped); all surrounding days + NEXT Fri Dec 18 show Default workouts!
    assert by_iso["2026-12-09"].source == "default"
    assert by_iso["2026-12-10"].source == "default"
    assert by_iso["2026-12-11"].source == "trainer"
    assert by_iso["2026-12-11"].assignment_scope == "date"
    assert by_iso["2026-12-11"].workout_title == "Trainer Dec 11 Back Session"
    assert by_iso["2026-12-12"].source == "default"
    assert by_iso["2026-12-13"].source == "rest"
    assert by_iso["2026-12-18"].source == "default"
    assert by_iso["2026-12-18"].workout_title == "Arms Workout (Biceps & Triceps)"

    # Also assign a date-specific trainer workout for TODAY (Wed Dec 9) -> no double-counting on Today's Goal!
    workout_plans_api.assign_day_wise_workout(
        payload=DayWiseWorkoutAssignCreate(
            member_id=member.id,
            workout_key="cardio",
            specific_dates=[date(2026, 12, 9)],
            title="Trainer Dec 9 Conditioning",
        ),
        db=db,
        gym_id=member.gym_id,
        current_user=owner_user,
    )
    workouts_today = member_api.get_member_workouts(db=db, current_user=member_user)
    assigned_today_list = [w for w in workouts_today if w.is_assigned_today]
    assert len(assigned_today_list) == 1
    assert assigned_today_list[0].workout_plan_name == "Trainer Dec 9 Conditioning"
    # Default Legs is still present for Wed Dec 16/23/30, with 0 today duration on Dec 9!
    default_legs = next(w for w in workouts_today if w.is_default_plan and w.workout_type == "legs")
    assert default_legs.is_assigned_today is False
    assert default_legs.today_duration_minutes == 0


def test_trainer_week_scoped_assignment_overrides_only_assigned_week_and_priority_rules():
    member = _make_member(plan_name="Monthly Standard", duration_days=30)
    member.membership_starts_at = date(2026, 12, 1)
    member.membership_ends_at = date(2026, 12, 31)
    gym = SimpleNamespace(id=member.gym_id, name="PulseFit Studio", timezone="UTC")

    # Trainer assigns Push Workout ONLY for Next Week (Dec 14 - Dec 20) on Monday & Thursday
    next_week_plan = SimpleNamespace(
        id=uuid4(),
        gym_id=member.gym_id,
        gym_name="PulseFit Studio",
        member_id=member.id,
        member_name=member.member_name,
        trainer_id=uuid4(),
        trainer_name="Coach Meera",
        title="Week 2 Push Special",
        goal="Strength",
        level="Intermediate",
        starts_at=date(2026, 12, 14),
        ends_at=date(2026, 12, 20),
        sessions=[{"day": "Monday, Thursday", "days": ["Monday", "Thursday"], "exercises": [{"name": "Bench Press"}]}],
    )
    # Plus a specific-date override on Mon Dec 14 -> should beat the week plan on Dec 14!
    dec14_override = SimpleNamespace(
        id=uuid4(),
        gym_id=member.gym_id,
        gym_name="PulseFit Studio",
        member_id=member.id,
        member_name=member.member_name,
        trainer_id=uuid4(),
        trainer_name="Coach Meera",
        title="Dec 14 Assessment Session",
        goal="Mobility",
        level="All Levels",
        starts_at=date(2026, 12, 14),
        ends_at=date(2026, 12, 14),
        sessions=[{"date": "2026-12-14", "dates": ["2026-12-14"], "exercises": [{"name": "Plank"}]}],
    )

    # Evaluate from Wed Dec 9 across This Week (0), Next Week (1), and Week 3 (2)
    wk0 = build_weekly_schedule_overview(
        member=member,
        gym=gym,
        trainer_plans=[next_week_plan, dec14_override],
        today=date(2026, 12, 9),
        tz=UTC,
        week_offset=0,
    )
    wk1 = build_weekly_schedule_overview(
        member=member,
        gym=gym,
        trainer_plans=[next_week_plan, dec14_override],
        today=date(2026, 12, 9),
        tz=UTC,
        week_offset=1,
    )
    wk2 = build_weekly_schedule_overview(
        member=member,
        gym=gym,
        trainer_plans=[next_week_plan, dec14_override],
        today=date(2026, 12, 9),
        tz=UTC,
        week_offset=2,
    )

    # This week (Dec 7-13): all default
    assert wk0["source"] == "default"
    assert wk0["upcoming_trainer_days"] == 2  # Mon Dec 14 & Thu Dec 17

    # Next week (Dec 14-20): Mon Dec 14 = date override, Thu Dec 17 = week plan, Tue/Wed/Fri/Sat = Default!
    wk1_by_day = {s["day"]: s for s in wk1["weekly_schedule"]}
    assert wk1["source"] == "hybrid"
    assert wk1_by_day["Monday"]["source"] == "trainer"
    assert wk1_by_day["Monday"]["assignment_scope"] == "date"
    assert wk1_by_day["Monday"]["workout_title"] == "Dec 14 Assessment Session"
    assert wk1_by_day["Thursday"]["source"] == "trainer"
    assert wk1_by_day["Thursday"]["assignment_scope"] == "week"
    assert wk1_by_day["Thursday"]["workout_title"] == "Week 2 Push Special"
    assert wk1_by_day["Tuesday"]["source"] == "default"
    assert wk1_by_day["Wednesday"]["source"] == "default"
    assert wk1_by_day["Friday"]["source"] == "default"
    assert wk1_by_day["Saturday"]["source"] == "default"

    # Week 3 (Dec 21-27): trainer week ended Dec 20 -> Mon Dec 21 & Thu Dec 24 revert to Default!
    wk2_by_day = {s["day"]: s for s in wk2["weekly_schedule"]}
    assert wk2["source"] == "default"
    assert wk2_by_day["Monday"]["source"] == "default"
    assert wk2_by_day["Thursday"]["source"] == "default"


def test_day_wise_validation_rejects_empty_targets_and_inverted_date_range():
    from pydantic import ValidationError

    with pytest.raises(ValidationError):
        DayWiseWorkoutAssignCreate(member_id=uuid4(), workout_key="back", days=[], specific_dates=[])

    with pytest.raises(ValidationError):
        DayWiseWorkoutAssignCreate(
            member_id=uuid4(),
            workout_key="back",
            days=["Monday"],
            starts_at=date(2026, 12, 20),
            ends_at=date(2026, 12, 14),
        )

    with pytest.raises(ValidationError):
        WeeklyProgramAssignCreate(
            member_id=uuid4(),
            program_key="ppl_2x",
            starts_at=date(2026, 12, 20),
            ends_at=date(2026, 12, 14),
        )


def test_rest_and_recovery_day_is_strictly_sunday_only_across_all_default_programs():
    gym = SimpleNamespace(id=uuid4(), name="PulseFit Studio", timezone="UTC")
    for pkey in DEFAULT_WEEKLY_PROGRAMS:
        member = _make_member(plan_name="Monthly Plan", duration_days=30)
        member.gym_id = gym.id
        member.membership_starts_at = date(2026, 12, 1)
        member.membership_ends_at = date(2026, 12, 31)
        member.extra_data["default_workout_program"] = pkey

        overview = build_weekly_schedule_overview(
            member=member,
            gym=gym,
            trainer_plans=[],
            today=date(2026, 12, 10),  # Thursday
            tz=UTC,
        )
        assert overview["total_sessions_per_week"] == 6, f"{pkey} should schedule 6 workouts/week (Mon–Sat)"

        for slot in overview["weekly_schedule"]:
            if slot["day"] == "Sunday":
                assert slot["is_rest_day"] is True
                assert slot["source"] == "rest"
                assert slot["workout_title"] == "Rest & Recovery"
            else:
                assert slot["is_rest_day"] is False, f"{pkey} had unexpected rest day on {slot['day']}"
                assert slot["source"] == "default"
                assert slot["workout_title"] != "Rest & Recovery"

        for day_slot in overview["upcoming_days"]:
            if day_slot["day"] == "Sunday":
                assert day_slot["is_rest_day"] is True
                assert day_slot["source"] == "rest"
            else:
                assert day_slot["is_rest_day"] is False, (
                    f"{pkey} had unexpected upcoming rest day on {day_slot['day']} ({day_slot['workout_date']})"
                )
                assert day_slot["source"] == "default"


def test_member_gender_option_updates_profile_and_switches_workout_images_between_male_and_female(monkeypatch):
    from pydantic import ValidationError
    from app.api.v1 import members as members_api
    from app.schemas.member import MemberCreate, MemberUpdate
    from app.schemas.member_dashboard import MemberProfileUpdate

    wed_now = datetime(2026, 12, 9, 10, 0, tzinfo=UTC)
    monkeypatch.setattr(member_api, "_now", lambda: wed_now)
    monkeypatch.setattr(member_api, "gym_local_today", lambda g: date(2026, 12, 9))

    # 1. Schema normalization & validation for MemberProfileUpdate and Staff MemberCreate/MemberUpdate
    assert MemberProfileUpdate(gender="female").gender == "Female"
    assert MemberProfileUpdate(gender="male").gender == "Male"
    assert MemberCreate(member_code="M-101", first_name="Asha", last_name="Rao", gender="female").gender == "Female"
    assert MemberUpdate(gender="male").gender == "Male"
    with pytest.raises(ValidationError):
        MemberProfileUpdate(gender="robot")
    with pytest.raises(ValidationError):
        MemberUpdate(gender="invalid-value")

    member = _make_member(plan_name="Monthly Standard", duration_days=30, gender="Male")
    member.extra_data["weight"] = 62.0  # Private health key that staff updates must preserve
    gym = SimpleNamespace(id=member.gym_id, name="PulseFit Studio", timezone="UTC", is_active=True, settings={})
    db = _FakeDb(gym=gym)
    current_user = SimpleNamespace(id=member.user_id, gym_id=member.gym_id, profile={}, phone=None, updated_by=None)

    monkeypatch.setattr(member_api, "_get_current_member", lambda d, u, lock=False: member)
    monkeypatch.setattr(member_api, "_get_workout_plans", lambda d, m, limit=100: [])

    # 2. Initially Male -> default workouts use male_image/*.gif
    male_workouts = member_api.get_member_workouts(db=db, current_user=current_user)
    assert male_workouts[0].sessions[0]["exercises"][0]["gender"] == "Male"
    assert male_workouts[0].sessions[0]["exercises"][0]["image"].startswith("male_image/")

    # 3. Member switches gender to Female via PATCH /member/profile -> workouts immediately switch to female_image/*.gif
    updated_profile = member_api.update_member_profile(
        payload=MemberProfileUpdate(gender="Female"),
        db=db,
        current_user=current_user,
    )
    assert updated_profile.gender == "Female"
    assert member.extra_data["gender"] == "Female"

    female_workouts = member_api.get_member_workouts(db=db, current_user=current_user)
    assert female_workouts[0].sessions[0]["exercises"][0]["gender"] == "Female"
    assert female_workouts[0].sessions[0]["exercises"][0]["image"].startswith("female_image/")

    # 4. Trainer-assigned plan initially tagged Male automatically adapts to member's Female gender!
    trainer_plan = SimpleNamespace(
        id=uuid4(),
        gym_id=member.gym_id,
        gym_name="PulseFit Studio",
        member_id=member.id,
        member_name=member.member_name,
        trainer_id=uuid4(),
        trainer_name="Coach Rohit",
        title="Trainer Legs Session",
        goal="Legs Strength",
        level="Intermediate",
        starts_at=date(2026, 12, 1),
        ends_at=date(2026, 12, 31),
        sessions=[
            {
                "day": "Wednesday",
                "days": ["Wednesday"],
                "title": "Trainer Legs Session",
                "exercises": [
                    {
                        "name": "Barbell Squats",
                        "slug": "barbell_squats",
                        "gender": "Male",
                        "image": "male_image/barbell_squats.gif",
                        "sets": 4,
                        "reps": "10",
                    }
                ],
            }
        ],
    )
    monkeypatch.setattr(member_api, "_get_workout_plans", lambda d, m, limit=100: [trainer_plan])
    adapted_workouts = member_api.get_member_workouts(db=db, current_user=current_user)
    trainer_resp = next(w for w in adapted_workouts if not w.is_default_plan)
    assert trainer_resp.sessions[0]["exercises"][0]["gender"] == "Female"
    assert trainer_resp.sessions[0]["exercises"][0]["image"] == "female_image/barbell_squats.gif"
    # Original trainer plan dict was NOT mutated in place
    assert trainer_plan.sessions[0]["exercises"][0]["image"] == "male_image/barbell_squats.gif"

    # 5. Staff PATCH /members/{member_id} updates gender cleanly while preserving member's private weight
    owner_user = SimpleNamespace(id=uuid4(), gym_id=member.gym_id, role=RoleName.GYM_OWNER.value, permissions=[])
    captured_update: dict = {}

    class _FakeRepo:
        def __init__(self, model_cls, session, gym_id):
            pass

        def update(self, target, data, actor_id=None):
            captured_update.update(data)
            for k, v in data.items():
                setattr(target, k, v)
            return target

    monkeypatch.setattr(members_api, "_get_member_for_gym_admin", lambda d, mid, gid: member)
    monkeypatch.setattr(members_api, "TenantRepository", _FakeRepo)
    monkeypatch.setattr(
        members_api,
        "_serialize_member_for_staff",
        lambda m, is_assigned_trainer=False: SimpleNamespace(
            id=m.id,
            gender=m.extra_data.get("gender"),
            extra_data=m.extra_data,
        ),
    )

    staff_updated = members_api.update_member(
        member_id=member.id,
        payload=MemberUpdate(gender="Male"),
        db=db,
        current_user=owner_user,
    )
    assert "gender" not in captured_update  # stored inside extra_data, not read-only property
    assert staff_updated.gender == "Male"
    assert member.extra_data["gender"] == "Male"
    assert member.extra_data["weight"] == 62.0  # private health data preserved!


def test_day_specific_warmup_matches_every_workout_type_with_3_step_formula_and_gender_media(monkeypatch):
    from app.services.workout_warmups import (
        WARMUP_PROFILES,
        build_workout_warmup,
        classify_warmup_profile_key,
    )

    repo_root = Path(__file__).resolve().parents[3]
    male_dir = repo_root / "frontend" / "male_image"
    female_dir = repo_root / "frontend" / "female_image"

    # 1. Every warm-up profile defines 4 targeted drills & verified Male/Female GIFs
    assert set(WARMUP_PROFILES.keys()) == {"upper_body", "lower_body", "cardio", "full_body", "core", "sports"}
    for key, profile in WARMUP_PROFILES.items():
        assert 5 <= profile.duration_minutes <= 10
        assert len(profile.exercises) == 4
        assert sum(ex.duration_seconds for ex in profile.exercises) == profile.duration_minutes * 60
        assert profile.svg_icon.strip()
        for ex in profile.exercises:
            assert ex.duration_seconds >= 60
            assert ex.phase in {"Raise", "Mobilize & Activate", "Rehearse"}
            if male_dir.exists() and female_dir.exists():
                assert (male_dir / f"{ex.slug}.gif").exists(), f"Missing male warm-up GIF for {key}/{ex.slug}"
                assert (female_dir / f"{ex.slug}.gif").exists(), f"Missing female warm-up GIF for {key}/{ex.slug}"

    # 2. Classification matches all workout types cleanly
    assert classify_warmup_profile_key(workout_type="chest") == "upper_body"
    assert classify_warmup_profile_key(workout_type="back") == "upper_body"
    assert classify_warmup_profile_key(workout_type="push") == "upper_body"
    assert classify_warmup_profile_key(workout_type="legs") == "lower_body"
    assert classify_warmup_profile_key(workout_type="cardio") == "cardio"
    assert classify_warmup_profile_key(workout_type="full_body") == "full_body"
    assert classify_warmup_profile_key(workout_type="core") == "core"
    assert classify_warmup_profile_key(title="Cricket & Football Agility Conditioning") == "sports"

    # 3. GET /member/workouts embeds day-specific gender-matched warm-up on every workout
    tue_now = datetime(2026, 12, 8, 10, 0, tzinfo=UTC)
    monkeypatch.setattr(member_api, "_now", lambda: tue_now)
    monkeypatch.setattr(member_api, "gym_local_today", lambda g: date(2026, 12, 8))

    member = _make_member(plan_name="Monthly Standard", duration_days=30, gender="Female")
    gym = SimpleNamespace(id=member.gym_id, name="PulseFit Studio", timezone="UTC", is_active=True, settings={})
    db = _FakeDb(gym=gym)
    current_user = SimpleNamespace(id=member.user_id, gym_id=member.gym_id)

    monkeypatch.setattr(member_api, "_get_current_member", lambda d, u, lock=False: member)
    monkeypatch.setattr(member_api, "_get_workout_plans", lambda d, m, limit=100: [])

    workouts = member_api.get_member_workouts(db=db, current_user=current_user)
    by_type = {w.workout_type: w for w in workouts}

    # Back day -> Upper Body Warm-Up with dynamic first-lift rehearsal & Female GIFs
    back_wu = by_type["back"].warmup
    assert back_wu is not None
    assert back_wu.profile_key == "upper_body"
    assert back_wu.focus_areas == "Shoulders, chest, upper back, elbows"
    assert [s.title for s in back_wu.formula_steps] == ["Raise", "Mobilize & Activate", "Rehearse"]
    assert back_wu.exercises[0].gender == "Female"
    assert back_wu.exercises[0].image.startswith("female_image/")
    assert back_wu.exercises[0].duration_seconds == 120
    assert sum(ex.duration_seconds for ex in back_wu.exercises) == back_wu.duration_minutes * 60
    assert "Lat Pulldown Machine" in back_wu.exercises[-1].name

    # Legs day -> Lower Body Warm-Up
    legs_wu = by_type["legs"].warmup
    assert legs_wu is not None
    assert legs_wu.profile_key == "lower_body"
    assert "Hips, knees, ankles" in legs_wu.focus_areas

    # Core day -> Core & Abs Warm-Up
    core_wu = by_type["core"].warmup
    assert core_wu is not None
    assert core_wu.profile_key == "core"

    # Sports trainer workout -> Sports Warm-Up
    sports_wu = build_workout_warmup(member=member, title="Football & Cricket Conditioning", goal="Sports Agility")
    assert sports_wu["profile_key"] == "sports"
    assert sports_wu["svg_icon"] == "sports_soccer"
