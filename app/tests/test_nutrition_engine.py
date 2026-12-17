"""Unit and workflow tests for Step 1 of the PulseFit Dynamic Nutrition Engine."""
from __future__ import annotations

from contextlib import contextmanager
from datetime import UTC, date, datetime
from types import SimpleNamespace
from uuid import uuid4

import pytest
from pydantic import ValidationError

from app.api.v1 import member as member_api
from app.models.enums import RoleName
from app.models.gym import Gym
from app.models.member import Member
from app.models.nutrition import DailyMemberLog, DietPlanTemplate
from app.models.plans import DietPlan
from app.schemas.member_dashboard import MemberWorkoutComplete
from app.schemas.nutrition import (
    DailyMemberLogRead,
    DietPlanTemplateCreate,
    MacroSplitSchema,
)
from app.services.nutrition_engine import (
    DEFAULT_MACRO_SPLIT,
    MAX_WATER_TARGET_ML,
    SEDENTARY_ACTIVITY_MULTIPLIER,
    WORKOUT_WATER_BONUS_ML,
    apply_workout_completion_to_nutrition,
    auto_assign_default_diet_plan,
    calculate_baseline_target,
    calculate_bmr_mifflin_st_jeor,
    calculate_macro_targets_grams,
    calculate_member_baseline,
    get_or_create_daily_member_log,
    resolve_member_local_date,
    seed_default_templates_for_gym,
    select_closest_default_template,
    set_member_macro_lock,
)


class InMemoryNutritionSession:
    """Lightweight relational in-memory session supporting DietPlanTemplate, DietPlan, and DailyMemberLog."""

    def __init__(self, *, gym: Gym | None = None):
        self.gym = gym
        self.templates: list[DietPlanTemplate] = []
        self.diet_plans: list[DietPlan] = []
        self.daily_logs: list[DailyMemberLog] = []
        self.workout_plans: list[object] = []
        self.commits = 0
        self.flushes = 0

    def add(self, obj):
        now = datetime.now(UTC)
        if getattr(obj, "id", None) is None:
            obj.id = uuid4()
        if getattr(obj, "created_at", None) is None:
            obj.created_at = now
        if getattr(obj, "updated_at", None) is None:
            obj.updated_at = now
        if getattr(obj, "is_active", None) is None:
            obj.is_active = True

        if isinstance(obj, DietPlanTemplate):
            self.templates.append(obj)
        elif isinstance(obj, DietPlan):
            self.diet_plans.append(obj)
        elif isinstance(obj, DailyMemberLog):
            self.daily_logs.append(obj)

    def flush(self):
        self.flushes += 1

    def commit(self):
        self.commits += 1

    def refresh(self, obj):
        return obj

    @contextmanager
    def begin_nested(self):
        yield

    def _compile_params(self, statement) -> tuple[str, dict]:
        compiled = statement.compile()
        return str(compiled), dict(compiled.params)

    def scalars(self, statement):
        sql, params = self._compile_params(statement)

        class _Result:
            def __init__(self, items):
                self._items = items

            def all(self):
                return list(self._items)

        if "FROM diet_plan_templates" in sql:
            gym_id = params.get("gym_id_1")
            items = [
                tpl
                for tpl in self.templates
                if (gym_id is None or tpl.gym_id == gym_id)
                and ("is_default IS true" not in sql or tpl.is_default is True)
                and ("is_active IS true" not in sql or tpl.is_active is True)
            ]
            return _Result(items)

        if "FROM workout_plans" in sql:
            return _Result(self.workout_plans)

        return _Result([])

    def scalar(self, statement):
        sql, params = self._compile_params(statement)

        if "FROM gyms" in sql:
            return self.gym

        if "FROM daily_member_logs" in sql:
            member_id = params.get("member_id_1")
            log_date = params.get("date_1")
            gym_id = params.get("gym_id_1")
            for log in self.daily_logs:
                if (
                    (gym_id is None or log.gym_id == gym_id)
                    and (member_id is None or log.member_id == member_id)
                    and (log_date is None or log.date == log_date)
                    and log.is_active
                ):
                    return log
            return None

        if "FROM diet_plans" in sql:
            member_id = params.get("member_id_1")
            gym_id = params.get("gym_id_1")
            matches = [
                plan
                for plan in self.diet_plans
                if (gym_id is None or plan.gym_id == gym_id)
                and (member_id is None or plan.member_id == member_id)
                and plan.is_active
            ]
            matches.sort(key=lambda p: p.created_at, reverse=True)
            if not matches:
                return None
            if sql.startswith("SELECT diet_plans.id"):
                return matches[0].id
            return matches[0]

        if "FROM diet_plan_templates" in sql:
            tpl_id = params.get("id_1")
            gym_id = params.get("gym_id_1")
            for tpl in self.templates:
                if (
                    (tpl_id is None or tpl.id == tpl_id)
                    and (gym_id is None or tpl.gym_id == gym_id)
                    and tpl.is_active
                ):
                    return tpl
            return None

        if "FROM workout_plans" in sql:
            return self.workout_plans[0] if self.workout_plans else None

        return None


def _make_gym(tz: str = "Asia/Kolkata") -> Gym:
    return Gym(
        id=uuid4(),
        name="PulseFit HQ",
        code=f"PF-{uuid4().hex[:6].upper()}",
        timezone=tz,
        status="active",
        settings={},
        is_active=True,
    )


def _make_member(
    *,
    gym_id,
    extra_data: dict | None = None,
    trainer_id=None,
) -> Member:
    return Member(
        id=uuid4(),
        gym_id=gym_id,
        user_id=uuid4(),
        trainer_id=trainer_id,
        member_code=f"MBR-{uuid4().hex[:6].upper()}",
        first_name="Aarav",
        last_name="Verma",
        email="aarav@pulsefit.io",
        phone="9999999999",
        status="active",
        joined_at=datetime.now(UTC),
        emergency_contact={},
        extra_data=dict(extra_data or {}),
        is_active=True,
    )


def test_models_have_expected_columns_and_computed_properties():
    tpl_cols = set(DietPlanTemplate.__table__.columns.keys())
    assert {
        "id",
        "gym_id",
        "name",
        "base_calories",
        "macro_split_json",
        "meals_json",
        "is_default",
    }.issubset(tpl_cols)

    log_cols = set(DailyMemberLog.__table__.columns.keys())
    assert {
        "id",
        "gym_id",
        "member_id",
        "date",
        "base_target_kcal",
        "active_burn_kcal",
        "food_logged_kcal",
        "water_logged_ml",
        "macro_target_locked",
    }.issubset(log_cols)

    now = datetime.now(UTC)
    log = DailyMemberLog(
        id=uuid4(),
        gym_id=uuid4(),
        member_id=uuid4(),
        date=date(2026, 12, 10),
        base_target_kcal=2000,
        active_burn_kcal=450,
        food_logged_kcal=1600,
        water_logged_ml=1500,
        water_target_ml=3500,
        macro_split_json=DEFAULT_MACRO_SPLIT,
        target_protein_g=184,
        target_carbs_g=245,
        target_fat_g=82,
        logged_protein_g=110,
        logged_carbs_g=140,
        logged_fat_g=45,
        macro_target_locked=False,
        workout_sessions_completed=1,
        created_at=now,
        updated_at=now,
        is_active=True,
    )
    assert log.effective_burn_kcal == 450
    assert log.total_target_kcal == 2450
    assert log.remaining_kcal == 850

    serialized = DailyMemberLogRead.model_validate(log)
    assert serialized.total_target_kcal == 2450
    assert serialized.remaining_kcal == 850

    # Locking macro target zeroes effective_burn_kcal while preserving recorded active_burn_kcal
    log.macro_target_locked = True
    assert log.effective_burn_kcal == 0
    assert log.total_target_kcal == 2000
    assert log.remaining_kcal == 400


def test_pydantic_v2_macro_split_validation():
    valid = DietPlanTemplateCreate(
        name="  Contest Prep 1800  ",
        base_calories=1800,
        macro_split_json=MacroSplitSchema(protein_pct=40, carbs_pct=35, fat_pct=25),
        is_default=True,
    )
    assert valid.name == "Contest Prep 1800"

    with pytest.raises(ValidationError):
        MacroSplitSchema(protein_pct=50, carbs_pct=40, fat_pct=30)  # sums to 120%


def test_mifflin_st_jeor_baseline_calculator_exact_math():
    # Male: 10*80 + 6.25*180 - 5*30 + 5 = 800 + 1125 - 150 + 5 = 1780 -> * 1.2 = 2136
    bmr_male = calculate_bmr_mifflin_st_jeor(weight_kg=80, height_cm=180, age_years=30, gender="Male")
    assert bmr_male == pytest.approx(1780.0)
    res_male = calculate_baseline_target(weight_kg=80, height_cm=180, age_years=30, gender="Male")
    assert res_male.bmr_kcal == 1780
    assert res_male.baseline_target_kcal == 2136
    assert res_male.activity_multiplier == SEDENTARY_ACTIVITY_MULTIPLIER
    assert res_male.gender_used == "male"

    # Female: 10*60 + 6.25*165 - 5*28 - 161 = 600 + 1031.25 - 140 - 161 = 1330.25 -> * 1.2 = 1596.3 -> 1596
    res_female = calculate_baseline_target(weight_kg=60, height_cm=165, age_years=28, gender="Female")
    assert res_female.bmr_kcal == 1330
    assert res_female.baseline_target_kcal == 1596
    assert res_female.gender_used == "female"

    # Neutral gender uses midpoint -78
    bmr_neutral = calculate_bmr_mifflin_st_jeor(weight_kg=70, height_cm=170, age_years=30, gender=None)
    assert bmr_neutral == pytest.approx(1534.5)

    # Validation guards
    with pytest.raises(ValueError):
        calculate_bmr_mifflin_st_jeor(weight_kg=10, height_cm=170, age_years=25, gender="Male")
    with pytest.raises(ValueError):
        calculate_baseline_target(weight_kg=70, height_cm=170, age_years=25, activity_multiplier=0.5)


def test_member_baseline_extracts_dob_and_handles_missing_biometrics():
    gym = _make_gym("Asia/Kolkata")
    # Birthday Dec 20, reference date Dec 10 -> hasn't turned 30 yet (29)
    member = _make_member(
        gym_id=gym.id,
        extra_data={"weight": 75, "height": 178, "date_of_birth": "1996-12-20", "gender": "Male"},
    )
    result = calculate_member_baseline(member, gym=gym, reference_date=date(2026, 12, 10))
    assert result.age_years == 29.0
    assert result.used_defaults == []
    # BMR = 750 + 1112.5 - 145 + 5 = 1722.5 -> * 1.2 = 2067
    assert result.baseline_target_kcal == 2067

    empty_member = _make_member(gym_id=gym.id, extra_data={})
    fallback = calculate_member_baseline(empty_member, gym=gym, reference_date=date(2026, 12, 10))
    assert set(fallback.used_defaults) == {"weight_kg", "height_cm", "age_years", "gender"}
    assert fallback.baseline_target_kcal == round(1534.5 * 1.2)


def test_auto_assign_selects_closest_default_template_and_is_tenant_isolated():
    gym = _make_gym("America/New_York")
    other_gym = _make_gym("UTC")
    db = InMemoryNutritionSession(gym=gym)

    seeded = seed_default_templates_for_gym(db, gym.id)
    assert len(seeded) == 4  # 1600, 2000, 2400, 2800

    # Add a closer non-default template in the same gym (must be ignored)
    db.add(
        DietPlanTemplate(
            gym_id=gym.id,
            name="Private Custom 2135",
            category="Custom",
            base_calories=2135,
            macro_split_json={"protein_pct": 30, "carbs_pct": 40, "fat_pct": 30},
            meals_json=[],
            is_default=False,
        )
    )
    # Add an exact-match default template in ANOTHER gym (must be ignored)
    db.add(
        DietPlanTemplate(
            gym_id=other_gym.id,
            name="Other Gym Exact 2136",
            category="Custom",
            base_calories=2136,
            macro_split_json={"protein_pct": 30, "carbs_pct": 40, "fat_pct": 30},
            meals_json=[],
            is_default=True,
        )
    )

    # Member baseline = 2136 kcal -> closest in own gym among {1600, 2000, 2400, 2800} is 2000 (delta 136 vs 264)
    member = _make_member(
        gym_id=gym.id,
        extra_data={"weight": 80, "height": 180, "age": 30, "gender": "Male"},
    )
    assigned = auto_assign_default_diet_plan(
        db,
        member,
        gym=gym,
        reference_date=date(2026, 12, 10),
    )
    assert assigned is not None
    assert assigned.template_name == "Balanced Maintenance 2000"
    assert assigned.template_base_calories == 2000
    assert assigned.assigned_calories == 2136
    assert assigned.baseline.baseline_target_kcal == 2136
    assert len(db.diet_plans) == 1
    assert db.diet_plans[0].template_id == assigned.template_id
    assert len(db.daily_logs) == 1
    assert db.daily_logs[0].base_target_kcal == 2136
    assert db.daily_logs[0].diet_plan_template_id == assigned.template_id

    # Idempotency: calling auto-assign a second time does not duplicate DietPlan
    second = auto_assign_default_diet_plan(db, member, gym=gym, reference_date=date(2026, 12, 10))
    assert second is None
    assert len(db.diet_plans) == 1

    # Equidistant tie-break (1800 is 200 away from both 1600 and 2000) -> prefers higher 2000 kcal
    tie_tpl = select_closest_default_template(db, gym.id, 1800)
    assert tie_tpl is not None
    assert tie_tpl.base_calories == 2000


def test_workout_hook_scales_macros_water_and_respects_gym_timezone_and_lock():
    gym = _make_gym("Asia/Kolkata")  # UTC+05:30
    db = InMemoryNutritionSession(gym=gym)
    seed_default_templates_for_gym(db, gym.id)

    # Member with 2400 kcal template (30% P / 45% C / 25% F, 3500 ml water)
    member = _make_member(
        gym_id=gym.id,
        extra_data={"weight": 92, "height": 185, "age": 27, "gender": "Male"},
    )
    # 2026-12-10 20:00 UTC is 2026-12-11 01:30 IST!
    utc_late_evening = datetime(2026, 12, 10, 20, 0, tzinfo=UTC)
    ist_date = resolve_member_local_date(gym, now=utc_late_evening)
    assert ist_date == date(2026, 12, 11)

    assigned = auto_assign_default_diet_plan(db, member, gym=gym, reference_date=ist_date)
    assert assigned is not None
    assert assigned.template_name == "Active Performance 2400"

    base_kcal = db.daily_logs[0].base_target_kcal
    # Complete workout #1: 450 kcal burned
    adj1 = apply_workout_completion_to_nutrition(
        db,
        member,
        calories_burned=450,
        gym=gym,
        completed_at=utc_late_evening,
    )
    assert adj1 is not None
    assert adj1.date == date(2026, 12, 11)
    assert adj1.workout_burn_added_kcal == 450
    assert adj1.active_burn_kcal == 450
    assert adj1.total_target_kcal == base_kcal + 450
    assert adj1.water_bonus_added_ml == WORKOUT_WATER_BONUS_ML
    assert adj1.water_target_ml == 4000
    assert adj1.workout_sessions_completed == 1

    expected_macros = calculate_macro_targets_grams(
        base_kcal + 450,
        {"protein_pct": 30.0, "carbs_pct": 45.0, "fat_pct": 25.0},
    )
    assert adj1.target_macros == expected_macros
    assert db.daily_logs[0].target_protein_g == expected_macros.protein_g
    assert db.daily_logs[0].target_carbs_g == expected_macros.carbs_g
    assert db.daily_logs[0].target_fat_g == expected_macros.fat_g

    # Complete workout #2 same IST day: +300 kcal burned (accumulates to 750 kcal)
    adj2 = apply_workout_completion_to_nutrition(
        db,
        member,
        calories_burned=300,
        gym=gym,
        completed_at=datetime(2026, 12, 11, 10, 0, tzinfo=UTC),
    )
    assert adj2 is not None
    assert adj2.date == date(2026, 12, 11)
    assert adj2.active_burn_kcal == 750
    assert adj2.total_target_kcal == base_kcal + 750
    assert adj2.water_target_ml == 4500
    assert adj2.workout_sessions_completed == 2

    # Trainer enables strict contest prep "Lock Macro Target" for the IST day
    locked_log = set_member_macro_lock(db, member, locked=True, gym=gym, target_date=ist_date)
    assert locked_log.macro_target_locked is True
    assert locked_log.total_target_kcal == base_kcal  # burn excluded from allowance

    # Completing another workout while locked records burn, does NOT raise allowance/macros/water
    adj3 = apply_workout_completion_to_nutrition(
        db,
        member,
        calories_burned=400,
        gym=gym,
        completed_at=datetime(2026, 12, 11, 12, 0, tzinfo=UTC),
    )
    assert adj3 is not None
    assert adj3.active_burn_kcal == 1150  # still tracked for visibility
    assert adj3.effective_burn_kcal == 0
    assert adj3.total_target_kcal == base_kcal
    assert adj3.water_bonus_added_ml == 0
    assert adj3.target_macros == calculate_macro_targets_grams(
        base_kcal,
        {"protein_pct": 30.0, "carbs_pct": 45.0, "fat_pct": 25.0},
    )

    # Negative calories rejected
    with pytest.raises(ValueError):
        apply_workout_completion_to_nutrition(db, member, calories_burned=-50, gym=gym)


def test_water_bonus_respects_upper_cap():
    gym = _make_gym("UTC")
    db = InMemoryNutritionSession(gym=gym)
    member = _make_member(gym_id=gym.id, extra_data={"weight": 75, "height": 175, "age": 28, "gender": "Male"})
    log = get_or_create_daily_member_log(db, member, gym=gym, target_date=date(2026, 12, 10))
    log.water_target_ml = MAX_WATER_TARGET_ML - 200

    adj = apply_workout_completion_to_nutrition(
        db,
        member,
        calories_burned=350,
        gym=gym,
        completed_at=datetime(2026, 12, 10, 10, 0, tzinfo=UTC),
    )
    assert adj is not None
    assert adj.water_target_ml == MAX_WATER_TARGET_ML
    assert adj.water_bonus_added_ml == 200


def test_complete_member_workout_endpoint_updates_daily_member_log(monkeypatch):
    gym = _make_gym("Asia/Kolkata")
    member = _make_member(
        gym_id=gym.id,
        extra_data={"weight": 80, "height": 180, "age": 30, "gender": "Male"},
    )
    db = InMemoryNutritionSession(gym=gym)
    seed_default_templates_for_gym(db, gym.id)
    auto_assign_default_diet_plan(db, member, gym=gym)

    workout_id = uuid4()
    workout_plan = SimpleNamespace(
        id=workout_id,
        gym_id=gym.id,
        gym_name=gym.name,
        member_id=member.id,
        member_name=member.member_name,
        trainer_id=None,
        trainer_name=None,
        title="Push Day Hypertrophy",
        goal="Muscle Gain",
        level="Intermediate",
        starts_at=date(2026, 12, 1),
        ends_at=date(2026, 12, 31),
        sessions=[{"title": "Push", "duration_minutes": 45, "exercises": [{"name": "Bench Press", "sets": 4}]}],
        is_active=True,
    )
    db.workout_plans.append(workout_plan)

    current_user = SimpleNamespace(id=member.user_id, gym_id=gym.id, role=RoleName.MEMBER.value)
    monkeypatch.setattr(member_api, "_get_current_member", lambda _db, _u, lock=False: member)

    response = member_api.complete_member_workout(
        plan_id=workout_id,
        payload=MemberWorkoutComplete(duration_minutes=45, calories_burned=450),
        db=db,
        current_user=current_user,
    )
    assert response.workout_plan_uuid == workout_id
    assert len(db.daily_logs) == 1
    assert db.daily_logs[0].active_burn_kcal == 450
    assert db.daily_logs[0].total_target_kcal == db.daily_logs[0].base_target_kcal + 450
    assert db.daily_logs[0].workout_sessions_completed == 1
