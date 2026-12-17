"""Tests for workout-matched, day-wise & date-wise default meal plans and daily nutrition logging."""
from __future__ import annotations

from datetime import UTC, date, datetime
from types import SimpleNamespace
from uuid import uuid4

from app.api.v1 import diet_plans as diet_plans_api
from app.api.v1 import member as member_api
from app.models.enums import PermissionCode, RoleName
from app.models.plans import DietPlan
from app.schemas.member_dashboard import (
    FoodSplitInput,
    MemberGenerateMealPlanRequest,
    MemberMealComplete,
    MemberNutritionLogUpdate,
    MemberWorkoutComplete,
    NutritionReminderSettingsUpdate,
    ReminderSoundUploadRequest,
)
from app.schemas.plans import GenerateWorkoutDietPlanCreate
from app.services.default_meals import (
    DEFAULT_WORKOUT_MEAL_PLANS,
    WORKOUT_MEAL_KEYS_ORDERED,
    _is_trainer_assigned_diet_plan,
    deactivate_overlapping_pulsefit_plans_for_member,
    default_meal_uuid,
    generate_workout_based_diet_plan,
    resolve_effective_meal_plans_for_date,
    seed_workout_default_meal_templates,
)
from app.services.nutrition_engine import auto_assign_default_diet_plan
from app.tests.test_nutrition_engine import (
    InMemoryNutritionSession,
    _make_gym,
    _make_member,
)


def _make_trainer_workout(
    *,
    gym_id,
    member_id,
    title: str,
    goal: str,
    specific_dates: list[str] | None = None,
    days: list[str] | None = None,
    starts_at: date | None = None,
    ends_at: date | None = None,
):
    sessions = []
    if specific_dates:
        for d in specific_dates:
            sessions.append(
                {
                    "title": title,
                    "date": d,
                    "duration_minutes": 45,
                    "exercises": [{"name": "Intervals", "sets": 4, "reps": "60s"}],
                }
            )
    elif days:
        for day in days:
            sessions.append(
                {
                    "title": title,
                    "day": day,
                    "duration_minutes": 45,
                    "exercises": [{"name": "Compound Lift", "sets": 4, "reps": "10"}],
                }
            )
    else:
        sessions.append(
            {
                "title": title,
                "duration_minutes": 45,
                "exercises": [{"name": "Compound Lift", "sets": 4, "reps": "10"}],
            }
        )

    return SimpleNamespace(
        id=uuid4(),
        gym_id=gym_id,
        gym_name="PulseFit HQ",
        member_id=member_id,
        member_name="Aarav Verma",
        trainer_id=uuid4(),
        trainer_name="Coach Vikram",
        title=title,
        goal=goal,
        level="Intermediate",
        category=goal,
        starts_at=starts_at,
        ends_at=ends_at,
        sessions=sessions,
        is_active=True,
    )


def _make_trainer_diet_plan(
    *,
    gym_id,
    member_id,
    title: str = "Trainer Lean Bulk",
    calories_per_day: int = 2500,
    starts_at: date | None = None,
    ends_at: date | None = None,
    meals: list[dict] | None = None,
) -> DietPlan:
    now = datetime.now(UTC)
    plan = DietPlan(
        id=uuid4(),
        gym_id=gym_id,
        member_id=member_id,
        trainer_id=uuid4(),
        title=title,
        category="Muscle Gain",
        calories_per_day=calories_per_day,
        starts_at=starts_at,
        ends_at=ends_at,
        meals=meals
        or [
            {
                "food_name": "Grilled Chicken & Rice",
                "meal_type": "Lunch",
                "calories": 750,
                "protein_g": 62,
                "carbs_g": 82,
                "fat_g": 16,
            }
        ],
        created_at=now,
        updated_at=now,
        is_active=True,
    )
    return plan


def test_default_meal_plan_matches_daily_workout_and_rotates_date_wise(monkeypatch):
    gym = _make_gym("Asia/Kolkata")
    member = _make_member(
        gym_id=gym.id,
        extra_data={"weight": 80, "height": 180, "age": 30, "gender": "Male"},
    )
    db = InMemoryNutritionSession(gym=gym)
    current_user = SimpleNamespace(id=member.user_id, gym_id=gym.id, role=RoleName.MEMBER.value)
    monkeypatch.setattr(member_api, "_get_current_member", lambda _db, _u, lock=False: member)
    monkeypatch.setattr(member_api, "_get_meal_plans", lambda _db, _m, limit=100: list(db.diet_plans))
    monkeypatch.setattr(member_api, "_get_workout_plans", lambda _db, _m, limit=100: list(db.workout_plans))

    # Monday Dec 7, 2026 -> default body_part_1x Chest Workout (strength_heavy)
    mon = date(2026, 12, 7)
    mon_summary = member_api.get_member_nutrition_day(target_date=mon, db=db, current_user=current_user)
    assert mon_summary.is_default_plan is True
    assert mon_summary.meal_source == "default"
    assert mon_summary.matched_workout_source == "default"
    assert "Chest" in mon_summary.matched_workout_title
    assert mon_summary.matched_workout_profile == "strength_heavy"
    assert mon_summary.water_logged_ml == 0  # NO hardcoded 2250ml!
    assert mon_summary.food_logged_kcal == 0  # NO hardcoded 1850 kcal!
    assert mon_summary.water_target_ml == 3500
    assert mon_summary.plans[0].meal_plan_uuid == default_meal_uuid(member.id, mon)
    assert mon_summary.plans[0].is_default_plan is True
    assert len(mon_summary.weekly_schedule) == 7
    # Every default meal must carry same-kcal alternatives so members still hit daily kcal
    for meal_item in mon_summary.plans[0].meals:
        alts = meal_item.get("alternatives")
        assert isinstance(alts, list) and len(alts) >= 2
        for alt in alts:
            assert alt["calories"] == meal_item["calories"]
            assert alt["food_name"] and alt["food_name"] != meal_item["food_name"]

    # Sunday Dec 13, 2026 -> Rest & Active Recovery day (lower carbs, 2750ml water)
    sun = date(2026, 12, 13)
    sun_summary = member_api.get_member_nutrition_day(target_date=sun, db=db, current_user=current_user)
    assert sun_summary.is_default_plan is True
    assert sun_summary.is_rest_day is True
    assert sun_summary.matched_workout_profile == "rest"
    assert sun_summary.water_target_ml == 2750
    assert sun_summary.base_target_kcal < mon_summary.base_target_kcal
    assert sun_summary.plans[0].meal_plan_uuid != mon_summary.plans[0].meal_plan_uuid

    # Trainer assigns a Cardio workout specifically on Tuesday Dec 8, 2026 (still NO trainer meal plan)
    tue = date(2026, 12, 8)
    db.workout_plans.append(
        _make_trainer_workout(
            gym_id=gym.id,
            member_id=member.id,
            title="Trainer HIIT Cardio Blast",
            goal="Fat Loss & Endurance",
            specific_dates=[tue.isoformat()],
        )
    )
    tue_summary = member_api.get_member_nutrition_day(target_date=tue, db=db, current_user=current_user)
    assert tue_summary.is_default_plan is True
    assert tue_summary.matched_workout_source == "trainer"
    assert tue_summary.matched_workout_title == "Trainer HIIT Cardio Blast"
    assert tue_summary.matched_workout_profile == "cardio_conditioning"
    assert "Trainer HIIT Cardio Blast" in tue_summary.plans[0].meal_plan_name


def test_trainer_assigned_meal_plan_overrides_default_date_wise(monkeypatch):
    gym = _make_gym("Asia/Kolkata")
    member = _make_member(
        gym_id=gym.id,
        extra_data={"weight": 76, "height": 176, "age": 28, "gender": "Male"},
    )
    db = InMemoryNutritionSession(gym=gym)
    current_user = SimpleNamespace(id=member.user_id, gym_id=gym.id, role=RoleName.MEMBER.value)
    monkeypatch.setattr(member_api, "_get_current_member", lambda _db, _u, lock=False: member)
    monkeypatch.setattr(member_api, "_get_meal_plans", lambda _db, _m, limit=100: list(db.diet_plans))
    monkeypatch.setattr(member_api, "_get_workout_plans", lambda _db, _m, limit=100: list(db.workout_plans))

    # Trainer assigns a meal plan strictly for Dec 7 - Dec 9, 2026
    trainer_diet = _make_trainer_diet_plan(
        gym_id=gym.id,
        member_id=member.id,
        title="Coach Vikram Contest Cut",
        calories_per_day=2150,
        starts_at=date(2026, 12, 7),
        ends_at=date(2026, 12, 9),
    )
    db.add(trainer_diet)

    # Dec 8 is inside trainer's date range -> Trainer plan takes priority (NO default plan injected)
    dec8 = member_api.get_member_nutrition_day(target_date=date(2026, 12, 8), db=db, current_user=current_user)
    assert dec8.meal_source == "trainer"
    assert dec8.is_default_plan is False
    assert len(dec8.plans) == 1
    assert dec8.plans[0].meal_plan_name == "Coach Vikram Contest Cut"
    assert dec8.plans[0].meal_source == "trainer"

    # Dec 10 is AFTER trainer's end date -> PulseFit default workout-matched meal plan automatically shows!
    dec10 = member_api.get_member_nutrition_day(target_date=date(2026, 12, 10), db=db, current_user=current_user)
    assert dec10.meal_source == "default"
    assert dec10.is_default_plan is True
    assert dec10.plans[0].is_default_plan is True


def test_water_calorie_logging_completion_reset_and_workout_boost(monkeypatch):
    gym = _make_gym("Asia/Kolkata")
    member = _make_member(
        gym_id=gym.id,
        extra_data={"weight": 80, "height": 180, "age": 30, "gender": "Male"},
    )
    db = InMemoryNutritionSession(gym=gym)
    current_user = SimpleNamespace(id=member.user_id, gym_id=gym.id, role=RoleName.MEMBER.value)
    monkeypatch.setattr(member_api, "_get_current_member", lambda _db, _u, lock=False: member)
    monkeypatch.setattr(member_api, "_get_meal_plans", lambda _db, _m, limit=100: list(db.diet_plans))
    monkeypatch.setattr(member_api, "_get_workout_plans", lambda _db, _m, limit=100: list(db.workout_plans))

    today = date(2026, 12, 10)
    tomorrow = date(2026, 12, 11)
    monkeypatch.setattr(member_api, "gym_local_today", lambda _g: today)
    monkeypatch.setattr(member_api, "_now", lambda: datetime(2026, 12, 10, 6, 0, tzinfo=UTC))

    # 1. Start at 0 ml water and 0 kcal food logged
    initial = member_api.get_member_nutrition_day(target_date=today, db=db, current_user=current_user)
    assert initial.water_logged_ml == 0
    assert initial.food_logged_kcal == 0
    base_target = initial.base_target_kcal
    default_plan_id = initial.plans[0].meal_plan_uuid

    # 2. Log +500ml water and +200 kcal food -> persisted cleanly on today only
    after_log = member_api.log_member_nutrition(
        payload=MemberNutritionLogUpdate(target_date=today, water_delta_ml=500, calories_delta_kcal=200),
        db=db,
        current_user=current_user,
    )
    assert after_log.water_logged_ml == 500
    assert after_log.food_logged_kcal == 200
    assert after_log.logged_protein_g > 0

    # Re-reading today confirms persistence; reading tomorrow stays cleanly at 0
    reloaded = member_api.get_member_nutrition_day(target_date=today, db=db, current_user=current_user)
    assert reloaded.water_logged_ml == 500
    assert reloaded.food_logged_kcal == 200
    next_day = member_api.get_member_nutrition_day(target_date=tomorrow, db=db, current_user=current_user)
    assert next_day.water_logged_ml == 0
    assert next_day.food_logged_kcal == 0

    # 3. Complete today's workout (+450 kcal burned) -> increases today's calorie & water allowance dynamically!
    workout = _make_trainer_workout(
        gym_id=gym.id,
        member_id=member.id,
        title="Push Hypertrophy",
        goal="Muscle Gain",
        specific_dates=[today.isoformat()],
    )
    db.workout_plans.append(workout)
    member_api.complete_member_workout(
        plan_id=workout.id,
        payload=MemberWorkoutComplete(duration_minutes=45, calories_burned=450),
        db=db,
        current_user=current_user,
    )
    post_workout = member_api.get_member_nutrition_day(target_date=today, db=db, current_user=current_user)
    assert post_workout.active_burn_kcal == 450
    assert post_workout.total_target_kcal == post_workout.base_target_kcal + 450
    assert post_workout.water_target_ml >= 4000

    # 4. Complete today's PulseFit default meal plan -> marked completed for today, NOT completed for tomorrow!
    completed = member_api.complete_member_meal(
        plan_id=default_plan_id,
        payload=MemberMealComplete(water_ml=1250, target_date=today),
        db=db,
        current_user=current_user,
    )
    assert completed.completion_status == "completed"
    assert completed.water_intake_ml == 1250

    after_complete = member_api.get_member_nutrition_day(target_date=today, db=db, current_user=current_user)
    assert after_complete.plans[0].completion_status == "completed"
    assert after_complete.food_logged_kcal > 200
    assert after_complete.water_logged_ml == 1250

    # Tomorrow is still not_started (date-wise reset verified!)
    tomorrow_plans = member_api.get_member_meals(target_date=tomorrow, db=db, current_user=current_user)
    assert tomorrow_plans[0].completion_status == "not_started"
    assert base_target > 0


def test_all_13_workout_default_meal_plans_catalog_and_generation(monkeypatch):
    assert len(WORKOUT_MEAL_KEYS_ORDERED) == 13
    for key in WORKOUT_MEAL_KEYS_ORDERED:
        tpl = DEFAULT_WORKOUT_MEAL_PLANS[key]
        total_pct = tpl.macro_split["protein_pct"] + tpl.macro_split["carbs_pct"] + tpl.macro_split["fat_pct"]
        assert abs(total_pct - 100.0) < 0.01, f"{key} macro split must equal 100%"
        assert len(tpl.meals) == 5, f"{key} should define 5 structured meals"
        assert tpl.pre_workout_tip and tpl.post_workout_tip and tpl.hydration_tip

    gym = _make_gym("Asia/Kolkata")
    member = _make_member(
        gym_id=gym.id,
        extra_data={"weight": 82, "height": 180, "age": 29, "gender": "Male"},
    )
    db = InMemoryNutritionSession(gym=gym)
    seeded = seed_workout_default_meal_templates(db, gym.id)
    assert len(seeded) == 13

    member_user = SimpleNamespace(id=member.user_id, gym_id=gym.id, role=RoleName.MEMBER.value)
    owner_user = SimpleNamespace(
        id=uuid4(),
        gym_id=gym.id,
        role=RoleName.GYM_OWNER.value,
        permission_overrides=[SimpleNamespace(permission=PermissionCode.MANAGE_DIET_PLANS.value, allowed=True)],
    )
    monkeypatch.setattr(member_api, "_get_current_member", lambda _db, _u, lock=False: member)
    monkeypatch.setattr(member_api, "_get_meal_plans", lambda _db, _m, limit=100: list(db.diet_plans))
    monkeypatch.setattr(member_api, "_get_workout_plans", lambda _db, _m, limit=100: list(db.workout_plans))

    # 1. Member personalized default catalog returns all 13 workout-based meal plans
    catalog = member_api.get_member_default_meal_catalog(target_date=date(2026, 12, 10), db=db, current_user=member_user)
    assert len(catalog.workout_meal_plans) == 13
    legs_tpl = next(item for item in catalog.workout_meal_plans if item.workout_key == "legs")
    rest_tpl = next(item for item in catalog.workout_meal_plans if item.workout_key == "rest")
    assert legs_tpl.calories_per_day > rest_tpl.calories_per_day
    assert legs_tpl.water_target_ml == 4000
    for meal_item in legs_tpl.meals:
        assert len(meal_item.get("alternatives", [])) >= 2
        assert all(alt["calories"] == meal_item["calories"] for alt in meal_item["alternatives"])

    # 2. Member generates a personal meal plan from Leg Day workout
    gen_member = member_api.generate_member_meal_plan_from_workout(
        payload=MemberGenerateMealPlanRequest(workout_key="legs", target_date=date(2026, 12, 10)),
        db=db,
        current_user=member_user,
    )
    assert gen_member.meal_plan_name == "PulseFit Leg Day Glycogen & Glute Fuel"
    assert gen_member.meal_source == "personal"
    assert len(gen_member.meals) == 5

    # 3. Gym owner browses catalog and generates + assigns a Cardio workout meal plan to the member
    staff_catalog = diet_plans_api.get_default_meal_catalog(current_user=owner_user)
    assert len(staff_catalog.workout_meal_plans) == 13
    monkeypatch.setattr(diet_plans_api, "_get_gym_member_or_404", lambda _db, _mid, _gid: member)
    assigned = diet_plans_api.generate_and_assign_workout_diet_plan(
        payload=GenerateWorkoutDietPlanCreate(
            member_id=member.id,
            workout_key="cardio",
            target_date=date(2026, 12, 11),
        ),
        db=db,
        gym_id=gym.id,
        current_user=owner_user,
    )
    assert assigned.title == "PulseFit Cardio Endurance & Electrolyte Fuel"
    assert len(assigned.meals) == 5


def test_member_can_delete_and_restore_default_meal_plan_and_foods_but_not_trainer_plan(monkeypatch):
    import pytest
    from fastapi import HTTPException

    gym = _make_gym("Asia/Kolkata")
    member = _make_member(
        gym_id=gym.id,
        extra_data={"weight": 78, "height": 178, "age": 27, "gender": "Male"},
    )
    db = InMemoryNutritionSession(gym=gym)
    current_user = SimpleNamespace(id=member.user_id, gym_id=gym.id, role=RoleName.MEMBER.value)
    monkeypatch.setattr(member_api, "_get_current_member", lambda _db, _u, lock=False: member)
    monkeypatch.setattr(
        member_api,
        "_get_meal_plans",
        lambda _db, _m, limit=100: [p for p in db.diet_plans if getattr(p, "is_active", True)],
    )
    monkeypatch.setattr(member_api, "_get_workout_plans", lambda _db, _m, limit=100: list(db.workout_plans))

    today = date(2026, 12, 10)
    tomorrow = date(2026, 12, 11)
    monkeypatch.setattr(member_api, "gym_local_today", lambda _g: today)

    # 1. Start with today's PulseFit default meal plan (5 foods)
    initial = member_api.get_member_nutrition_day(target_date=today, db=db, current_user=current_user)
    assert initial.is_default_plan is True
    assert initial.default_plan_dismissed is False
    assert len(initial.plans) == 1
    assert len(initial.plans[0].meals) == 5
    first_food_id = initial.plans[0].meals[0]["food_id"]
    default_plan_id = initial.plans[0].meal_plan_uuid

    # 2. Remove a single food item via swipe-left/delete -> persisted as 4 foods
    after_food_remove = member_api.log_member_nutrition(
        payload=MemberNutritionLogUpdate(target_date=today, remove_food_id=first_food_id),
        db=db,
        current_user=current_user,
    )
    assert len(after_food_remove.plans[0].meals) == 4
    assert first_food_id in after_food_remove.removed_default_foods

    # Restore removed foods -> back to 5 foods
    after_food_restore = member_api.log_member_nutrition(
        payload=MemberNutritionLogUpdate(target_date=today, restore_foods=True),
        db=db,
        current_user=current_user,
    )
    assert len(after_food_restore.plans[0].meals) == 5
    assert after_food_restore.removed_default_foods == []

    # 2b. Mark an individual meal Done -> persisted in completed_food_ids and updates food_logged_kcal
    first_food_kcal = after_food_restore.plans[0].meals[0]["calories"]
    after_meal_done = member_api.log_member_nutrition(
        payload=MemberNutritionLogUpdate(
            target_date=today,
            toggle_completed_food_id=first_food_id,
            food_completed=True,
        ),
        db=db,
        current_user=current_user,
    )
    assert first_food_id in after_meal_done.completed_food_ids
    assert after_meal_done.food_logged_kcal == first_food_kcal
    assert after_meal_done.logged_protein_g > 0

    # Undo that individual meal -> clears completed_food_ids and resets food_logged_kcal to 0
    after_meal_undo = member_api.log_member_nutrition(
        payload=MemberNutritionLogUpdate(
            target_date=today,
            toggle_completed_food_id=first_food_id,
            food_completed=False,
        ),
        db=db,
        current_user=current_user,
    )
    assert first_food_id not in after_meal_undo.completed_food_ids
    assert after_meal_undo.food_logged_kcal == 0

    # 2c. Mark a meal Done then delete it from Completed Meals -> removes from completed AND from active foods, resets kcal
    member_api.log_member_nutrition(
        payload=MemberNutritionLogUpdate(target_date=today, toggle_completed_food_id=first_food_id, food_completed=True),
        db=db,
        current_user=current_user,
    )
    after_del_done_food = member_api.log_member_nutrition(
        payload=MemberNutritionLogUpdate(target_date=today, delete_completed_food_id=first_food_id),
        db=db,
        current_user=current_user,
    )
    assert first_food_id not in after_del_done_food.completed_food_ids
    assert first_food_id in after_del_done_food.removed_default_foods
    assert after_del_done_food.food_logged_kcal == 0
    member_api.log_member_nutrition(
        payload=MemberNutritionLogUpdate(target_date=today, restore_foods=True),
        db=db,
        current_user=current_user,
    )

    # 2d. Complete the default meal plan then delete the completed meal plan -> clears completion & resets kcal
    member_api.complete_member_meal(
        plan_id=default_plan_id,
        payload=MemberMealComplete(target_date=today),
        db=db,
        current_user=current_user,
    )
    after_del_completed_plan = member_api.delete_completed_member_meal(
        plan_id=default_plan_id,
        target_date=today,
        db=db,
        current_user=current_user,
    )
    assert after_del_completed_plan.default_plan_dismissed is True
    assert after_del_completed_plan.plans == []
    assert after_del_completed_plan.food_logged_kcal == 0
    # Restore so remaining assertions start clean
    member_api.restore_member_default_meal_plan(target_date=today, db=db, current_user=current_user)

    # 3. Member deletes today's PulseFit Default Meal Plan -> removed for today only!
    after_delete = member_api.delete_member_meal_plan(
        plan_id=default_plan_id,
        target_date=today,
        db=db,
        current_user=current_user,
    )
    assert after_delete.default_plan_dismissed is True
    assert after_delete.meal_source == "none"
    assert after_delete.plans == []

    # Tomorrow still has its PulseFit default plan untouched
    tomorrow_day = member_api.get_member_nutrition_day(target_date=tomorrow, db=db, current_user=current_user)
    assert tomorrow_day.is_default_plan is True
    assert len(tomorrow_day.plans) == 1

    # 4. Member restores today's PulseFit Default Meal Plan -> immediately restored!
    after_restore = member_api.restore_member_default_meal_plan(
        target_date=today,
        db=db,
        current_user=current_user,
    )
    assert after_restore.default_plan_dismissed is False
    assert after_restore.is_default_plan is True
    assert len(after_restore.plans) == 1

    # 5. Member can delete their own personal generated meal plan
    personal_plan = member_api.generate_member_meal_plan_from_workout(
        payload=MemberGenerateMealPlanRequest(workout_key="chest", target_date=today),
        db=db,
        current_user=current_user,
    )
    personal_row = next(p for p in db.diet_plans if p.id == personal_plan.meal_plan_uuid)
    assert personal_row.is_active is True
    member_api.delete_member_meal_plan(
        plan_id=personal_plan.meal_plan_uuid,
        target_date=today,
        db=db,
        current_user=current_user,
    )
    assert personal_row.is_active is False

    # 6. Member CANNOT delete a trainer-assigned meal plan -> 403 Forbidden
    trainer_diet = _make_trainer_diet_plan(gym_id=gym.id, member_id=member.id)
    db.add(trainer_diet)
    with pytest.raises(HTTPException) as exc_info:
        member_api.delete_member_meal_plan(
            plan_id=trainer_diet.id,
            target_date=today,
            db=db,
            current_user=current_user,
        )
    assert exc_info.value.status_code == 403


def test_split_food_multi_take_and_single_meal_never_completes_all_day(monkeypatch):
    gym = _make_gym("Asia/Kolkata")
    member = _make_member(
        gym_id=gym.id,
        extra_data={"weight": 80, "height": 180, "age": 28, "gender": "Male"},
    )
    db = InMemoryNutritionSession(gym=gym)
    current_user = SimpleNamespace(id=member.user_id, gym_id=gym.id, role=RoleName.MEMBER.value)
    monkeypatch.setattr(member_api, "_get_current_member", lambda _db, _u, lock=False: member)
    monkeypatch.setattr(
        member_api,
        "_get_meal_plans",
        lambda _db, _m, limit=100: [p for p in db.diet_plans if getattr(p, "is_active", True)],
    )
    monkeypatch.setattr(member_api, "_get_workout_plans", lambda _db, _m, limit=100: list(db.workout_plans))

    today = date(2026, 12, 10)
    monkeypatch.setattr(member_api, "gym_local_today", lambda _g: today)

    day0 = member_api.get_member_nutrition_day(target_date=today, db=db, current_user=current_user)
    assert day0.total_intakes == 5
    assert day0.completed_intakes == 0
    assert day0.all_meals_completed is False
    lunch = day0.plans[0].meals[2]
    orig_lunch_id = lunch["food_id"]
    orig_lunch_kcal = lunch["calories"]

    # 1. Split Lunch into 3 takes across custom times -> exact calorie conservation!
    split_day = member_api.log_member_nutrition(
        payload=MemberNutritionLogUpdate(
            target_date=today,
            split_food=FoodSplitInput(
                food_id=orig_lunch_id,
                parts=3,
                times=["12:30", "15:30", "18:30"],
            ),
        ),
        db=db,
        current_user=current_user,
    )
    assert split_day.total_intakes == 7  # 4 untouched + 3 takes
    takes = [m for m in split_day.plans[0].meals if m.get("parent_food_id") == orig_lunch_id]
    assert len(takes) == 3
    assert sum(t["calories"] for t in takes) == orig_lunch_kcal
    assert [t["scheduled_time"] for t in takes] == ["12:30", "15:30", "18:30"]
    assert all(t["is_split_take"] is True for t in takes)

    # 2. Complete ONLY Take 1/3 -> logs ONLY Take 1 kcal, plan MUST stay incomplete!
    take1 = takes[0]
    after_t1 = member_api.log_member_nutrition(
        payload=MemberNutritionLogUpdate(
            target_date=today,
            toggle_completed_food_id=take1["food_id"],
            food_completed=True,
        ),
        db=db,
        current_user=current_user,
    )
    assert after_t1.completed_intakes == 1
    assert after_t1.total_intakes == 7
    assert after_t1.all_meals_completed is False
    assert after_t1.food_logged_kcal == take1["calories"]
    assert after_t1.plans[0].completion_status == "not_started"

    # 3. Complete all remaining 6 intakes -> auto-completes the day's plan ONLY on the final intake!
    remaining_ids = [m["food_id"] for m in after_t1.plans[0].meals if m["food_id"] != take1["food_id"]]
    last_state = after_t1
    for idx, fid in enumerate(remaining_ids):
        last_state = member_api.log_member_nutrition(
            payload=MemberNutritionLogUpdate(
                target_date=today,
                toggle_completed_food_id=fid,
                food_completed=True,
            ),
            db=db,
            current_user=current_user,
        )
        if idx < len(remaining_ids) - 1:
            assert last_state.all_meals_completed is False
            assert last_state.plans[0].completion_status == "not_started"
    assert last_state.all_meals_completed is True
    assert last_state.completed_intakes == 7
    assert last_state.plans[0].completion_status == "completed"

    # 4. Unsplit Lunch -> merges cleanly back into 5 intakes
    merged = member_api.log_member_nutrition(
        payload=MemberNutritionLogUpdate(target_date=today, unsplit_food_id=orig_lunch_id),
        db=db,
        current_user=current_user,
    )
    assert merged.total_intakes == 5


def test_reminder_settings_schedule_and_custom_alarm_sound_upload(monkeypatch):
    import base64
    import pytest
    from fastapi import HTTPException

    gym = _make_gym("Asia/Kolkata")
    member = _make_member(
        gym_id=gym.id,
        extra_data={"weight": 75, "height": 175, "age": 26, "gender": "Male"},
    )
    db = InMemoryNutritionSession(gym=gym)
    current_user = SimpleNamespace(id=member.user_id, gym_id=gym.id, role=RoleName.MEMBER.value)
    monkeypatch.setattr(member_api, "_get_current_member", lambda _db, _u, lock=False: member)
    monkeypatch.setattr(member_api, "_get_meal_plans", lambda _db, _m, limit=100: list(db.diet_plans))
    monkeypatch.setattr(member_api, "_get_workout_plans", lambda _db, _m, limit=100: list(db.workout_plans))

    today = date(2026, 12, 10)
    monkeypatch.setattr(member_api, "gym_local_today", lambda _g: today)

    # 1. Configure independent Meal=Alarm and Water=Notification + custom wake/sleep/water pace
    updated_cfg = member_api.update_member_nutrition_reminder_settings(
        payload=NutritionReminderSettingsUpdate(
            enabled=True,
            wake_time="06:30",
            sleep_time="22:00",
            meal_reminder_mode="alarm",
            water_reminder_mode="notification",
            water_interval_minutes=90,
            alarm_tone="morning_bell",
        ),
        db=db,
        current_user=current_user,
    )
    assert updated_cfg.meal_reminder_mode == "alarm"
    assert updated_cfg.water_reminder_mode == "notification"
    assert updated_cfg.water_interval_minutes == 90

    day = member_api.get_member_nutrition_day(target_date=today, db=db, current_user=current_user)
    meal_slots = [s for s in day.daily_schedule if s.kind == "meal"]
    water_slots = [s for s in day.daily_schedule if s.kind == "water"]
    assert len(meal_slots) == 5
    assert all(s.reminder_mode == "alarm" for s in meal_slots)
    assert len(water_slots) >= 8
    assert all(s.reminder_mode == "notification" for s in water_slots)
    # Sum of scheduled water slots reaches 100% of daily water target
    assert sum(s.water_ml or 0 for s in water_slots) == day.water_target_ml

    # 2. Upload valid WAV sound -> accepted, activates custom alarm tone, streams back & deletes cleanly
    minimal_wav = b"RIFF\x24\x00\x00\x00WAVEfmt \x10\x00\x00\x00\x01\x00\x01\x00\x40\x1f\x00\x00\x40\x1f\x00\x00\x01\x00\x08\x00data\x00\x00\x00\x00"
    b64_wav = base64.b64encode(minimal_wav).decode("ascii")
    uploaded = member_api.upload_member_nutrition_reminder_sound(
        payload=ReminderSoundUploadRequest(
            filename="gym-bell.wav",
            content_base64=f"data:audio/wav;base64,{b64_wav}",
            mime_type="audio/wav",
        ),
        db=db,
        current_user=current_user,
    )
    assert uploaded.alarm_tone == "custom"
    assert uploaded.custom_sound_id is not None
    assert uploaded.custom_sound_name == "gym-bell.wav"

    streamed = member_api.get_member_nutrition_reminder_sound(
        sound_id=uploaded.custom_sound_id,
        db=db,
        current_user=current_user,
    )
    assert streamed.body == minimal_wav
    assert streamed.media_type == "audio/wav"

    # 3. Reject non-audio payload with 400
    with pytest.raises(HTTPException) as bad_exc:
        member_api.upload_member_nutrition_reminder_sound(
            payload=ReminderSoundUploadRequest(
                filename="fake.mp3",
                content_base64=base64.b64encode(b"NOT_AUDIO_BYTES_AT_ALL").decode("ascii"),
            ),
            db=db,
            current_user=current_user,
        )
    assert bad_exc.value.status_code == 400

    # 4. Delete custom sound -> reverts cleanly to pulse_alarm
    cleared = member_api.remove_member_nutrition_reminder_sound(db=db, current_user=current_user)
    assert cleared.custom_sound_id is None
    assert cleared.alarm_tone == "pulse_alarm"


def test_auto_assigned_template_never_masquerades_as_trainer_plan():
    gym = _make_gym()
    trainer_id = uuid4()
    member = _make_member(gym_id=gym.id, trainer_id=trainer_id)
    db = InMemoryNutritionSession(gym=gym)
    seed_workout_default_meal_templates(db, gym.id)
    monday = date(2026, 12, 7)

    result = auto_assign_default_diet_plan(db, member, gym=gym, reference_date=monday)
    assert result is not None
    assert len(db.diet_plans) == 1
    assigned = db.diet_plans[0]
    assert assigned.template_id is not None
    assert assigned.trainer_id is None
    assert _is_trainer_assigned_diet_plan(assigned, member) is False

    # Even legacy DB rows that previously copied member.trainer_id alongside template_id
    # must NOT be classified as trainer-assigned plans or duplicate the PulseFit default plan.
    legacy_template_plan = SimpleNamespace(
        id=uuid4(),
        gym_id=gym.id,
        member_id=member.id,
        trainer_id=trainer_id,
        template_id=uuid4(),
        title="Baseline Maintenance",
        category="Maintenance",
        calories_per_day=2100,
        macro_split_json={"protein_pct": 0.3, "carbs_pct": 0.45, "fat_pct": 0.25},
        starts_at=monday,
        ends_at=None,
        meals=[],
        created_by=uuid4(),
        is_active=True,
    )
    assert _is_trainer_assigned_diet_plan(legacy_template_plan, member) is False

    day_state = resolve_effective_meal_plans_for_date(
        db=db,
        member=member,
        gym=gym,
        db_diet_plans=[assigned, legacy_template_plan],
        trainer_workouts=[],
        target_date=monday,
        tz=UTC,
    )
    assert day_state["meal_source"] == "default"
    assert day_state["is_default_plan"] is True
    assert day_state["assigned_trainer_name"] is None
    assert day_state["plan_source_label"] == "Default PulseFit Diet Plan"
    assert "no trainer meal plan assigned" in day_state["plan_source_description"].lower()
    assert len(day_state["effective_plans"]) == 1
    assert day_state["effective_plans"][0].is_default_plan is True


def test_trainer_personal_plan_removes_pulsefit_plans_on_covered_dates_and_sets_trainer_source():
    gym = _make_gym()
    trainer_id = uuid4()
    member = _make_member(gym_id=gym.id, trainer_id=trainer_id)
    monday = date(2026, 12, 7)
    tuesday = date(2026, 12, 8)

    # PulseFit auto-assigned template + member-generated Monday & Tuesday PulseFit plans
    auto_tpl = SimpleNamespace(
        id=uuid4(),
        gym_id=gym.id,
        member_id=member.id,
        trainer_id=None,
        template_id=uuid4(),
        title="PulseFit Auto Baseline",
        category="Maintenance",
        calories_per_day=2100,
        starts_at=monday,
        ends_at=None,
        meals=[],
        is_active=True,
        created_by=None,
        updated_by=None,
    )
    db_seed = InMemoryNutritionSession(gym=gym)
    pf_monday = generate_workout_based_diet_plan(
        db=db_seed,
        member=member,
        gym=gym,
        trainer_workouts=[],
        workout_key="chest",
        target_date=monday,
        starts_at=monday,
        ends_at=monday,
        actor_id=member.user_id,
        as_personal_plan=True,
        commit=False,
    )
    pf_monday.id = uuid4()
    pf_monday.is_active = True

    pf_tuesday = generate_workout_based_diet_plan(
        db=db_seed,
        member=member,
        gym=gym,
        trainer_workouts=[],
        workout_key="back",
        target_date=tuesday,
        starts_at=tuesday,
        ends_at=tuesday,
        actor_id=member.user_id,
        as_personal_plan=True,
        commit=False,
    )
    pf_tuesday.id = uuid4()
    pf_tuesday.is_active = True

    # Trainer assigns their personal meal plan late for Monday
    trainer_plan = SimpleNamespace(
        id=uuid4(),
        gym_id=gym.id,
        member_id=member.id,
        trainer_id=trainer_id,
        trainer_name="Coach Alex",
        template_id=None,
        title="Coach Alex Lean Cut",
        category="Weight Loss",
        calories_per_day=1850,
        macro_split_json={"protein_pct": 0.4, "carbs_pct": 0.35, "fat_pct": 0.25},
        starts_at=monday,
        ends_at=monday,
        meals=[
            {"meal_type": "Breakfast", "food_name": "Egg Whites & Oats", "calories": 500, "protein_g": 42, "carbs_g": 45, "fat_g": 10},
        ],
        created_by=uuid4(),
        updated_by=None,
        is_active=True,
    )

    all_db_plans = [auto_tpl, pf_monday, pf_tuesday, trainer_plan]

    class _FakeDietSession:
        def scalars(self, _stmt):
            class _R:
                def all(self_inner):
                    return [p for p in all_db_plans if p.is_active and p.id != trainer_plan.id]
            return _R()

        def scalar(self, _stmt):
            return None

    removed = deactivate_overlapping_pulsefit_plans_for_member(
        _FakeDietSession(),
        member,
        trainer_plan,
        actor_id=trainer_plan.created_by,
    )
    assert removed == 2
    assert auto_tpl.is_active is False
    assert pf_monday.is_active is False
    assert pf_tuesday.is_active is True  # Tuesday was not covered by Monday trainer plan

    # Monday resolves strictly to trainer plan (no PulseFit default or PulseFit generated plan!)
    monday_state = resolve_effective_meal_plans_for_date(
        db=db_seed,
        member=member,
        gym=gym,
        db_diet_plans=[p for p in all_db_plans if p.is_active] + [pf_monday],  # even if stale PF passed in
        trainer_workouts=[],
        target_date=monday,
        tz=UTC,
    )
    assert monday_state["meal_source"] == "trainer"
    assert monday_state["is_default_plan"] is False
    assert monday_state["assigned_trainer_name"] == "Coach Alex"
    assert monday_state["plan_source_label"] == "Assigned by Trainer (Coach Alex)"
    assert [p.title for p in monday_state["effective_plans"]] == ["Coach Alex Lean Cut"]

    # Tuesday (not covered by trainer plan) still uses PulseFit Default
    tuesday_state = resolve_effective_meal_plans_for_date(
        db=db_seed,
        member=member,
        gym=gym,
        db_diet_plans=[p for p in all_db_plans if p.is_active],
        trainer_workouts=[],
        target_date=tuesday,
        tz=UTC,
    )
    assert tuesday_state["meal_source"] == "default"
    assert tuesday_state["is_default_plan"] is True
    assert tuesday_state["plan_source_label"] == "Default PulseFit Diet Plan"


def test_trainer_delete_all_assigned_member_meal_plans_and_restore_default(monkeypatch):
    gym = _make_gym()
    trainer_user_id = uuid4()
    trainer = SimpleNamespace(id=uuid4(), user_id=trainer_user_id, gym_id=gym.id, full_name="Coach Priya", is_active=True)
    other_trainer_id = uuid4()
    member = _make_member(gym_id=gym.id, trainer_id=trainer.id)
    monday = date(2026, 12, 7)

    plan_1 = SimpleNamespace(
        id=uuid4(),
        gym_id=gym.id,
        member_id=member.id,
        trainer_id=trainer.id,
        template_id=None,
        title="Coach Priya Bulk 1",
        category="Muscle Gain",
        calories_per_day=2600,
        starts_at=monday,
        ends_at=None,
        meals=[],
        created_by=trainer_user_id,
        updated_by=trainer_user_id,
        is_active=True,
    )
    plan_2 = SimpleNamespace(
        id=uuid4(),
        gym_id=gym.id,
        member_id=member.id,
        trainer_id=trainer.id,
        template_id=None,
        title="Coach Priya Bulk 2",
        category="Muscle Gain",
        calories_per_day=2700,
        starts_at=monday,
        ends_at=None,
        meals=[],
        created_by=trainer_user_id,
        updated_by=trainer_user_id,
        is_active=True,
    )
    other_plan = SimpleNamespace(
        id=uuid4(),
        gym_id=gym.id,
        member_id=member.id,
        trainer_id=other_trainer_id,
        template_id=None,
        title="Other Coach Plan",
        category="Custom",
        calories_per_day=2000,
        starts_at=monday,
        ends_at=None,
        meals=[],
        created_by=uuid4(),
        updated_by=None,
        is_active=True,
    )

    plans_store = [plan_1, plan_2, other_plan]

    class _BulkDeleteSession:
        def scalars(self, _stmt):
            class _R:
                def all(self_inner):
                    return [p for p in plans_store if p.is_active]
            return _R()

        def scalar(self, _stmt):
            return gym

        def commit(self):
            return None

    trainer_user = SimpleNamespace(
        id=trainer_user_id,
        gym_id=gym.id,
        role=RoleName.TRAINER.value,
        is_active=True,
        permissions=[PermissionCode.MANAGE_DIET_PLANS.value],
    )
    monkeypatch.setattr(diet_plans_api, "_get_gym_member_or_404", lambda _db, _mid, _gid: member)
    monkeypatch.setattr(diet_plans_api, "_get_current_trainer", lambda _db, _u: trainer)
    monkeypatch.setattr(diet_plans_api, "sync_member_daily_log_with_active_plan", lambda *a, **k: None)

    resp = diet_plans_api.delete_member_diet_plans(
        member_id=member.id,
        db=_BulkDeleteSession(),
        gym_id=gym.id,
        current_user=trainer_user,
    )
    assert "Deleted 2 assigned meal plan(s)" in resp.message
    assert plan_1.is_active is False
    assert plan_2.is_active is False
    assert other_plan.is_active is True  # Trainer isolation preserved

    # When no active trainer plans remain for the member, nutrition immediately reverts to PulseFit Default
    reverted = resolve_effective_meal_plans_for_date(
        db=InMemoryNutritionSession(gym=gym),
        member=member,
        gym=gym,
        db_diet_plans=[p for p in (plan_1, plan_2) if p.is_active],
        trainer_workouts=[],
        target_date=monday,
        tz=UTC,
    )
    assert reverted["meal_source"] == "default"
    assert reverted["is_default_plan"] is True
    assert reverted["plan_source_label"] == "Default PulseFit Diet Plan"
