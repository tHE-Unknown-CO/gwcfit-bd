"""PulseFit Dynamic Activity-Adjusted Nutrition & Auto-Diet Engine.

Core capabilities (Step 1):
1. Mifflin-St Jeor BMR * sedentary (1.2) baseline calorie calculation.
2. Automatic selection and assignment of the closest default DietPlanTemplate when a member joins.
3. Gym-local timezone-aware DailyMemberLog creation & workout-completion adjustment hook that
   credits burned workout calories to active_burn_kcal and scales macro targets proportionally
   using the active template's macro split (unless locked by a trainer for strict prep).
"""
from __future__ import annotations

import logging
from copy import deepcopy
from datetime import UTC, date, datetime
from math import isfinite
from typing import Any
from uuid import UUID
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from sqlalchemy import select
from sqlalchemy.exc import IntegrityError, OperationalError, ProgrammingError
from sqlalchemy.orm import Session

logger = logging.getLogger(__name__)

from app.models.gym import Gym
from app.models.member import Member
from app.models.nutrition import DailyMemberLog, DietPlanTemplate
from app.models.plans import DietPlan
from app.schemas.nutrition import (
    AutoAssignResult,
    BaselineCalculationResult,
    MacroGramsSchema,
    MacroSplitSchema,
    WorkoutNutritionAdjustmentResult,
)

# Metabolic & nutrition constants
SEDENTARY_ACTIVITY_MULTIPLIER = 1.2
KCAL_PER_GRAM_PROTEIN = 4.0
KCAL_PER_GRAM_CARBS = 4.0
KCAL_PER_GRAM_FAT = 9.0

DEFAULT_WEIGHT_KG = 70.0
DEFAULT_HEIGHT_CM = 170.0
DEFAULT_AGE_YEARS = 30.0
DEFAULT_WATER_TARGET_ML = 3000
WORKOUT_WATER_BONUS_ML = 500
MAX_WATER_TARGET_ML = 6000
MIN_DAILY_CALORIES = 1200
MAX_DAILY_CALORIES = 6500

DEFAULT_MACRO_SPLIT: dict[str, float] = {
    "protein_pct": 30.0,
    "carbs_pct": 40.0,
    "fat_pct": 30.0,
}

# Canonical starter templates gyms can seed for auto-assignment.
# Each meal includes a 24h `scheduled_time` ("HH:MM") used by Step 2 smart meal reminders.
DEFAULT_GYM_DIET_TEMPLATES: tuple[dict[str, Any], ...] = (
    {
        "name": "Lean Cut 1600",
        "category": "Weight Loss",
        "base_calories": 1600,
        "macro_split_json": {"protein_pct": 35.0, "carbs_pct": 35.0, "fat_pct": 30.0},
        "water_target_ml": 3000,
        "meals_json": [
            {
                "meal_type": "Breakfast",
                "scheduled_time": "08:00",
                "food_name": "Egg White & Oats Bowl",
                "calories": 380,
                "protein_g": 32,
                "carbs_g": 40,
                "fat_g": 10,
            },
            {
                "meal_type": "Lunch",
                "scheduled_time": "13:00",
                "food_name": "Grilled Chicken Quinoa Salad",
                "calories": 520,
                "protein_g": 46,
                "carbs_g": 44,
                "fat_g": 16,
            },
            {
                "meal_type": "Snack",
                "scheduled_time": "16:30",
                "food_name": "Greek Yogurt & Almonds",
                "calories": 240,
                "protein_g": 20,
                "carbs_g": 18,
                "fat_g": 10,
            },
            {
                "meal_type": "Dinner",
                "scheduled_time": "20:00",
                "food_name": "Paneer Stir-Fry & Vegetables",
                "calories": 460,
                "protein_g": 42,
                "carbs_g": 38,
                "fat_g": 17,
            },
        ],
    },
    {
        "name": "Balanced Maintenance 2000",
        "category": "Maintenance",
        "base_calories": 2000,
        "macro_split_json": {"protein_pct": 30.0, "carbs_pct": 40.0, "fat_pct": 30.0},
        "water_target_ml": 3000,
        "meals_json": [
            {
                "meal_type": "Breakfast",
                "scheduled_time": "08:00",
                "food_name": "Oats, Whey & Banana Bowl",
                "calories": 480,
                "protein_g": 36,
                "carbs_g": 58,
                "fat_g": 11,
            },
            {
                "meal_type": "Lunch",
                "scheduled_time": "13:00",
                "food_name": "Chicken Breast, Brown Rice & Greens",
                "calories": 650,
                "protein_g": 50,
                "carbs_g": 68,
                "fat_g": 18,
            },
            {
                "meal_type": "Snack",
                "scheduled_time": "16:30",
                "food_name": "Roasted Chickpeas & Mixed Nuts",
                "calories": 290,
                "protein_g": 16,
                "carbs_g": 28,
                "fat_g": 13,
            },
            {
                "meal_type": "Dinner",
                "scheduled_time": "20:00",
                "food_name": "Grilled Fish, Sweet Potato & Broccoli",
                "calories": 580,
                "protein_g": 48,
                "carbs_g": 46,
                "fat_g": 24,
            },
        ],
    },
    {
        "name": "Active Performance 2400",
        "category": "Muscle Gain",
        "base_calories": 2400,
        "macro_split_json": {"protein_pct": 30.0, "carbs_pct": 45.0, "fat_pct": 25.0},
        "water_target_ml": 3500,
        "meals_json": [
            {
                "meal_type": "Breakfast",
                "scheduled_time": "08:00",
                "food_name": "Whole Eggs, Toast & Oatmeal",
                "calories": 580,
                "protein_g": 40,
                "carbs_g": 66,
                "fat_g": 17,
            },
            {
                "meal_type": "Lunch",
                "scheduled_time": "13:00",
                "food_name": "Lean Chicken, Basmati Rice & Dal",
                "calories": 760,
                "protein_g": 58,
                "carbs_g": 90,
                "fat_g": 18,
            },
            {
                "meal_type": "Snack",
                "scheduled_time": "16:30",
                "food_name": "Peanut Butter Smoothie & Whey",
                "calories": 380,
                "protein_g": 32,
                "carbs_g": 42,
                "fat_g": 10,
            },
            {
                "meal_type": "Dinner",
                "scheduled_time": "20:00",
                "food_name": "Salmon, Quinoa & Avocado Bowl",
                "calories": 680,
                "protein_g": 50,
                "carbs_g": 72,
                "fat_g": 22,
            },
        ],
    },
    {
        "name": "Hypertrophy Surplus 2800",
        "category": "Muscle Gain",
        "base_calories": 2800,
        "macro_split_json": {"protein_pct": 28.0, "carbs_pct": 47.0, "fat_pct": 25.0},
        "water_target_ml": 3500,
        "meals_json": [
            {
                "meal_type": "Breakfast",
                "scheduled_time": "08:00",
                "food_name": "Power Oats, Eggs & Berries",
                "calories": 680,
                "protein_g": 46,
                "carbs_g": 82,
                "fat_g": 18,
            },
            {
                "meal_type": "Lunch",
                "scheduled_time": "13:00",
                "food_name": "Double Chicken Rice Bowl & Avocado",
                "calories": 880,
                "protein_g": 66,
                "carbs_g": 102,
                "fat_g": 22,
            },
            {
                "meal_type": "Snack",
                "scheduled_time": "16:30",
                "food_name": "Mass Recovery Shake & Dates",
                "calories": 480,
                "protein_g": 34,
                "carbs_g": 62,
                "fat_g": 11,
            },
            {
                "meal_type": "Dinner",
                "scheduled_time": "20:00",
                "food_name": "Paneer & Grilled Chicken Whole-Wheat Wrap",
                "calories": 760,
                "protein_g": 50,
                "carbs_g": 83,
                "fat_g": 27,
            },
        ],
    },
)


def _safe_float(value: Any) -> float | None:
    try:
        num = float(value)
        return num if isfinite(num) else None
    except (TypeError, ValueError):
        return None


def resolve_gym_zoneinfo(gym: Gym | None = None) -> ZoneInfo | Any:
    """Resolve the gym's IANA ZoneInfo timezone, safely falling back to UTC."""
    raw_tz = getattr(gym, "timezone", None) if gym is not None else None
    if isinstance(raw_tz, str) and raw_tz.strip():
        try:
            return ZoneInfo(raw_tz.strip())
        except (ZoneInfoNotFoundError, ValueError, TypeError):
            pass
    return UTC


def resolve_member_local_now(gym: Gym | None = None, now: datetime | None = None) -> datetime:
    """Return a timezone-aware datetime in the gym's local timezone."""
    current = now or datetime.now(UTC)
    if current.tzinfo is None:
        current = current.replace(tzinfo=UTC)
    return current.astimezone(resolve_gym_zoneinfo(gym))


def resolve_member_local_date(gym: Gym | None = None, now: datetime | None = None) -> date:
    """Return today's calendar date in the gym's local timezone."""
    return resolve_member_local_now(gym=gym, now=now).date()


def normalize_gender_bucket(gender: str | None) -> str:
    """Map raw gender labels into 'male', 'female', or 'neutral' for Mifflin-St Jeor."""
    raw = str(gender or "").strip().lower()
    if raw in {"male", "m", "man"}:
        return "male"
    if raw in {"female", "f", "woman"}:
        return "female"
    return "neutral"


def normalize_macro_split(raw_split: dict[str, Any] | MacroSplitSchema | None) -> MacroSplitSchema:
    """Normalize and validate macro percentage splits (fallback to 30/40/30 on missing/invalid data)."""
    if isinstance(raw_split, MacroSplitSchema):
        return raw_split
    if isinstance(raw_split, dict):
        protein = _safe_float(raw_split.get("protein_pct", raw_split.get("protein")))
        carbs = _safe_float(raw_split.get("carbs_pct", raw_split.get("carbs")))
        fat = _safe_float(raw_split.get("fat_pct", raw_split.get("fat")))
        if protein is not None and carbs is not None and fat is not None:
            try:
                return MacroSplitSchema(protein_pct=protein, carbs_pct=carbs, fat_pct=fat)
            except ValueError:
                pass
    return MacroSplitSchema(**DEFAULT_MACRO_SPLIT)


def calculate_macro_targets_grams(
    total_kcal: int,
    macro_split: dict[str, Any] | MacroSplitSchema | None = None,
) -> MacroGramsSchema:
    """Convert total calorie allowance and macro percentage split into gram targets."""
    if total_kcal < 0:
        raise ValueError("total_kcal must be non-negative.")
    split = normalize_macro_split(macro_split)
    protein_g = max(0, round((total_kcal * (split.protein_pct / 100.0)) / KCAL_PER_GRAM_PROTEIN))
    carbs_g = max(0, round((total_kcal * (split.carbs_pct / 100.0)) / KCAL_PER_GRAM_CARBS))
    fat_g = max(0, round((total_kcal * (split.fat_pct / 100.0)) / KCAL_PER_GRAM_FAT))
    return MacroGramsSchema(protein_g=protein_g, carbs_g=carbs_g, fat_g=fat_g)


def calculate_bmr_mifflin_st_jeor(
    *,
    weight_kg: float,
    height_cm: float,
    age_years: float,
    gender: str | None = None,
) -> float:
    """Compute Basal Metabolic Rate (kcal/day) using the Mifflin-St Jeor equation.

    Male:    (10 * weight_kg) + (6.25 * height_cm) - (5 * age_years) + 5
    Female:  (10 * weight_kg) + (6.25 * height_cm) - (5 * age_years) - 161
    Neutral: (10 * weight_kg) + (6.25 * height_cm) - (5 * age_years) - 78
    """
    if not isfinite(weight_kg) or weight_kg <= 20.0 or weight_kg > 350.0:
        raise ValueError("weight_kg must be a finite number in (20, 350].")
    if not isfinite(height_cm) or height_cm < 100.0 or height_cm > 250.0:
        raise ValueError("height_cm must be a finite number in [100, 250].")
    if not isfinite(age_years) or age_years < 13.0 or age_years > 100.0:
        raise ValueError("age_years must be a finite number in [13, 100].")

    bucket = normalize_gender_bucket(gender)
    gender_offset = 5.0 if bucket == "male" else (-161.0 if bucket == "female" else -78.0)
    return (10.0 * weight_kg) + (6.25 * height_cm) - (5.0 * age_years) + gender_offset


def calculate_baseline_target(
    *,
    weight_kg: float,
    height_cm: float,
    age_years: float,
    gender: str | None = None,
    activity_multiplier: float = SEDENTARY_ACTIVITY_MULTIPLIER,
    used_defaults: list[str] | None = None,
) -> BaselineCalculationResult:
    """Calculate baseline daily calorie target = Mifflin-St Jeor BMR * sedentary multiplier (1.2)."""
    if not isfinite(activity_multiplier) or activity_multiplier < 1.0 or activity_multiplier > 2.5:
        raise ValueError("activity_multiplier must be between 1.0 and 2.5.")

    bmr = calculate_bmr_mifflin_st_jeor(
        weight_kg=weight_kg,
        height_cm=height_cm,
        age_years=age_years,
        gender=gender,
    )
    bmr_kcal = max(900, round(bmr))
    raw_target = round(bmr * activity_multiplier)
    baseline_target_kcal = max(MIN_DAILY_CALORIES, min(MAX_DAILY_CALORIES, raw_target))

    return BaselineCalculationResult(
        bmr_kcal=bmr_kcal,
        baseline_target_kcal=baseline_target_kcal,
        activity_multiplier=activity_multiplier,
        weight_kg=round(weight_kg, 2),
        height_cm=round(height_cm, 2),
        age_years=round(age_years, 2),
        gender_used=normalize_gender_bucket(gender),  # type: ignore[arg-type]
        used_defaults=list(used_defaults or []),
    )


def _extract_age_years(extra: dict[str, Any], reference_date: date) -> float | None:
    dob = extra.get("date_of_birth")
    if isinstance(dob, date) and not isinstance(dob, datetime):
        birth = dob
    elif isinstance(dob, str) and len(dob.strip()) >= 10:
        try:
            birth = date.fromisoformat(dob.strip()[:10])
        except ValueError:
            birth = None
    else:
        birth = None

    if birth is not None:
        years = reference_date.year - birth.year - (
            (reference_date.month, reference_date.day) < (birth.month, birth.day)
        )
        if 13 <= years <= 100:
            return float(years)

    explicit_age = _safe_float(extra.get("age"))
    if explicit_age is not None and 13.0 <= explicit_age <= 100.0:
        return explicit_age
    return None


def calculate_member_baseline(
    member: Member,
    *,
    gym: Gym | None = None,
    reference_date: date | None = None,
    activity_multiplier: float = SEDENTARY_ACTIVITY_MULTIPLIER,
) -> BaselineCalculationResult:
    """Compute a member's Mifflin-St Jeor * 1.2 baseline target from member metadata."""
    extra = member.extra_data if isinstance(getattr(member, "extra_data", None), dict) else {}
    today_local = reference_date or resolve_member_local_date(gym)
    used_defaults: list[str] = []

    raw_weight = _safe_float(extra.get("weight"))
    if raw_weight is not None and 20.0 < raw_weight <= 350.0:
        weight_kg = raw_weight
    else:
        weight_kg = DEFAULT_WEIGHT_KG
        used_defaults.append("weight_kg")

    raw_height = _safe_float(extra.get("height"))
    if raw_height is not None and 100.0 <= raw_height <= 250.0:
        height_cm = raw_height
    else:
        height_cm = DEFAULT_HEIGHT_CM
        used_defaults.append("height_cm")

    parsed_age = _extract_age_years(extra, today_local)
    if parsed_age is not None:
        age_years = parsed_age
    else:
        age_years = DEFAULT_AGE_YEARS
        used_defaults.append("age_years")

    raw_gender = extra.get("gender")
    if normalize_gender_bucket(raw_gender) == "neutral":
        used_defaults.append("gender")

    return calculate_baseline_target(
        weight_kg=weight_kg,
        height_cm=height_cm,
        age_years=age_years,
        gender=raw_gender,
        activity_multiplier=activity_multiplier,
        used_defaults=used_defaults,
    )


def _is_missing_relation_error(exc: Exception) -> bool:
    msg = str(exc).lower()
    return "does not exist" in msg or "undefinedtable" in msg or "no such table" in msg


def select_closest_default_template(
    db: Session,
    gym_id: UUID,
    baseline_kcal: int,
) -> DietPlanTemplate | None:
    """Return the active default DietPlanTemplate for `gym_id` closest to `baseline_kcal`."""
    try:
        if hasattr(db, "begin_nested"):
            with db.begin_nested():
                raw_templates = list(
                    db.scalars(
                        select(DietPlanTemplate).where(
                            DietPlanTemplate.gym_id == gym_id,
                            DietPlanTemplate.is_default.is_(True),
                            DietPlanTemplate.is_active.is_(True),
                        )
                    ).all()
                )
        else:
            raw_templates = list(
                db.scalars(
                    select(DietPlanTemplate).where(
                        DietPlanTemplate.gym_id == gym_id,
                        DietPlanTemplate.is_default.is_(True),
                        DietPlanTemplate.is_active.is_(True),
                    )
                ).all()
            )
    except (ProgrammingError, OperationalError) as exc:
        if _is_missing_relation_error(exc):
            logger.warning("diet_plan_templates table unavailable; skipping template lookup: %s", exc)
            return None
        raise

    templates = [tpl for tpl in raw_templates if isinstance(tpl, DietPlanTemplate)]
    if not templates:
        return None

    # Sort by minimum absolute calorie delta; tie-break toward slightly higher kcal to avoid under-fueling.
    return min(
        templates,
        key=lambda tpl: (
            abs(int(tpl.base_calories) - int(baseline_kcal)),
            -int(tpl.base_calories),
            (tpl.name or "").lower(),
            str(tpl.id),
        ),
    )


def seed_default_templates_for_gym(
    db: Session,
    gym_id: UUID,
    *,
    actor_id: UUID | None = None,
    commit: bool = False,
) -> list[DietPlanTemplate]:
    """Ensure a gym has starter default DietPlanTemplate rows (idempotent by template name)."""
    existing = list(
        db.scalars(
            select(DietPlanTemplate).where(
                DietPlanTemplate.gym_id == gym_id,
                DietPlanTemplate.is_active.is_(True),
            )
        ).all()
    )
    existing_names = {tpl.name.strip().lower() for tpl in existing}
    created: list[DietPlanTemplate] = []

    for spec in DEFAULT_GYM_DIET_TEMPLATES:
        if spec["name"].strip().lower() in existing_names:
            continue
        tpl = DietPlanTemplate(
            gym_id=gym_id,
            name=spec["name"],
            category=spec["category"],
            base_calories=spec["base_calories"],
            macro_split_json=deepcopy(spec["macro_split_json"]),
            meals_json=deepcopy(spec["meals_json"]),
            water_target_ml=spec["water_target_ml"],
            is_default=True,
            created_by=actor_id,
            updated_by=actor_id,
        )
        db.add(tpl)
        created.append(tpl)

    if created:
        db.flush()
        if commit:
            db.commit()
    return existing + created


def is_macro_target_locked(member: Member, daily_log: DailyMemberLog | None = None) -> bool:
    """Resolve whether dynamic workout adjustments are locked (e.g., strict contest prep)."""
    if daily_log is not None and bool(daily_log.macro_target_locked):
        return True
    extra = member.extra_data if isinstance(getattr(member, "extra_data", None), dict) else {}
    return bool(extra.get("macro_target_locked", False))


def recalculate_daily_log_targets(log: DailyMemberLog) -> MacroGramsSchema:
    """Recompute target macro grams on `DailyMemberLog` respecting `macro_target_locked`."""
    effective_total = log.total_target_kcal
    macros = calculate_macro_targets_grams(effective_total, log.macro_split_json)
    log.target_protein_g = macros.protein_g
    log.target_carbs_g = macros.carbs_g
    log.target_fat_g = macros.fat_g
    return macros


def _resolve_active_template_and_plan(
    db: Session,
    member: Member,
    *,
    baseline_kcal: int,
) -> tuple[DietPlan | None, DietPlanTemplate | None]:
    """Find the member's latest active DietPlan and linked (or closest default) DietPlanTemplate."""
    active_plan = db.scalar(
        select(DietPlan)
        .where(
            DietPlan.gym_id == member.gym_id,
            DietPlan.member_id == member.id,
            DietPlan.is_active.is_(True),
        )
        .order_by(DietPlan.created_at.desc())
        .limit(1)
    )
    if not isinstance(active_plan, DietPlan):
        active_plan = None

    template: DietPlanTemplate | None = None
    template_id = getattr(active_plan, "template_id", None) if active_plan is not None else None
    if template_id is not None:
        raw_tpl = db.scalar(
            select(DietPlanTemplate).where(
                DietPlanTemplate.id == template_id,
                DietPlanTemplate.gym_id == member.gym_id,
                DietPlanTemplate.is_active.is_(True),
            )
        )
        template = raw_tpl if isinstance(raw_tpl, DietPlanTemplate) else None
    if template is None:
        template = select_closest_default_template(db, member.gym_id, baseline_kcal)

    return active_plan, template


def get_or_create_daily_member_log(
    db: Session,
    member: Member,
    *,
    gym: Gym | None = None,
    target_date: date | None = None,
    template: DietPlanTemplate | None = None,
    baseline_kcal_override: int | None = None,
    actor_id: UUID | None = None,
) -> DailyMemberLog:
    """Fetch or initialize today's gym-local DailyMemberLog for `member`."""
    resolved_gym = gym
    if resolved_gym is None and hasattr(db, "scalar"):
        raw_gym = db.scalar(select(Gym).where(Gym.id == member.gym_id, Gym.is_active.is_(True)))
        resolved_gym = raw_gym if isinstance(raw_gym, Gym) else None

    log_date = target_date or resolve_member_local_date(resolved_gym)
    raw_existing = db.scalar(
        select(DailyMemberLog).where(
            DailyMemberLog.gym_id == member.gym_id,
            DailyMemberLog.member_id == member.id,
            DailyMemberLog.date == log_date,
            DailyMemberLog.is_active.is_(True),
        )
    )
    existing = raw_existing if isinstance(raw_existing, DailyMemberLog) else None
    if existing is not None:
        return existing

    baseline = calculate_member_baseline(member, gym=resolved_gym, reference_date=log_date)
    active_plan: DietPlan | None = None
    resolved_template = template
    if resolved_template is None:
        active_plan, resolved_template = _resolve_active_template_and_plan(
            db,
            member,
            baseline_kcal=baseline.baseline_target_kcal,
        )

    if baseline_kcal_override is not None and baseline_kcal_override > 0:
        base_target_kcal = int(baseline_kcal_override)
    elif active_plan is not None and int(active_plan.calories_per_day or 0) > 0:
        base_target_kcal = int(active_plan.calories_per_day)
    elif resolved_template is not None and int(resolved_template.base_calories or 0) > 0:
        base_target_kcal = int(resolved_template.base_calories)
    else:
        base_target_kcal = baseline.baseline_target_kcal

    raw_split = (
        getattr(active_plan, "macro_split_json", None)
        or (resolved_template.macro_split_json if resolved_template is not None else None)
        or DEFAULT_MACRO_SPLIT
    )
    split = normalize_macro_split(raw_split)

    water_target = (
        int(resolved_template.water_target_ml)
        if resolved_template is not None and int(resolved_template.water_target_ml or 0) >= 500
        else DEFAULT_WATER_TARGET_ML
    )
    locked = is_macro_target_locked(member)
    initial_macros = calculate_macro_targets_grams(base_target_kcal, split)

    log = DailyMemberLog(
        gym_id=member.gym_id,
        member_id=member.id,
        diet_plan_template_id=resolved_template.id if resolved_template is not None else None,
        date=log_date,
        base_target_kcal=base_target_kcal,
        active_burn_kcal=0,
        food_logged_kcal=0,
        water_logged_ml=0,
        water_target_ml=water_target,
        macro_split_json=split.model_dump(),
        target_protein_g=initial_macros.protein_g,
        target_carbs_g=initial_macros.carbs_g,
        target_fat_g=initial_macros.fat_g,
        logged_protein_g=0,
        logged_carbs_g=0,
        logged_fat_g=0,
        macro_target_locked=locked,
        workout_sessions_completed=0,
        created_by=actor_id,
        updated_by=actor_id,
    )

    try:
        if hasattr(db, "begin_nested"):
            with db.begin_nested():
                db.add(log)
                db.flush()
        else:
            db.add(log)
            if hasattr(db, "flush"):
                db.flush()
    except IntegrityError:
        concurrent = db.scalar(
            select(DailyMemberLog).where(
                DailyMemberLog.gym_id == member.gym_id,
                DailyMemberLog.member_id == member.id,
                DailyMemberLog.date == log_date,
            )
        )
        if concurrent is not None:
            return concurrent
        raise

    return log


def auto_assign_default_diet_plan(
    db: Session,
    member: Member,
    *,
    gym: Gym | None = None,
    actor_id: UUID | None = None,
    reference_date: date | None = None,
    initialize_daily_log: bool = True,
    force: bool = False,
    commit: bool = False,
) -> AutoAssignResult | None:
    """Auto-assign the closest default DietPlanTemplate when a member joins.

    Steps:
    1. Calculate member baseline target via Mifflin-St Jeor BMR * 1.2.
    2. Select the gym's closest active default DietPlanTemplate by base_calories.
    3. Create a member DietPlan linked to that template (skipped if member already has an active plan
       unless `force=True`).
    4. Optionally initialize today's gym-local DailyMemberLog with the baseline target and template split.
    """
    if not hasattr(db, "scalars") or not hasattr(db, "add"):
        return None

    baseline = calculate_member_baseline(member, gym=gym, reference_date=reference_date)
    template = select_closest_default_template(db, member.gym_id, baseline.baseline_target_kcal)
    if template is None:
        return None

    resolved_gym = gym
    if resolved_gym is None and hasattr(db, "scalar"):
        resolved_gym = db.scalar(select(Gym).where(Gym.id == member.gym_id, Gym.is_active.is_(True)))
    if resolved_gym is not None and reference_date is None:
        # Recompute DOB age against gym-local date when gym was resolved lazily.
        baseline = calculate_member_baseline(member, gym=resolved_gym, reference_date=reference_date)
        template = select_closest_default_template(db, member.gym_id, baseline.baseline_target_kcal) or template

    if not force:
        existing_plan = db.scalar(
            select(DietPlan.id).where(
                DietPlan.gym_id == member.gym_id,
                DietPlan.member_id == member.id,
                DietPlan.is_active.is_(True),
            )
        )
        if existing_plan is not None:
            return None

    split = normalize_macro_split(template.macro_split_json)
    plan_meals = deepcopy(template.meals_json) if isinstance(template.meals_json, list) else []
    assigned_plan = DietPlan(
        gym_id=member.gym_id,
        member_id=member.id,
        trainer_id=None,
        template_id=template.id,
        title=template.name,
        category=template.category or "Custom",
        calories_per_day=int(baseline.baseline_target_kcal),
        macro_split_json=split.model_dump(),
        starts_at=reference_date or resolve_member_local_date(resolved_gym),
        meals=plan_meals,
        created_by=actor_id,
        updated_by=actor_id,
    )
    db.add(assigned_plan)
    if hasattr(db, "flush"):
        db.flush()

    daily_log_id: UUID | None = None
    if initialize_daily_log:
        daily_log = get_or_create_daily_member_log(
            db,
            member,
            gym=resolved_gym,
            target_date=reference_date,
            template=template,
            baseline_kcal_override=baseline.baseline_target_kcal,
            actor_id=actor_id,
        )
        daily_log.diet_plan_template_id = template.id
        daily_log.macro_split_json = split.model_dump()
        daily_log.water_target_ml = max(500, int(template.water_target_ml or DEFAULT_WATER_TARGET_ML))
        recalculate_daily_log_targets(daily_log)
        daily_log.updated_by = actor_id
        if hasattr(db, "flush"):
            db.flush()
        daily_log_id = daily_log.id

    if commit:
        db.commit()

    return AutoAssignResult(
        member_id=member.id,
        gym_id=member.gym_id,
        baseline=baseline,
        template_id=template.id,
        template_name=template.name,
        template_base_calories=int(template.base_calories),
        diet_plan_id=assigned_plan.id,
        daily_log_id=daily_log_id,
        assigned_calories=int(baseline.baseline_target_kcal),
    )


def apply_workout_completion_to_nutrition(
    db: Session,
    member: Member,
    *,
    calories_burned: int,
    gym: Gym | None = None,
    completed_at: datetime | None = None,
    actor_id: UUID | None = None,
    water_bonus_ml: int = WORKOUT_WATER_BONUS_ML,
    commit: bool = False,
) -> WorkoutNutritionAdjustmentResult | None:
    """Workout completion hook: credit burned calories and proportionally scale daily macros.

    - Resolves today's date in the gym's local timezone from `completed_at` (or now).
    - Adds `calories_burned` to `DailyMemberLog.active_burn_kcal` and increments
      `workout_sessions_completed`.
    - When `macro_target_locked` is False, proportionally recalculates protein/carbs/fat gram
      targets from `base_target_kcal + active_burn_kcal` using the active template's split, and
      increases `water_target_ml` by `water_bonus_ml` (capped at MAX_WATER_TARGET_ML).
    - When `macro_target_locked` is True (e.g. trainer contest-prep lock), records the workout
      burn for visibility while keeping calorie/macro and water targets pinned.
    """
    if calories_burned < 0:
        raise ValueError("calories_burned must be non-negative.")
    if not hasattr(db, "add") or not hasattr(db, "scalar") or not hasattr(db, "flush"):
        return None

    log_date = resolve_member_local_date(gym=gym, now=completed_at)
    try:
        if hasattr(db, "begin_nested"):
            with db.begin_nested():
                log = get_or_create_daily_member_log(
                    db,
                    member,
                    gym=gym,
                    target_date=log_date,
                    actor_id=actor_id,
                )
        else:
            log = get_or_create_daily_member_log(
                db,
                member,
                gym=gym,
                target_date=log_date,
                actor_id=actor_id,
            )
    except (ProgrammingError, OperationalError) as exc:
        if _is_missing_relation_error(exc):
            logger.warning("daily_member_logs table unavailable; skipping workout nutrition sync: %s", exc)
            return None
        raise

    locked = is_macro_target_locked(member, log)
    log.macro_target_locked = locked
    previous_total = log.total_target_kcal

    burn_added = int(calories_burned)
    log.active_burn_kcal = max(0, int(log.active_burn_kcal or 0)) + burn_added
    log.workout_sessions_completed = max(0, int(log.workout_sessions_completed or 0)) + 1

    water_bonus_applied = 0
    if not locked and burn_added > 0 and water_bonus_ml > 0:
        prev_water = max(500, int(log.water_target_ml or DEFAULT_WATER_TARGET_ML))
        next_water = min(MAX_WATER_TARGET_ML, prev_water + int(water_bonus_ml))
        water_bonus_applied = next_water - prev_water
        log.water_target_ml = next_water

    updated_macros = recalculate_daily_log_targets(log)
    log.updated_by = actor_id
    if hasattr(db, "flush"):
        db.flush()
    if commit:
        db.commit()

    return WorkoutNutritionAdjustmentResult(
        log_id=log.id,
        member_id=member.id,
        gym_id=member.gym_id,
        date=log.date,
        workout_burn_added_kcal=burn_added,
        base_target_kcal=log.base_target_kcal,
        active_burn_kcal=log.active_burn_kcal,
        effective_burn_kcal=log.effective_burn_kcal,
        previous_total_target_kcal=previous_total,
        total_target_kcal=log.total_target_kcal,
        food_logged_kcal=log.food_logged_kcal,
        remaining_kcal=log.remaining_kcal,
        macro_target_locked=log.macro_target_locked,
        water_bonus_added_ml=water_bonus_applied,
        water_target_ml=log.water_target_ml,
        water_logged_ml=log.water_logged_ml,
        target_macros=updated_macros,
        workout_sessions_completed=log.workout_sessions_completed,
    )


def set_member_macro_lock(
    db: Session,
    member: Member,
    *,
    locked: bool,
    gym: Gym | None = None,
    target_date: date | None = None,
    actor_id: UUID | None = None,
    commit: bool = False,
) -> DailyMemberLog:
    """Toggle strict macro target lock (contest prep override) for a member and recalculate the day's log."""
    extra = dict(member.extra_data) if isinstance(getattr(member, "extra_data", None), dict) else {}
    extra["macro_target_locked"] = bool(locked)
    member.extra_data = extra
    member.updated_by = actor_id

    log = get_or_create_daily_member_log(db, member, gym=gym, target_date=target_date, actor_id=actor_id)
    log.macro_target_locked = bool(locked)
    recalculate_daily_log_targets(log)
    log.updated_by = actor_id

    if hasattr(db, "flush"):
        db.flush()
    if commit:
        db.commit()
    return log
