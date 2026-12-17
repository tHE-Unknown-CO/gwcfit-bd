"""Workout-specific, day-wise and date-wise PulseFit Default Meal Plan catalog, resolver & persistence.

Provides 13 dedicated PulseFit default meal plans — one for every workout type in
`default_workouts.DEFAULT_WORKOUT_TYPES` (chest, back, legs, shoulders, arms, core,
cardio, full_body, push, pull, upper_body, lower_body) plus `rest`:

Core rules:
1. If a trainer or gym owner has assigned an active DietPlan covering `target_date`
   (date bounds and optional day/date meal entries), that assigned plan takes full priority.
2. If no trainer/owner DietPlan covers `target_date`, PulseFit automatically serves the
   workout-specific default meal plan matched to that exact day's workout (whether the
   workout is trainer-assigned, a PulseFit default weekly split workout, or a Rest Day),
   scaled to the member's Mifflin-St Jeor baseline + earned workout burn.
3. Both Members and Trainers/Owners can also browse all 13 workout-based PulseFit default
   meal plans and generate/assign a personalized day-wise DietPlan from any workout type.
"""
from __future__ import annotations

from copy import deepcopy
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta, tzinfo
from types import SimpleNamespace
from typing import Any
from uuid import NAMESPACE_URL, UUID, uuid5

from sqlalchemy import select
from sqlalchemy.exc import OperationalError, ProgrammingError
from sqlalchemy.orm import Session

from app.models.gym import Gym
from app.models.member import Member
from app.models.nutrition import DailyMemberLog, DietPlanTemplate
from app.models.plans import DietPlan
from app.models.trainer import Trainer
from app.services.default_workouts import (
    DEFAULT_WORKOUT_TYPES,
    WEEKDAY_SHORT,
    WEEKDAYS_ORDERED,
    default_workout_uuid,
    resolve_member_program,
    resolve_trainer_plan_for_date,
)
from app.services.nutrition_engine import (
    DEFAULT_WATER_TARGET_ML,
    MAX_DAILY_CALORIES,
    MAX_WATER_TARGET_ML,
    MIN_DAILY_CALORIES,
    calculate_macro_targets_grams,
    calculate_member_baseline,
    get_or_create_daily_member_log,
    is_macro_target_locked,
    normalize_macro_split,
    recalculate_daily_log_targets,
)
from app.services.nutrition_reminders import (
    REMINDER_SETTINGS_EXTRA_KEY,
    build_daily_completion_schedule,
    get_member_reminder_settings,
    parse_hhmm,
    split_food_items_for_day,
)
from app.services.workout_metrics import (
    estimate_workout_duration_minutes,
    estimate_workout_energy_kcal,
    extract_day_workout_item,
    parse_completion_local_date,
)

DAILY_NUTRITION_EXTRA_KEY = "daily_nutrition_logs"

WORKOUT_MEAL_KEYS_ORDERED: tuple[str, ...] = (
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
    "rest",
)


def _as_dict(value: Any) -> dict[str, Any]:
    return value if isinstance(value, dict) else {}


def _as_list(value: Any) -> list[Any]:
    return value if isinstance(value, list) else []


def _safe_float(value: Any) -> float | None:
    try:
        num = float(value)
        return num if num == num else None
    except (TypeError, ValueError):
        return None


def _fmt_short_date(d: date) -> str:
    return f"{d.strftime('%b')} {d.day}"


def _week_start_monday(target_date: date) -> date:
    return target_date - timedelta(days=target_date.weekday())


def default_meal_uuid(member_id: UUID, target_date: date) -> UUID:
    """Deterministic UUID per (member, calendar date) for PulseFit default meal plans."""
    return uuid5(NAMESPACE_URL, f"pulsefit:default-meal:{member_id}:{target_date.isoformat()}")


@dataclass(frozen=True)
class DayWorkoutContext:
    target_date: date
    day_name: str
    workout_source: str  # "trainer" | "default" | "rest"
    workout_profile: str  # "strength_heavy" | "cardio_conditioning" | "strength_moderate" | "rest"
    workout_title: str
    workout_uuid: UUID | None
    workout_key: str  # canonical key from WORKOUT_MEAL_KEYS_ORDERED
    estimated_burn_kcal: int
    is_rest_day: bool


@dataclass(frozen=True)
class MealTemplateSpec:
    meal_type: str
    scheduled_time: str
    food_name: str
    quantity: str
    calories: int
    protein_g: float
    carbs_g: float
    fat_g: float
    fiber_g: float = 4.0
    benefit: str = ""
    alternatives: tuple[tuple[str, str], ...] = ()


# Clean fallback same-kcal alternatives by meal slot (used if a meal doesn't specify custom swaps)
_DEFAULT_SLOT_ALTERNATIVES: dict[str, tuple[tuple[str, str], ...]] = {
    "breakfast": (
        ("Poha with Sprouts & Boiled Eggs", "1 plate"),
        ("Paneer Besan Cheela & Curd", "2 cheelas"),
        ("Greek Yogurt Parfait with Oats & Berries", "1 bowl"),
    ),
    "pre-workout": (
        ("Whole-Wheat Toast & Peanut Butter", "1 slice"),
        ("Dates & Roasted Almonds with Black Coffee", "4 dates + 8 almonds"),
        ("Apple Slices with Peanut Butter", "1 apple + 1 tbsp"),
    ),
    "lunch": (
        ("Grilled Paneer, Brown Rice & Dal", "1 bowl"),
        ("Chicken Breast, 2 Rotis & Salad", "1 plate"),
        ("Rajma Chawal & Cucumber Raita", "1 bowl"),
    ),
    "post-workout": (
        ("Whey Protein Shake & Apple", "1 shake"),
        ("Egg White Bhurji & Multigrain Toast", "1 plate"),
        ("Greek Yogurt & Roasted Almonds", "1 bowl"),
    ),
    "snack": (
        ("Sprouted Moong Chaat & Buttermilk", "1 bowl"),
        ("Greek Yogurt, Apple & Walnuts", "1 bowl"),
        ("Roasted Chana & Orange", "1 bowl"),
    ),
    "dinner": (
        ("Tofu Stir-Fry, Quinoa & Greens", "1 bowl"),
        ("Grilled Fish, Sweet Potato & Broccoli", "1 plate"),
        ("Dal Tadka, 2 Phulkas & Paneer Bhurji", "1 plate"),
    ),
}


@dataclass(frozen=True)
class WorkoutMealTemplate:
    workout_key: str
    workout_title: str
    workout_profile: str
    title: str
    category: str
    focus: str
    nutrition_goal: str
    calorie_delta: int
    reference_calories: int
    macro_split: dict[str, float]
    water_target_ml: int
    pre_workout_tip: str
    post_workout_tip: str
    hydration_tip: str
    meals: tuple[MealTemplateSpec, ...]


# =============================================================================
# COMPLETE 13 WORKOUT-SPECIFIC PULSEFIT DEFAULT MEAL PLANS
# One dedicated nutrition template per workout type + Rest & Recovery.
# Every macro_split sums strictly to 100%.
# =============================================================================

DEFAULT_WORKOUT_MEAL_PLANS: dict[str, WorkoutMealTemplate] = {
    "chest": WorkoutMealTemplate(
        workout_key="chest",
        workout_title="Chest Workout",
        workout_profile="strength_heavy",
        title="PulseFit Chest Strength & Recovery Plan",
        category="Muscle Gain",
        focus="Pectoral hypertrophy & pressing power",
        nutrition_goal="High leucine protein + clean pre-press glycogen",
        calorie_delta=200,
        reference_calories=2250,
        macro_split={"protein_pct": 32.0, "carbs_pct": 46.0, "fat_pct": 22.0},
        water_target_ml=3500,
        pre_workout_tip="Eat fast-digesting carbs 45–60 min before benching for strong lockout drive.",
        post_workout_tip="Hit 35–40g lean protein within 60 min to maximize pectoral repair.",
        hydration_tip="Drink 500 ml with electrolytes across pressing sets.",
        meals=(
            MealTemplateSpec("Breakfast", "08:00", "Rolled Oats, Whey Isolate & Sliced Banana", "1 bowl (320g)", 500, 38, 66, 9, 7, "Sustained morning glycogen"),
            MealTemplateSpec("Pre-Workout", "11:30", "Sourdough Toast with Peanut Butter & Honey", "2 slices", 330, 12, 48, 10, 4, "Bench press energy"),
            MealTemplateSpec("Lunch", "13:30", "Grilled Chicken Breast, Basmati Rice & Steamed Broccoli", "360g plate", 650, 56, 74, 13, 6, "Peak muscle protein synthesis"),
            MealTemplateSpec("Post-Workout", "17:30", "Greek Yogurt Bowl with Blueberries & Chia", "250g bowl", 260, 26, 28, 5, 5, "Fast amino recovery"),
            MealTemplateSpec("Dinner", "20:30", "Herb Paneer Tikka, Quinoa & Sautéed Spinach", "320g bowl", 510, 42, 44, 18, 6, "Overnight slow-release protein"),
        ),
    ),
    "back": WorkoutMealTemplate(
        workout_key="back",
        workout_title="Back Workout",
        workout_profile="strength_heavy",
        title="PulseFit Back Power & Thickness Plan",
        category="Muscle Gain",
        focus="Lat width, rowing stamina & posterior chain repair",
        nutrition_goal="Iron-rich protein + complex carbs for high pulling volume",
        calorie_delta=220,
        reference_calories=2300,
        macro_split={"protein_pct": 33.0, "carbs_pct": 45.0, "fat_pct": 22.0},
        water_target_ml=3500,
        pre_workout_tip="Pair oats or dates with black coffee 45 min before heavy rows & pull-ups.",
        post_workout_tip="Refill depleted lat/rhomboid glycogen with rice + lean poultry or paneer.",
        hydration_tip="Sip water between heavy compound pulling sets to avoid grip fatigue.",
        meals=(
            MealTemplateSpec("Breakfast", "08:00", "Whole Eggs & Egg Whites Scramble with Multigrain Toast", "4 eggs + 2 toast", 490, 38, 46, 16, 6, "Complete amino profile"),
            MealTemplateSpec("Pre-Workout", "11:30", "Banana, 3 Medjool Dates & Roasted Almonds", "1 serving", 310, 8, 50, 9, 5, "Heavy pulling fuel"),
            MealTemplateSpec("Lunch", "13:30", "Lean Chicken Curry, Brown Rice & Moong Dal", "380g bowl", 680, 56, 80, 14, 8, "Iron + protein + complex carbs"),
            MealTemplateSpec("Post-Workout", "17:30", "Whey Protein Shake & 2 Rice Cakes", "1 shake + 2 cakes", 280, 32, 32, 3, 2, "Immediate post-pull recovery"),
            MealTemplateSpec("Dinner", "20:30", "Grilled Salmon/Tofu, Sweet Potato & Asparagus", "330g plate", 540, 46, 46, 18, 6, "Anti-inflammatory omega-3 repair"),
        ),
    ),
    "legs": WorkoutMealTemplate(
        workout_key="legs",
        workout_title="Legs & Glutes Workout",
        workout_profile="strength_heavy",
        title="PulseFit Leg Day Glycogen & Glute Fuel",
        category="Muscle Gain",
        focus="Quad, hamstring & glute power under heavy load",
        nutrition_goal="Highest carb & hydration day of the week to fuel squats & RDLs",
        calorie_delta=300,
        reference_calories=2450,
        macro_split={"protein_pct": 30.0, "carbs_pct": 50.0, "fat_pct": 20.0},
        water_target_ml=4000,
        pre_workout_tip="Front-load 60–70g complex carbs 60–90 min before squats to sustain output.",
        post_workout_tip="Combine fast carbs + 40g protein post-leg day to dramatically cut DOMS.",
        hydration_tip="Target 4.0 L today with potassium-rich foods (banana, sweet potato, coconut water).",
        meals=(
            MealTemplateSpec("Breakfast", "08:00", "Power Oats, Whey Scoop, Banana & Flaxseeds", "350g bowl", 560, 40, 78, 10, 8, "Deep muscle glycogen loading"),
            MealTemplateSpec("Pre-Workout", "11:30", "Sweet Potato Mash & Boiled Egg Whites with Salt", "220g + 3 whites", 350, 18, 62, 3, 6, "Squat & RDL stamina"),
            MealTemplateSpec("Lunch", "13:30", "Double Chicken/Paneer Basmati Rice Bowl & Roasted Peppers", "400g bowl", 720, 58, 92, 13, 6, "Peak post-squat refuel"),
            MealTemplateSpec("Post-Workout", "17:30", "Coconut Water, Whey Shake & Mixed Fruit", "1 shake + bowl", 310, 30, 44, 2, 4, "Electrolyte & glycogen restore"),
            MealTemplateSpec("Dinner", "20:30", "Whole-Wheat Pasta with Lean Turkey/Tofu & Spinach", "350g bowl", 510, 40, 62, 11, 7, "Overnight lower-body rebuild"),
        ),
    ),
    "shoulders": WorkoutMealTemplate(
        workout_key="shoulders",
        workout_title="Shoulders Workout",
        workout_profile="strength_moderate",
        title="PulseFit Shoulder Stability & Lean Fuel",
        category="Maintenance",
        focus="Deltoid strength, joint health & clean energy",
        nutrition_goal="High lean protein + omega-3 joint support + balanced carbs",
        calorie_delta=100,
        reference_calories=2100,
        macro_split={"protein_pct": 33.0, "carbs_pct": 40.0, "fat_pct": 27.0},
        water_target_ml=3000,
        pre_workout_tip="Light carb + protein snack 45 min before overhead presses keeps focus sharp.",
        post_workout_tip="Include omega-3 rich fish, walnuts, or chia for rotator cuff joint recovery.",
        hydration_tip="Consistent 3.0 L across the day prevents overhead fatigue.",
        meals=(
            MealTemplateSpec("Breakfast", "08:00", "Spinach & Mushroom 3-Egg Omelette with 2 Multigrain Toast", "300g plate", 470, 34, 44, 17, 5, "Joint & muscle support"),
            MealTemplateSpec("Pre-Workout", "11:30", "Apple Slices with Almond Butter", "1 apple + 20g", 240, 6, 30, 11, 5, "Steady overhead press fuel"),
            MealTemplateSpec("Lunch", "13:30", "Grilled Chicken, Sweet Potato & Mixed Greens", "350g plate", 600, 52, 62, 15, 7, "Lean protein + beta-carotene"),
            MealTemplateSpec("Post-Workout", "17:30", "Greek Yogurt, Whey Scoop & Walnuts", "220g bowl", 320, 32, 18, 13, 3, "Omega-3 + leucine recovery"),
            MealTemplateSpec("Dinner", "20:30", "Paneer Bhurji, 2 Whole-Wheat Phulkas & Cucumber Raita", "320g plate", 470, 38, 46, 14, 6, "Balanced evening repair"),
        ),
    ),
    "arms": WorkoutMealTemplate(
        workout_key="arms",
        workout_title="Arms Workout (Biceps & Triceps)",
        workout_profile="strength_moderate",
        title="PulseFit Arm Pump & Hypertrophy Plan",
        category="Muscle Gain",
        focus="Bicep & tricep pump, blood flow & rapid recovery",
        nutrition_goal="Nitric-oxide friendly foods + targeted pre/post carbs & lean protein",
        calorie_delta=120,
        reference_calories=2150,
        macro_split={"protein_pct": 33.0, "carbs_pct": 43.0, "fat_pct": 24.0},
        water_target_ml=3250,
        pre_workout_tip="Beetroot or pomegranate + clean carbs 45 min pre-session boosts vascularity & pump.",
        post_workout_tip="Fast-digesting protein + fruit right after isolation sets maximizes arm fullness.",
        hydration_tip="Muscles are ~75% water — hit 3.25 L for peak cell volumization.",
        meals=(
            MealTemplateSpec("Breakfast", "08:00", "High-Protein Besan & Paneer Cheela with Curd", "3 cheelas + curd", 480, 34, 52, 14, 7, "Clean protein & slow carbs"),
            MealTemplateSpec("Pre-Workout", "11:30", "Beetroot Pomegranate Juice & 2 Rice Cakes", "250ml + 2 cakes", 230, 5, 48, 2, 3, "Natural nitric-oxide arm pump"),
            MealTemplateSpec("Lunch", "13:30", "Lemon Herb Grilled Chicken/Fish, Brown Rice & Green Beans", "360g plate", 620, 52, 66, 15, 6, "Hypertrophy anchor meal"),
            MealTemplateSpec("Post-Workout", "17:30", "Whey Isolate Smoothie with Mango & Chia", "350ml glass", 300, 32, 34, 4, 4, "Rapid amino delivery"),
            MealTemplateSpec("Dinner", "20:30", "Tofu & Lentil Quinoa Bowl with Roasted Zucchini", "340g bowl", 520, 42, 52, 15, 8, "High-protein recovery dinner"),
        ),
    ),
    "core": WorkoutMealTemplate(
        workout_key="core",
        workout_title="Core & Abs Workout",
        workout_profile="strength_moderate",
        title="PulseFit Core Definition & Light Recovery",
        category="Weight Loss",
        focus="Lean midsection, zero bloat & crisp abdominal tone",
        nutrition_goal="High lean protein + gut-friendly digestion + controlled carbs",
        calorie_delta=50,
        reference_calories=1950,
        macro_split={"protein_pct": 35.0, "carbs_pct": 38.0, "fat_pct": 27.0},
        water_target_ml=3000,
        pre_workout_tip="Keep pre-core meals light and low-volume 60 min before planks & leg raises.",
        post_workout_tip="Lean protein + fermented curd/buttermilk supports gut health and flat core.",
        hydration_tip="3.0 L water flushes excess sodium and supports lean definition.",
        meals=(
            MealTemplateSpec("Breakfast", "08:00", "Egg White & Veggie Omelette with 1 Avocado Toast", "4 whites + 1 toast", 410, 32, 34, 16, 6, "Light, protein-dense start"),
            MealTemplateSpec("Pre-Workout", "11:30", "Green Tea, Kiwi & 15g Roasted Pumpkin Seeds", "1 serving", 180, 7, 18, 9, 4, "Zero-bloat pre-core energy"),
            MealTemplateSpec("Lunch", "13:30", "Grilled Chicken/Paneer Cucumber Quinoa Power Bowl", "340g bowl", 560, 50, 52, 16, 7, "Clean protein & steady carbs"),
            MealTemplateSpec("Post-Workout", "17:30", "Spiced Buttermilk & Sprouted Moong Chaat", "250ml + 130g", 260, 20, 34, 4, 7, "Probiotic + plant protein"),
            MealTemplateSpec("Dinner", "20:00", "Baked Lemon Fish/Tofu with Steamed Greens & Millet", "320g plate", 540, 48, 46, 17, 6, "Clean, lean overnight recovery"),
        ),
    ),
    "cardio": WorkoutMealTemplate(
        workout_key="cardio",
        workout_title="Cardio & Conditioning Workout",
        workout_profile="cardio_conditioning",
        title="PulseFit Cardio Endurance & Electrolyte Fuel",
        category="Weight Loss",
        focus="Aerobic output, HIIT stamina & rapid electrolyte replenishment",
        nutrition_goal="Sustained complex carbs + fast pre-cardio glucose + 3.75 L hydration",
        calorie_delta=150,
        reference_calories=2150,
        macro_split={"protein_pct": 28.0, "carbs_pct": 50.0, "fat_pct": 22.0},
        water_target_ml=3750,
        pre_workout_tip="Take easily digestible fruit + coconut water 30–45 min before intervals.",
        post_workout_tip="Replenish glycogen + electrolytes within 45 min to prevent afternoon energy crash.",
        hydration_tip="Drink 3.75 L with a pinch of sea salt or electrolytes to offset sweat loss.",
        meals=(
            MealTemplateSpec("Breakfast", "08:00", "Berry Protein Oatmeal with Chia & Cinnamon", "320g bowl", 470, 30, 64, 10, 8, "Sustained endurance carbs"),
            MealTemplateSpec("Pre-Workout", "11:00", "Ripe Banana & Coconut Water Electrolyte Mix", "1 banana + 300ml", 230, 3, 52, 1, 3, "Instant aerobic fuel"),
            MealTemplateSpec("Lunch", "13:30", "Tandoori Chicken/Tofu Whole-Wheat Wraps with Mint Curd", "2 wraps", 610, 48, 66, 16, 7, "Balanced post-cardio refuel"),
            MealTemplateSpec("Snack", "16:30", "Roasted Chana, Orange & Handful of Almonds", "80g + 1 fruit", 310, 15, 42, 9, 7, "Potassium + steady fiber"),
            MealTemplateSpec("Dinner", "20:00", "Grilled Fish/Paneer, Millet Khichdi & Stir-Fry Veg", "340g bowl", 530, 42, 54, 16, 6, "Light glycogen replenishment"),
        ),
    ),
    "full_body": WorkoutMealTemplate(
        workout_key="full_body",
        workout_title="Full Body Foundation Workout",
        workout_profile="strength_heavy",
        title="PulseFit Full Body Foundation Plan",
        category="Maintenance",
        focus="Multi-joint compound recovery across upper & lower body",
        nutrition_goal="Well-rounded 31/45/24 split for total-body strength & mobility",
        calorie_delta=180,
        reference_calories=2200,
        macro_split={"protein_pct": 31.0, "carbs_pct": 45.0, "fat_pct": 24.0},
        water_target_ml=3500,
        pre_workout_tip="Balanced carb + light protein meal 60 min prior powers goblet squats & presses.",
        post_workout_tip="Whole-food plate with protein, grains & colorful veggies accelerates full-body repair.",
        hydration_tip="Keep water handy throughout all 6 multi-joint movements (3.5 L target).",
        meals=(
            MealTemplateSpec("Breakfast", "08:00", "Moong Dal Chilla with Low-Fat Paneer & Fruit", "3 chillas + fruit", 480, 34, 56, 12, 7, "Balanced total-body start"),
            MealTemplateSpec("Pre-Workout", "11:30", "Oat & Whey Energy Bar with Black Coffee", "1 bar (65g)", 290, 16, 40, 7, 4, "Multi-joint workout drive"),
            MealTemplateSpec("Lunch", "13:30", "Grilled Chicken/Tofu, Brown Rice, Dal & Cucumber Salad", "380g thali", 650, 50, 76, 15, 8, "Complete macro & micronutrient plate"),
            MealTemplateSpec("Post-Workout", "17:30", "Cottage Cheese Bowl with Pineapple & Pumpkin Seeds", "220g bowl", 270, 26, 26, 7, 4, "Digestive enzymes + protein"),
            MealTemplateSpec("Dinner", "20:30", "Herb Fish/Paneer, Roasted Sweet Potato & Broccoli", "330g plate", 510, 42, 46, 17, 6, "Restorative full-body dinner"),
        ),
    ),
    "push": WorkoutMealTemplate(
        workout_key="push",
        workout_title="Push Workout (Chest, Shoulders & Triceps)",
        workout_profile="strength_heavy",
        title="PulseFit Upper Push Hypertrophy Plan",
        category="Muscle Gain",
        focus="Heavy chest, anterior delt & tricep compound output",
        nutrition_goal="High-energy pre-press carbs + 32% protein for upper push growth",
        calorie_delta=220,
        reference_calories=2300,
        macro_split={"protein_pct": 32.0, "carbs_pct": 46.0, "fat_pct": 22.0},
        water_target_ml=3500,
        pre_workout_tip="Load clean carbs 60 min prior so incline press & shoulder press stay explosive.",
        post_workout_tip="Pair 35–40g fast protein with carbs after tricep finishers for optimal hypertrophy.",
        hydration_tip="Target 3.5 L across the day to support pressing strength.",
        meals=(
            MealTemplateSpec("Breakfast", "08:00", "Whey Protein Pancakes with Berries & Maple Drizzle", "3 pancakes", 520, 40, 66, 10, 6, "Anabolic morning kickstart"),
            MealTemplateSpec("Pre-Workout", "11:30", "Whole-Wheat Toast with Almond Butter & Banana", "2 slices", 330, 11, 50, 10, 5, "Explosive pressing glycogen"),
            MealTemplateSpec("Lunch", "13:30", "Herb Grilled Chicken, Jasmine Rice & Green Peas", "380g bowl", 670, 56, 78, 13, 6, "Post-push growth fuel"),
            MealTemplateSpec("Post-Workout", "17:30", "Greek Yogurt, Whey Scoop & Pomegranate", "240g bowl", 270, 30, 28, 4, 4, "Fast tricep & delt repair"),
            MealTemplateSpec("Dinner", "20:30", "Grilled Paneer/Salmon, Quinoa & Bell Peppers", "330g plate", 510, 42, 44, 18, 6, "Slow-digesting recovery meal"),
        ),
    ),
    "pull": WorkoutMealTemplate(
        workout_key="pull",
        workout_title="Pull Workout (Back, Rear Delts & Biceps)",
        workout_profile="strength_heavy",
        title="PulseFit Upper Pull Strength & Repair",
        category="Muscle Gain",
        focus="Back thickness, grip endurance & bicep hypertrophy",
        nutrition_goal="33% protein + B-vitamin & iron-rich carbs for heavy pulling",
        calorie_delta=220,
        reference_calories=2300,
        macro_split={"protein_pct": 33.0, "carbs_pct": 45.0, "fat_pct": 22.0},
        water_target_ml=3500,
        pre_workout_tip="Eat steady complex carbs 60 min before deadlifts/rows to keep back tension high.",
        post_workout_tip="Rich protein + carb dinner supports deep CNS & lat recovery.",
        hydration_tip="3.5 L water + electrolytes maintains grip and pulling stamina.",
        meals=(
            MealTemplateSpec("Breakfast", "08:00", "4-Egg Vegetable Bhurji with 2 Multigrain Rotis", "320g plate", 500, 38, 48, 17, 6, "Iron & amino-rich start"),
            MealTemplateSpec("Pre-Workout", "11:30", "Oat Smoothie with Banana & Pinch of Salt", "350ml glass", 310, 14, 52, 5, 5, "Sustained pulling power"),
            MealTemplateSpec("Lunch", "13:30", "Lean Chicken/Soya Pulao with Mint Raita & Spinach", "390g bowl", 680, 58, 78, 14, 7, "High-protein hypertrophy plate"),
            MealTemplateSpec("Post-Workout", "17:30", "Whey Isolate Shake & Roasted Makhana", "1 shake + 35g", 280, 30, 30, 4, 3, "Crisp post-pull recovery"),
            MealTemplateSpec("Dinner", "20:30", "Garlic Herb Fish/Tofu, Sweet Potato & Sautéed Beans", "330g plate", 530, 46, 48, 16, 6, "Restorative evening fuel"),
        ),
    ),
    "upper_body": WorkoutMealTemplate(
        workout_key="upper_body",
        workout_title="Upper Body Workout",
        workout_profile="strength_heavy",
        title="PulseFit Upper Body Strength Fuel",
        category="Muscle Gain",
        focus="Combined chest, back, shoulder & arm session recovery",
        nutrition_goal="High protein + moderate-high carbs for balanced push/pull volume",
        calorie_delta=200,
        reference_calories=2250,
        macro_split={"protein_pct": 32.0, "carbs_pct": 45.0, "fat_pct": 23.0},
        water_target_ml=3500,
        pre_workout_tip="Combine oats or rice with light protein 60 min prior for dual push/pull endurance.",
        post_workout_tip="Aim for 40g protein + 65g carbs at your main post-workout meal.",
        hydration_tip="Hit 3.5 L daily across upper body training sessions.",
        meals=(
            MealTemplateSpec("Breakfast", "08:00", "Oats, Whey Protein, Walnuts & Apple Bowl", "320g bowl", 510, 38, 60, 13, 7, "Upper torso strength fuel"),
            MealTemplateSpec("Pre-Workout", "11:30", "Peanut Butter & Banana Whole-Wheat Sandwich", "1 sandwich", 320, 12, 46, 10, 5, "Balanced push/pull stamina"),
            MealTemplateSpec("Lunch", "13:30", "Grilled Chicken/Paneer, Jeera Rice & Mixed Dal", "380g bowl", 660, 54, 76, 14, 7, "Complete protein & glycogen"),
            MealTemplateSpec("Post-Workout", "17:30", "Greek Yogurt & Mixed Berry Whey Parfait", "240g bowl", 260, 28, 26, 4, 4, "Quick post-session synthesis"),
            MealTemplateSpec("Dinner", "20:30", "Grilled Fish/Tofu Quinoa Salad with Olive Oil", "330g bowl", 500, 44, 44, 16, 6, "Clean overnight muscle repair"),
        ),
    ),
    "lower_body": WorkoutMealTemplate(
        workout_key="lower_body",
        workout_title="Lower Body Workout",
        workout_profile="strength_heavy",
        title="PulseFit Lower Body Power & Mobility Fuel",
        category="Muscle Gain",
        focus="Lower body strength, hip power & joint mobility",
        nutrition_goal="High glycogen + potassium/magnesium recovery for heavy leg work",
        calorie_delta=280,
        reference_calories=2400,
        macro_split={"protein_pct": 30.0, "carbs_pct": 49.0, "fat_pct": 21.0},
        water_target_ml=3750,
        pre_workout_tip="Fuel up with slow carbs + hydration 60–90 min before squats & lunges.",
        post_workout_tip="Replenish glycogen + electrolytes right after training to speed leg recovery.",
        hydration_tip="Target 3.75 L with magnesium/potassium rich greens & coconut water.",
        meals=(
            MealTemplateSpec("Breakfast", "08:00", "High-Protein Vegetable Poha with Sprouts & Boiled Eggs", "340g plate", 520, 34, 68, 12, 7, "Sustained leg-day glucose"),
            MealTemplateSpec("Pre-Workout", "11:30", "Roasted Sweet Potato & Banana", "250g serving", 330, 6, 74, 1, 7, "Potassium + heavy lift drive"),
            MealTemplateSpec("Lunch", "13:30", "Grilled Chicken/Tofu Rice Bowl with Black Beans & Salsa", "400g bowl", 700, 56, 86, 14, 9, "High-carb lower body rebuild"),
            MealTemplateSpec("Post-Workout", "17:30", "Whey Shake with Coconut Water & Dates", "1 shake + 2 dates", 300, 28, 42, 2, 3, "Electrolyte & glycogen boost"),
            MealTemplateSpec("Dinner", "20:30", "Paneer & Grilled Veggie Whole-Wheat Wraps", "2 wraps", 550, 44, 54, 17, 7, "Complete recovery dinner"),
        ),
    ),
    "rest": WorkoutMealTemplate(
        workout_key="rest",
        workout_title="Rest & Active Recovery",
        workout_profile="rest",
        title="PulseFit Rest & Active Recovery Plan",
        category="Maintenance",
        focus="Deep muscle synthesis, hormone balance & inflammation reduction",
        nutrition_goal="Lower carbs, steady 35% protein & omega-3 healthy fats on off-days",
        calorie_delta=0,
        reference_calories=1950,
        macro_split={"protein_pct": 35.0, "carbs_pct": 30.0, "fat_pct": 35.0},
        water_target_ml=2750,
        pre_workout_tip="No heavy lifting today — enjoy light walking, stretching, and mobility work.",
        post_workout_tip="Keep protein evenly spaced across 4–5 meals so muscles rebuild all day.",
        hydration_tip="Drink 2.75 L water + herbal tea to flush lactic acid and reduce soreness.",
        meals=(
            MealTemplateSpec("Breakfast", "08:30", "Avocado & 3-Egg Vegetable Frittata", "280g plate", 470, 32, 16, 30, 6, "Healthy fats & hormone support"),
            MealTemplateSpec("Snack", "11:30", "Mixed Berries with 20g Walnuts & Flaxseeds", "180g bowl", 240, 7, 20, 15, 6, "Antioxidant anti-inflammatory snack"),
            MealTemplateSpec("Lunch", "13:30", "Grilled Salmon/Paneer Caesar Bowl with Olive Oil", "340g bowl", 560, 48, 28, 27, 7, "Omega-3 deep recovery"),
            MealTemplateSpec("Snack", "16:30", "Greek Yogurt, Chia Seeds & Whey Scoop", "220g bowl", 290, 34, 16, 9, 4, "Steady afternoon amino pulse"),
            MealTemplateSpec("Dinner", "20:00", "Herb Chicken/Tofu Stir-Fry with Zucchini, Broccoli & Quinoa", "340g bowl", 390, 46, 34, 8, 7, "Light, clean overnight repair"),
        ),
    ),
}


def infer_workout_key(
    *,
    workout_key: str | None = None,
    title: str = "",
    goal: str = "",
    category: str = "",
    is_rest_day: bool = False,
) -> str:
    """Map an explicit workout_key or trainer workout title/goal/category to one of the 13 canonical keys."""
    if is_rest_day:
        return "rest"
    direct = (workout_key or "").strip().lower()
    if direct in DEFAULT_WORKOUT_MEAL_PLANS:
        return direct

    haystack = f"{title} {goal} {category}".lower()
    if any(tok in haystack for tok in ("rest", "recovery day", "off day")):
        return "rest"
    if any(tok in haystack for tok in ("cardio", "hiit", "run", "cycling", "endurance", "conditioning")):
        return "cardio"
    if "lower body" in haystack or "lower_body" in haystack:
        return "lower_body"
    if "upper body" in haystack or "upper_body" in haystack:
        return "upper_body"
    if "full body" in haystack or "full_body" in haystack:
        return "full_body"
    if any(tok in haystack for tok in ("leg", "glute", "squat", "quad", "hamstring", "calf")):
        return "legs"
    if "push" in haystack:
        return "push"
    if "pull" in haystack:
        return "pull"
    if any(tok in haystack for tok in ("chest", "pec", "bench")):
        return "chest"
    if any(tok in haystack for tok in ("back", "lat", "row", "deadlift")):
        return "back"
    if any(tok in haystack for tok in ("shoulder", "delt", "overhead")):
        return "shoulders"
    if any(tok in haystack for tok in ("arm", "bicep", "tricep")):
        return "arms"
    if any(tok in haystack for tok in ("core", "abs", "plank")):
        return "core"
    return "full_body"


def classify_workout_profile(
    *,
    workout_key: str | None = None,
    title: str = "",
    goal: str = "",
    category: str = "",
    is_rest_day: bool = False,
) -> str:
    """Classify a scheduled workout into one of 4 nutrition profiles."""
    key = infer_workout_key(
        workout_key=workout_key,
        title=title,
        goal=goal,
        category=category,
        is_rest_day=is_rest_day,
    )
    return DEFAULT_WORKOUT_MEAL_PLANS[key].workout_profile


def resolve_workout_context_for_date(
    *,
    member: Member,
    trainer_workouts: list[Any],
    target_date: date,
) -> DayWorkoutContext:
    """Determine what workout (trainer-assigned, PulseFit default, or Rest) applies on `target_date`."""
    day_name = WEEKDAYS_ORDERED[target_date.weekday()]
    extra = _as_dict(getattr(member, "extra_data", None))
    weight_kg = _safe_float(extra.get("weight"))

    trainer_plan, _prio = resolve_trainer_plan_for_date(trainer_workouts, target_date)
    if trainer_plan is not None:
        sessions = [s for s in _as_list(getattr(trainer_plan, "sessions", None)) if isinstance(s, dict)]
        today_item = extract_day_workout_item(sessions, target_date)
        duration = estimate_workout_duration_minutes(
            today_workout=today_item,
            sessions=sessions,
            is_assigned_today=True,
        )
        est_burn = estimate_workout_energy_kcal(
            duration_minutes=duration,
            today_workout=today_item,
            level=getattr(trainer_plan, "level", None),
            goal=getattr(trainer_plan, "goal", None),
            weight_kg=weight_kg,
        )
        title = str(getattr(trainer_plan, "title", None) or "Trainer Workout")
        goal = str(getattr(trainer_plan, "goal", None) or "")
        category = str(getattr(trainer_plan, "category", None) or "")
        inferred_key = infer_workout_key(title=title, goal=goal, category=category)
        profile = DEFAULT_WORKOUT_MEAL_PLANS[inferred_key].workout_profile
        return DayWorkoutContext(
            target_date=target_date,
            day_name=day_name,
            workout_source="trainer",
            workout_profile=profile,
            workout_title=title,
            workout_uuid=getattr(trainer_plan, "id", None),
            workout_key=inferred_key,
            estimated_burn_kcal=est_burn,
            is_rest_day=(inferred_key == "rest"),
        )

    program, _reason, _rec_key = resolve_member_program(member)
    workout_key = program.schedule_by_day.get(day_name)
    if not workout_key or workout_key not in DEFAULT_WORKOUT_TYPES:
        return DayWorkoutContext(
            target_date=target_date,
            day_name=day_name,
            workout_source="rest",
            workout_profile="rest",
            workout_title="Rest & Active Recovery",
            workout_uuid=None,
            workout_key="rest",
            estimated_burn_kcal=0,
            is_rest_day=True,
        )

    tpl = DEFAULT_WORKOUT_TYPES[workout_key]
    est_burn = estimate_workout_energy_kcal(
        duration_minutes=tpl.duration_minutes,
        today_workout=None,
        level=tpl.level,
        goal=tpl.goal,
        weight_kg=weight_kg,
    )
    resolved_key = infer_workout_key(
        workout_key=workout_key,
        title=tpl.title,
        goal=tpl.goal,
        category=tpl.category,
    )
    return DayWorkoutContext(
        target_date=target_date,
        day_name=day_name,
        workout_source="default",
        workout_profile=DEFAULT_WORKOUT_MEAL_PLANS[resolved_key].workout_profile,
        workout_title=tpl.title,
        workout_uuid=default_workout_uuid(member.id, program.key, workout_key),
        workout_key=resolved_key,
        estimated_burn_kcal=est_burn,
        is_rest_day=False,
    )


def _is_auto_assigned_template_plan(plan: Any) -> bool:
    """Return True if `plan` is a system auto-assigned template DietPlan row."""
    return getattr(plan, "template_id", None) is not None


def _is_pulsefit_default_db_plan(plan: Any) -> bool:
    """Return True if `plan` is a PulseFit-generated default or auto-assigned plan."""
    if getattr(plan, "is_default_plan", False):
        return True
    if _is_auto_assigned_template_plan(plan):
        return True
    if getattr(plan, "trainer_id", None) is not None:
        return False
    for item in _as_list(getattr(plan, "meals", None)):
        if not isinstance(item, dict):
            continue
        if item.get("is_pulsefit_default_generated"):
            return True
        food_id = str(item.get("food_id") or "").strip().upper()
        if food_id.startswith("PF-"):
            return True
    return False


def can_member_delete_diet_plan(plan: Any, member: Member) -> bool:
    """Return True if the member is allowed to delete/dismiss `plan` (default or personal plans only)."""
    if getattr(plan, "is_default_plan", False):
        return True
    if _is_auto_assigned_template_plan(plan):
        return True
    return not _is_trainer_assigned_diet_plan(plan, member)


def set_default_meal_plan_dismissed(
    member: Member,
    target_date: date,
    *,
    dismissed: bool,
    actor_id: UUID | None = None,
) -> None:
    """Persist whether the member deleted/dismissed the PulseFit default meal plan for `target_date`."""
    date_iso = target_date.isoformat()
    extra = dict(_as_dict(getattr(member, "extra_data", None)))
    logs_map = dict(_as_dict(extra.get(DAILY_NUTRITION_EXTRA_KEY)))
    day_entry = dict(_as_dict(logs_map.get(date_iso)))
    day_entry["default_plan_dismissed"] = bool(dismissed)
    if not dismissed:
        day_entry["removed_default_foods"] = []
    day_entry["updated_at"] = datetime.now(UTC).isoformat()
    logs_map[date_iso] = day_entry
    if len(logs_map) > 90:
        for old_key in sorted(logs_map.keys())[:-90]:
            logs_map.pop(old_key, None)
    extra[DAILY_NUTRITION_EXTRA_KEY] = logs_map
    member.extra_data = extra
    if actor_id is not None:
        member.updated_by = actor_id


def _is_trainer_assigned_diet_plan(plan: DietPlan, member: Member) -> bool:
    """Distinguish trainer/owner-assigned DietPlans from member self-created or PulseFit default plans."""
    if getattr(plan, "is_default_plan", False):
        return False
    if _is_auto_assigned_template_plan(plan):
        return False
    if getattr(plan, "trainer_id", None) is not None:
        return True
    created_by = getattr(plan, "created_by", None)
    member_user_id = getattr(member, "user_id", None)
    if created_by is not None and member_user_id is not None and created_by != member_user_id:
        return True
    category = str(getattr(plan, "category", "") or "").strip()
    if category and category.lower() != "custom":
        return True
    return False


def _coerce_plan_date(value: Any) -> date | None:
    if isinstance(value, datetime):
        return value.date()
    if isinstance(value, date):
        return value
    if isinstance(value, str) and value.strip():
        try:
            return date.fromisoformat(value.strip()[:10])
        except ValueError:
            return None
    return None


def diet_plan_date_ranges_overlap(primary_plan: Any, candidate_plan: Any) -> bool:
    """Return True when `primary_plan` covers any active date of `candidate_plan`."""
    p_start = _coerce_plan_date(getattr(primary_plan, "starts_at", None))
    p_end = _coerce_plan_date(getattr(primary_plan, "ends_at", None))
    c_start = _coerce_plan_date(getattr(candidate_plan, "starts_at", None))
    c_end = _coerce_plan_date(getattr(candidate_plan, "ends_at", None))

    if p_start is not None and c_end is not None and p_start > c_end:
        return False
    if c_start is not None and p_end is not None and c_start > p_end:
        return False

    if c_start is not None and c_end is not None and (c_end - c_start).days <= 31:
        span_days = max(0, (c_end - c_start).days)
        for offset in range(span_days + 1):
            probe = c_start + timedelta(days=offset)
            if is_diet_plan_active_on_date(candidate_plan, probe) and is_diet_plan_active_on_date(primary_plan, probe):
                return True
        return False
    return True


def deactivate_overlapping_pulsefit_plans_for_member(
    db: Session,
    member: Member,
    trainer_plan: DietPlan,
    *,
    actor_id: UUID | None = None,
) -> int:
    """Deactivate PulseFit default/template/generated plans for `member` where `trainer_plan` applies."""
    if not hasattr(db, "scalars"):
        return 0
    try:
        candidates = list(
            db.scalars(
                select(DietPlan).where(
                    DietPlan.gym_id == member.gym_id,
                    DietPlan.member_id == member.id,
                    DietPlan.id != trainer_plan.id,
                    DietPlan.is_active.is_(True),
                )
            ).all()
        )
    except (ProgrammingError, OperationalError):
        return 0

    removed_count = 0
    for candidate in candidates:
        if _is_trainer_assigned_diet_plan(candidate, member):
            continue
        if not _is_pulsefit_default_db_plan(candidate):
            continue
        if diet_plan_date_ranges_overlap(trainer_plan, candidate):
            candidate.is_active = False
            if actor_id is not None:
                candidate.updated_by = actor_id
            removed_count += 1

    # Clear default-dismissed flag on any tracked day covered by this trainer plan so if the trainer
    # later removes their assigned plan, the member cleanly reverts to PulseFit Default.
    extra = _as_dict(getattr(member, "extra_data", None))
    logs_map = dict(_as_dict(extra.get(DAILY_NUTRITION_EXTRA_KEY)))
    touched_logs = False
    for date_iso, entry in list(logs_map.items()):
        probe_date = _coerce_plan_date(date_iso)
        if probe_date is not None and is_diet_plan_active_on_date(trainer_plan, probe_date):
            day_entry = dict(_as_dict(entry))
            if day_entry.get("default_plan_dismissed"):
                day_entry["default_plan_dismissed"] = False
                day_entry["updated_at"] = datetime.now(UTC).isoformat()
                logs_map[date_iso] = day_entry
                touched_logs = True
    if touched_logs:
        updated_extra = dict(extra)
        updated_extra[DAILY_NUTRITION_EXTRA_KEY] = logs_map
        member.extra_data = updated_extra
        if actor_id is not None:
            member.updated_by = actor_id

    return removed_count


def _safe_load_trainer_name(db: Any, plan: Any, member: Member | None = None) -> str | None:
    """Resolve trainer display name safely across ORM rows, mock plans, and in-memory DB sessions."""
    existing = getattr(plan, "trainer_name", None)
    if isinstance(existing, str) and existing.strip():
        return existing.strip()
    trainer_id = getattr(plan, "trainer_id", None)
    if trainer_id is None:
        return None
    if not hasattr(db, "scalar"):
        return None
    try:
        if hasattr(db, "begin_nested"):
            with db.begin_nested():
                trainer = db.scalar(select(Trainer).where(Trainer.id == trainer_id))
        else:
            trainer = db.scalar(select(Trainer).where(Trainer.id == trainer_id))
        name = getattr(trainer, "full_name", None) if trainer is not None else None
        return str(name).strip() if name and str(name).strip() else None
    except (ProgrammingError, OperationalError):
        return None


def _build_plan_source_metadata(
    *,
    meal_source: str,
    primary_plan: Any,
    workout_ctx: DayWorkoutContext,
    target_date: date,
    assigned_trainer_name: str | None,
) -> tuple[str, str]:
    """Return user-facing (label, description) clearly identifying trainer vs PulseFit default source."""
    short_dt = _fmt_short_date(target_date)
    if meal_source == "trainer":
        if assigned_trainer_name:
            return (
                f"Assigned by Trainer ({assigned_trainer_name})",
                f"Assigned by {assigned_trainer_name} for {workout_ctx.day_name} ({short_dt}). PulseFit default plans are replaced while this trainer plan is active.",
            )
        return (
            "Assigned by Trainer",
            f"Assigned by your trainer or gym coach for {workout_ctx.day_name} ({short_dt}). PulseFit default plans are replaced while this plan is active.",
        )
    if meal_source == "default":
        return (
            "Default PulseFit Diet Plan",
            f"Assigned automatically by PulseFit for {workout_ctx.day_name}'s {workout_ctx.workout_title} (no trainer meal plan assigned).",
        )
    if meal_source == "personal":
        if primary_plan is not None and _is_pulsefit_default_db_plan(primary_plan):
            return (
                "Default PulseFit Diet Plan",
                f"Generated from PulseFit's workout meal plan library for {workout_ctx.day_name} ({short_dt}) — no trainer meal plan assigned.",
            )
        return (
            "Personal Meal Plan",
            f"Your personal custom meal plan for {workout_ctx.day_name} ({short_dt}) — no trainer meal plan assigned.",
        )
    return (
        "No Active Meal Plan",
        "No trainer meal plan is assigned, and the PulseFit default plan was removed for this day.",
    )


def is_diet_plan_active_on_date(plan: DietPlan, target_date: date) -> bool:
    """Return True if a DietPlan's starts_at/ends_at window and optional day/date tags cover `target_date`."""
    starts_at = getattr(plan, "starts_at", None)
    ends_at = getattr(plan, "ends_at", None)
    if isinstance(starts_at, date) and target_date < starts_at:
        return False
    if isinstance(ends_at, date) and target_date > ends_at:
        return False

    meals = [item for item in _as_list(getattr(plan, "meals", None)) if isinstance(item, dict)]
    explicit_dates: set[str] = set()
    explicit_days: set[str] = set()
    for item in meals:
        raw_date = str(item.get("date") or "").strip()
        if len(raw_date) >= 10:
            explicit_dates.add(raw_date[:10])
        raw_day = str(item.get("day") or item.get("weekday") or "").strip().lower()
        if raw_day and raw_day not in {"daily", "every day", "everyday", "all"}:
            explicit_days.add(raw_day)

    if explicit_dates and target_date.isoformat() not in explicit_dates:
        return False
    if explicit_days:
        day_full = WEEKDAYS_ORDERED[target_date.weekday()].lower()
        day_short = WEEKDAY_SHORT[WEEKDAYS_ORDERED[target_date.weekday()]].lower()
        if day_full not in explicit_days and day_short not in explicit_days:
            return False
    return True


def _scale_meals_to_target(
    menu: tuple[MealTemplateSpec, ...],
    target_calories: int,
    macro_split: dict[str, float],
    *,
    workout_key: str,
    target_date: date | None = None,
    day_name: str | None = None,
) -> list[dict[str, Any]]:
    """Scale a workout meal template proportionally so calories and macro totals align with target."""
    base_cal = sum(m.calories for m in menu) or 2000
    target_macros = calculate_macro_targets_grams(target_calories, macro_split)
    base_p = sum(m.protein_g for m in menu) or 1.0
    base_c = sum(m.carbs_g for m in menu) or 1.0
    base_f = sum(m.fat_g for m in menu) or 1.0

    cal_scale = target_calories / base_cal
    p_scale = target_macros.protein_g / base_p
    c_scale = target_macros.carbs_g / base_c
    f_scale = target_macros.fat_g / base_f

    date_iso = target_date.isoformat() if target_date is not None else None
    scaled: list[dict[str, Any]] = []
    for idx, meal in enumerate(menu):
        kcal = max(50, round(meal.calories * cal_scale))
        protein_g = round(meal.protein_g * p_scale, 1)
        carbs_g = round(meal.carbs_g * c_scale, 1)
        fat_g = round(meal.fat_g * f_scale, 1)
        slot_key = meal.meal_type.strip().lower()
        raw_alts = meal.alternatives or _DEFAULT_SLOT_ALTERNATIVES.get(
            slot_key,
            _DEFAULT_SLOT_ALTERNATIVES["snack"],
        )
        # Filter out alternatives that duplicate the primary dish's leading ingredient; keep 2 clean same-kcal swaps
        primary_lower = meal.food_name.strip().lower()
        distinct_alts = [
            (alt_name, alt_qty)
            for alt_name, alt_qty in raw_alts
            if alt_name.strip().lower() != primary_lower
            and alt_name.strip().lower().split()[0] not in primary_lower
        ]
        chosen_alts = distinct_alts[:2] if len(distinct_alts) >= 2 else [
            (alt_name, alt_qty)
            for alt_name, alt_qty in raw_alts
            if alt_name.strip().lower() != primary_lower
        ][:2]
        alternatives_payload = [
            {
                "food_name": alt_name,
                "quantity": alt_qty,
                "calories": kcal,
                "protein_g": protein_g,
                "carbs_g": carbs_g,
                "fat_g": fat_g,
            }
            for alt_name, alt_qty in chosen_alts
        ]

        item: dict[str, Any] = {
            "food_id": f"PF-{workout_key.upper()}-{date_iso or 'TPL'}-{idx + 1}",
            "food_name": meal.food_name,
            "name": meal.food_name,
            "meal_type": meal.meal_type,
            "scheduled_time": meal.scheduled_time,
            "quantity": meal.quantity,
            "servings": 1,
            "serving_basis": "1 meal serving",
            "calories": kcal,
            "protein_g": protein_g,
            "carbs_g": carbs_g,
            "fat_g": fat_g,
            "protein": protein_g,
            "carbs": carbs_g,
            "fat": fat_g,
            "fiber_g": meal.fiber_g,
            "primary_benefit": meal.benefit,
            "alternatives": alternatives_payload,
        }
        if day_name:
            item["day"] = day_name
        if date_iso:
            item["date"] = date_iso
        scaled.append(item)
    return scaled


def _compute_member_target_for_workout_template(
    *,
    member: Member,
    gym: Gym | None,
    template: WorkoutMealTemplate,
    target_date: date,
    active_burn_kcal: int = 0,
    macro_target_locked: bool = False,
) -> tuple[int, int, int]:
    """Return (base_kcal, total_kcal, water_target_ml) personalized for `member` and `template`."""
    baseline = calculate_member_baseline(member, gym=gym, reference_date=target_date)
    extra = _as_dict(getattr(member, "extra_data", None))
    goal_lower = str(extra.get("fitness_goal") or "").strip().lower()

    calorie_delta = int(template.calorie_delta)
    if any(kw in goal_lower for kw in ("fat", "weight loss", "cut", "slim", "lose")):
        calorie_delta = min(calorie_delta, 0) - 200
    elif any(kw in goal_lower for kw in ("bulk", "mass", "gain", "hypertrophy")):
        calorie_delta += 150

    base_kcal = max(
        MIN_DAILY_CALORIES,
        min(MAX_DAILY_CALORIES, baseline.baseline_target_kcal + calorie_delta),
    )
    effective_burn = 0 if macro_target_locked else max(0, int(active_burn_kcal))
    total_kcal = max(MIN_DAILY_CALORIES, min(MAX_DAILY_CALORIES, base_kcal + effective_burn))

    water_target = int(template.water_target_ml)
    if not macro_target_locked and effective_burn > 0:
        water_target = min(MAX_WATER_TARGET_ML, water_target + 500)
    return base_kcal, total_kcal, water_target


def build_default_meal_plan_for_date(
    *,
    member: Member,
    gym: Gym | None,
    workout_ctx: DayWorkoutContext,
    active_burn_kcal: int = 0,
    macro_target_locked: bool = False,
) -> SimpleNamespace:
    """Build the dedicated PulseFit workout-matched default DietPlan object for `workout_ctx.target_date`."""
    tpl = DEFAULT_WORKOUT_MEAL_PLANS.get(workout_ctx.workout_key, DEFAULT_WORKOUT_MEAL_PLANS["full_body"])
    base_kcal, total_kcal, water_target = _compute_member_target_for_workout_template(
        member=member,
        gym=gym,
        template=tpl,
        target_date=workout_ctx.target_date,
        active_burn_kcal=active_burn_kcal,
        macro_target_locked=macro_target_locked,
    )
    effective_burn = 0 if macro_target_locked else max(0, int(active_burn_kcal))
    macro_split = dict(tpl.macro_split)
    meals = _scale_meals_to_target(
        tpl.meals,
        total_kcal,
        macro_split,
        workout_key=tpl.workout_key,
        target_date=workout_ctx.target_date,
        day_name=workout_ctx.day_name,
    )
    if meals:
        meals[0]["water_target_ml"] = water_target
        meals[0]["pre_workout_tip"] = tpl.pre_workout_tip
        meals[0]["post_workout_tip"] = tpl.post_workout_tip
        meals[0]["hydration_tip"] = tpl.hydration_tip

    if workout_ctx.is_rest_day:
        title = f"{tpl.title} ({workout_ctx.day_name})"
        notes = f"{tpl.nutrition_goal}. {tpl.hydration_tip}"
    elif workout_ctx.workout_source == "trainer":
        title = f"PulseFit Fuel — {workout_ctx.workout_title}"
        burn_note = f" Includes +{effective_burn} kcal earned from today's workout." if effective_burn > 0 else ""
        notes = f"Matched to your trainer's {workout_ctx.workout_title} ({workout_ctx.day_name}, {_fmt_short_date(workout_ctx.target_date)}). {tpl.nutrition_goal}.{burn_note}"
    else:
        title = tpl.title
        burn_note = f" Includes +{effective_burn} kcal earned from today's workout." if effective_burn > 0 else ""
        notes = f"Matched to {workout_ctx.workout_title} ({workout_ctx.day_name}, {_fmt_short_date(workout_ctx.target_date)}). {tpl.nutrition_goal}.{burn_note}"

    return SimpleNamespace(
        id=default_meal_uuid(member.id, workout_ctx.target_date),
        title=title,
        gym_id=member.gym_id,
        gym_name=getattr(gym, "name", None) or getattr(member, "gym_name", None),
        member_id=member.id,
        member_name=member.member_name,
        trainer_id=None,
        trainer_name=None,
        category=tpl.category,
        calories_per_day=total_kcal,
        base_target_kcal=base_kcal,
        macro_split_json=macro_split,
        starts_at=workout_ctx.target_date,
        ends_at=workout_ctx.target_date,
        meals=meals,
        water_target_ml=water_target,
        trainer_notes=notes,
        is_default_plan=True,
        meal_source="default",
        workout_key=tpl.workout_key,
        pre_workout_tip=tpl.pre_workout_tip,
        post_workout_tip=tpl.post_workout_tip,
        hydration_tip=tpl.hydration_tip,
    )


def serialize_default_meal_catalog(
    *,
    member: Member | None = None,
    gym: Gym | None = None,
    target_date: date | None = None,
) -> dict[str, Any]:
    """Serialize all 13 workout-based PulseFit default meal plans (personalized when `member` is supplied)."""
    ref_date = target_date or date.today()
    items: list[dict[str, Any]] = []

    for key in WORKOUT_MEAL_KEYS_ORDERED:
        tpl = DEFAULT_WORKOUT_MEAL_PLANS[key]
        if member is not None:
            _base_kcal, target_kcal, water_ml = _compute_member_target_for_workout_template(
                member=member,
                gym=gym,
                template=tpl,
                target_date=ref_date,
            )
        else:
            target_kcal = tpl.reference_calories
            water_ml = tpl.water_target_ml

        macros = calculate_macro_targets_grams(target_kcal, tpl.macro_split)
        meals = _scale_meals_to_target(
            tpl.meals,
            target_kcal,
            tpl.macro_split,
            workout_key=key,
        )
        items.append(
            {
                "workout_key": tpl.workout_key,
                "workout_title": tpl.workout_title,
                "workout_profile": tpl.workout_profile,
                "title": tpl.title,
                "category": tpl.category,
                "focus": tpl.focus,
                "nutrition_goal": tpl.nutrition_goal,
                "calories_per_day": target_kcal,
                "water_target_ml": water_ml,
                "macro_split": dict(tpl.macro_split),
                "target_protein_g": macros.protein_g,
                "target_carbs_g": macros.carbs_g,
                "target_fat_g": macros.fat_g,
                "pre_workout_tip": tpl.pre_workout_tip,
                "post_workout_tip": tpl.post_workout_tip,
                "hydration_tip": tpl.hydration_tip,
                "meal_count": len(meals),
                "meals": meals,
            }
        )

    return {
        "workout_meal_plans": items,
        "weekdays": list(WEEKDAYS_ORDERED),
    }


def seed_workout_default_meal_templates(
    db: Session,
    gym_id: UUID,
    *,
    actor_id: UUID | None = None,
    commit: bool = False,
) -> list[DietPlanTemplate]:
    """Seed all 13 workout-based PulseFit default DietPlanTemplate rows for a gym (idempotent by name)."""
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

    for key in WORKOUT_MEAL_KEYS_ORDERED:
        spec = DEFAULT_WORKOUT_MEAL_PLANS[key]
        if spec.title.strip().lower() in existing_names:
            continue
        meals_json = _scale_meals_to_target(
            spec.meals,
            spec.reference_calories,
            spec.macro_split,
            workout_key=key,
        )
        if meals_json:
            meals_json[0]["workout_key"] = key
            meals_json[0]["water_target_ml"] = spec.water_target_ml
            meals_json[0]["trainer_notes"] = f"{spec.nutrition_goal}. {spec.hydration_tip}"
        row = DietPlanTemplate(
            gym_id=gym_id,
            name=spec.title,
            category=spec.category,
            base_calories=spec.reference_calories,
            macro_split_json=deepcopy(spec.macro_split),
            meals_json=meals_json,
            water_target_ml=spec.water_target_ml,
            is_default=True,
            created_by=actor_id,
            updated_by=actor_id,
        )
        db.add(row)
        created.append(row)

    if created:
        if hasattr(db, "flush"):
            db.flush()
        if commit:
            db.commit()
    return existing + created


def generate_workout_based_diet_plan(
    *,
    db: Session,
    member: Member,
    gym: Gym | None,
    trainer_workouts: list[Any],
    workout_key: str | None = None,
    target_date: date | None = None,
    starts_at: date | None = None,
    ends_at: date | None = None,
    trainer_id: UUID | None = None,
    actor_id: UUID | None = None,
    as_personal_plan: bool = False,
    custom_title: str | None = None,
    calories_override: int | None = None,
    commit: bool = True,
) -> DietPlan:
    """Generate and persist a workout-matched PulseFit DietPlan tailored to `member`."""
    resolved_date = target_date or date.today()
    if workout_key and workout_key.strip().lower() in DEFAULT_WORKOUT_MEAL_PLANS:
        resolved_key = workout_key.strip().lower()
        day_name = WEEKDAYS_ORDERED[resolved_date.weekday()]
    else:
        wctx = resolve_workout_context_for_date(
            member=member,
            trainer_workouts=trainer_workouts,
            target_date=resolved_date,
        )
        resolved_key = wctx.workout_key
        day_name = wctx.day_name

    tpl = DEFAULT_WORKOUT_MEAL_PLANS[resolved_key]
    _base_kcal, personalized_kcal, water_ml = _compute_member_target_for_workout_template(
        member=member,
        gym=gym,
        template=tpl,
        target_date=resolved_date,
    )
    final_kcal = (
        max(MIN_DAILY_CALORIES, min(MAX_DAILY_CALORIES, int(calories_override)))
        if calories_override is not None and calories_override > 0
        else personalized_kcal
    )

    meals = _scale_meals_to_target(
        tpl.meals,
        final_kcal,
        tpl.macro_split,
        workout_key=resolved_key,
        target_date=target_date,
        day_name=day_name if target_date is not None else None,
    )
    if meals:
        meals[0]["workout_key"] = resolved_key
        meals[0]["water_target_ml"] = water_ml
        meals[0]["trainer_notes"] = f"{tpl.nutrition_goal}. {tpl.pre_workout_tip} {tpl.post_workout_tip}"
        meals[0]["pre_workout_tip"] = tpl.pre_workout_tip
        meals[0]["post_workout_tip"] = tpl.post_workout_tip
        meals[0]["hydration_tip"] = tpl.hydration_tip
        if as_personal_plan:
            meals[0]["is_pulsefit_default_generated"] = True

    plan = DietPlan(
        gym_id=member.gym_id,
        member_id=member.id,
        trainer_id=None if as_personal_plan else trainer_id,
        title=(custom_title.strip() if custom_title and custom_title.strip() else tpl.title),
        category="Custom" if as_personal_plan else tpl.category,
        calories_per_day=final_kcal,
        macro_split_json=dict(tpl.macro_split),
        starts_at=starts_at or target_date,
        ends_at=ends_at or target_date,
        meals=meals,
        created_by=actor_id,
        updated_by=actor_id,
    )
    db.add(plan)
    if hasattr(db, "flush"):
        db.flush()
    if commit:
        db.commit()
        if hasattr(db, "refresh"):
            db.refresh(plan)
    return plan


def _extract_meal_item_macros(item: dict[str, Any]) -> tuple[float, float, float, float]:
    """Read calories/protein/carbs/fat cleanly across both `*_g` and short key formats."""
    cal = _safe_float(item.get("calories") or item.get("kcal") or item.get("calories_per_serving")) or 0.0
    protein = _safe_float(item.get("protein_g") if item.get("protein_g") is not None else item.get("protein")) or 0.0
    carbs = _safe_float(item.get("carbs_g") if item.get("carbs_g") is not None else item.get("carbs")) or 0.0
    fat = _safe_float(item.get("fat_g") if item.get("fat_g") is not None else item.get("fat")) or 0.0
    return cal, protein, carbs, fat


def sum_plan_food_macros(meals: list[dict[str, Any]]) -> dict[str, int]:
    cal = protein = carbs = fat = 0.0
    for item in meals:
        if not isinstance(item, dict):
            continue
        c, p, cb, f = _extract_meal_item_macros(item)
        cal += c
        protein += p
        carbs += cb
        fat += f
    return {
        "calories": round(cal),
        "protein_g": round(protein),
        "carbs_g": round(carbs),
        "fat_g": round(fat),
    }


def remove_meal_completion_on_date(
    completions: list[Any],
    plan_uuid: UUID,
    target_date: date,
    tz: tzinfo = UTC,
) -> list[Any]:
    """Return completions list with any entry matching (plan_uuid, target_date) removed."""
    target_iso = target_date.isoformat()
    plan_str = str(plan_uuid)
    kept: list[Any] = []
    for entry in completions:
        if not isinstance(entry, dict):
            kept.append(entry)
            continue
        if str(entry.get("meal_plan_uuid") or "") != plan_str:
            kept.append(entry)
            continue
        explicit_date = str(entry.get("completed_date") or "").strip()[:10]
        if explicit_date:
            if explicit_date == target_iso:
                continue
            kept.append(entry)
            continue
        completed_day = parse_completion_local_date(entry.get("completed_at"), tz=tz)
        if completed_day == target_date:
            continue
        kept.append(entry)
    return kept


def meal_completed_on_date(
    completions: list[Any],
    plan_uuid: UUID,
    target_date: date,
    tz: tzinfo = UTC,
) -> bool:
    """Check whether `plan_uuid` has a completion entry specifically on gym-local `target_date`."""
    target_iso = target_date.isoformat()
    plan_str = str(plan_uuid)
    for entry in completions:
        if not isinstance(entry, dict):
            continue
        if str(entry.get("meal_plan_uuid") or "") != plan_str:
            continue
        if str(entry.get("status") or "completed").lower() != "completed":
            continue
        explicit_date = str(entry.get("completed_date") or "").strip()[:10]
        if explicit_date:
            if explicit_date == target_iso:
                return True
            continue
        completed_day = parse_completion_local_date(entry.get("completed_at"), tz=tz)
        if completed_day == target_date:
            return True
    return False


def _workout_burn_from_completions_on_date(
    member: Member,
    target_date: date,
    tz: tzinfo = UTC,
) -> tuple[int, int]:
    """Sum completed workout calories_burned and session count from member.extra_data on `target_date`."""
    extra = _as_dict(getattr(member, "extra_data", None))
    completions = _as_list(extra.get("workout_completions"))
    total_burn = 0
    sessions = 0
    for entry in completions:
        if not isinstance(entry, dict):
            continue
        if str(entry.get("status") or "").lower() != "completed":
            continue
        completed_day = parse_completion_local_date(entry.get("completed_at"), tz=tz)
        if completed_day == target_date:
            total_burn += max(0, int(_safe_float(entry.get("calories_burned")) or 0))
            sessions += 1
    return total_burn, sessions


def _safe_load_daily_log_row(
    db: Session,
    member: Member,
    target_date: date,
) -> DailyMemberLog | None:
    if not hasattr(db, "scalar"):
        return None
    try:
        if hasattr(db, "begin_nested"):
            with db.begin_nested():
                row = db.scalar(
                    select(DailyMemberLog).where(
                        DailyMemberLog.gym_id == member.gym_id,
                        DailyMemberLog.member_id == member.id,
                        DailyMemberLog.date == target_date,
                        DailyMemberLog.is_active.is_(True),
                    )
                )
        else:
            row = db.scalar(
                select(DailyMemberLog).where(
                    DailyMemberLog.gym_id == member.gym_id,
                    DailyMemberLog.member_id == member.id,
                    DailyMemberLog.date == target_date,
                    DailyMemberLog.is_active.is_(True),
                )
            )
        return row if isinstance(row, DailyMemberLog) else None
    except (ProgrammingError, OperationalError):
        return None


def _clone_plan_with_meals(plan: Any, expanded_meals: list[dict[str, Any]]) -> Any:
    """Return a non-mutating view of `plan` with `expanded_meals` attached (keeps ORM objects pristine)."""
    if isinstance(plan, SimpleNamespace):
        plan.meals = expanded_meals
        return plan
    return SimpleNamespace(
        id=plan.id,
        title=plan.title,
        gym_id=plan.gym_id,
        gym_name=getattr(plan, "gym_name", None),
        member_id=plan.member_id,
        member_name=getattr(plan, "member_name", None),
        trainer_id=getattr(plan, "trainer_id", None),
        trainer_name=getattr(plan, "trainer_name", None),
        category=getattr(plan, "category", None),
        calories_per_day=getattr(plan, "calories_per_day", 0),
        base_target_kcal=getattr(plan, "base_target_kcal", None),
        macro_split_json=getattr(plan, "macro_split_json", None),
        starts_at=getattr(plan, "starts_at", None),
        ends_at=getattr(plan, "ends_at", None),
        meals=expanded_meals,
        water_target_ml=getattr(plan, "water_target_ml", None),
        trainer_notes=getattr(plan, "trainer_notes", None),
        is_default_plan=bool(getattr(plan, "is_default_plan", False)),
        meal_source=getattr(plan, "meal_source", None),
    )


def _read_extra_day_nutrition(member: Member, target_date: date) -> dict[str, Any]:
    extra = _as_dict(getattr(member, "extra_data", None))
    bucket = _as_dict(extra.get(DAILY_NUTRITION_EXTRA_KEY))
    return dict(_as_dict(bucket.get(target_date.isoformat())))


def resolve_effective_meal_plans_for_date(
    *,
    db: Session,
    member: Member,
    gym: Gym | None,
    db_diet_plans: list[DietPlan],
    trainer_workouts: list[Any],
    target_date: date,
    tz: tzinfo = UTC,
) -> dict[str, Any]:
    """Resolve trainer/owner plans vs PulseFit workout-matched default plan + daily nutrition state."""
    workout_ctx = resolve_workout_context_for_date(
        member=member,
        trainer_workouts=trainer_workouts,
        target_date=target_date,
    )

    trainer_meal_plans: list[DietPlan] = []
    personal_meal_plans: list[DietPlan] = []
    for plan in db_diet_plans:
        if _is_trainer_assigned_diet_plan(plan, member):
            if is_diet_plan_active_on_date(plan, target_date):
                trainer_meal_plans.append(plan)
        elif not _is_auto_assigned_template_plan(plan):
            if is_diet_plan_active_on_date(plan, target_date):
                personal_meal_plans.append(plan)

    db_log = _safe_load_daily_log_row(db, member, target_date)
    extra_day = _read_extra_day_nutrition(member, target_date)
    extra = _as_dict(getattr(member, "extra_data", None))
    completions = _as_list(extra.get("meal_completions"))

    comp_burn, comp_sessions = _workout_burn_from_completions_on_date(member, target_date, tz=tz)
    active_burn_kcal = max(
        int(getattr(db_log, "active_burn_kcal", 0) or 0),
        int(_safe_float(extra_day.get("active_burn_kcal")) or 0),
        comp_burn,
    )
    workout_sessions = max(
        int(getattr(db_log, "workout_sessions_completed", 0) or 0),
        comp_sessions,
    )
    locked = is_macro_target_locked(member, db_log)
    workout_meal_tpl = DEFAULT_WORKOUT_MEAL_PLANS.get(
        workout_ctx.workout_key,
        DEFAULT_WORKOUT_MEAL_PLANS["full_body"],
    )

    default_plan_dismissed = bool(extra_day.get("default_plan_dismissed", False))
    removed_default_foods = [
        str(x).strip()
        for x in _as_list(extra_day.get("removed_default_foods"))
        if str(x).strip()
    ]
    removed_food_set = {x.lower() for x in removed_default_foods}
    completed_food_ids = [
        str(x).strip()
        for x in _as_list(extra_day.get("completed_food_ids"))
        if str(x).strip()
    ]
    completed_food_set = {x.lower() for x in completed_food_ids}
    food_splits = _as_dict(extra_day.get("food_splits"))
    reminder_settings = get_member_reminder_settings(member)
    meal_time_overrides = _as_dict(reminder_settings.get("meal_time_overrides"))

    assigned_trainer_name: str | None = None
    if trainer_meal_plans:
        meal_source = "trainer"
        default_plan_dismissed = False
        primary_plan = trainer_meal_plans[0]
        assigned_trainer_name = _safe_load_trainer_name(db, primary_plan, member)
        non_pulsefit_personal = [p for p in personal_meal_plans if not _is_pulsefit_default_db_plan(p)]
        effective_plans: list[Any] = [*trainer_meal_plans, *non_pulsefit_personal]
        base_target_kcal = max(
            MIN_DAILY_CALORIES,
            int(getattr(primary_plan, "calories_per_day", 0) or 2000),
        )
        macro_split = normalize_macro_split(getattr(primary_plan, "macro_split_json", None)).model_dump()
        first_meal = (
            _as_dict(_as_list(getattr(primary_plan, "meals", None))[0])
            if _as_list(getattr(primary_plan, "meals", None))
            else {}
        )
        base_water_target = int(
            _safe_float(first_meal.get("water_target_ml"))
            or _safe_float(extra.get("water_target_ml"))
            or getattr(db_log, "water_target_ml", 0)
            or DEFAULT_WATER_TARGET_ML
        )
        if not locked and active_burn_kcal > 0 and base_water_target <= DEFAULT_WATER_TARGET_ML:
            water_target_ml = min(MAX_WATER_TARGET_ML, base_water_target + 500)
        else:
            water_target_ml = max(500, min(MAX_WATER_TARGET_ML, base_water_target))
    else:
        default_plan = build_default_meal_plan_for_date(
            member=member,
            gym=gym,
            workout_ctx=workout_ctx,
            active_burn_kcal=active_burn_kcal,
            macro_target_locked=locked,
        )
        if removed_food_set and isinstance(default_plan.meals, list):
            default_plan.meals = [
                item
                for item in default_plan.meals
                if str(item.get("food_id") or "").strip().lower() not in removed_food_set
                and str(item.get("food_name") or item.get("name") or "").strip().lower() not in removed_food_set
            ]
        base_target_kcal = int(default_plan.base_target_kcal)
        macro_split = dict(default_plan.macro_split_json)
        water_target_ml = int(default_plan.water_target_ml)
        if default_plan_dismissed:
            if personal_meal_plans:
                meal_source = "personal"
                primary_plan = personal_meal_plans[0]
                effective_plans = list(personal_meal_plans)
            else:
                meal_source = "none"
                primary_plan = None
                effective_plans = []
        else:
            meal_source = "default"
            primary_plan = default_plan
            effective_plans = [default_plan, *personal_meal_plans]

    if db_log is not None and int(getattr(db_log, "water_target_ml", 0) or 0) >= 500:
        water_target_ml = max(water_target_ml, int(db_log.water_target_ml))

    # Expand multi-take food splits & apply per-meal custom times cleanly without mutating ORM rows
    expanded_effective_plans: list[Any] = []
    for p_idx, plan in enumerate(effective_plans):
        raw_meals = [m for m in _as_list(getattr(plan, "meals", None)) if isinstance(m, dict)]
        expanded_meals = split_food_items_for_day(
            raw_meals,
            food_splits=food_splits,
            meal_time_overrides=meal_time_overrides,
            plan_id_prefix=f"PL-{str(getattr(plan, 'id', p_idx))[:8].upper()}",
        )
        if removed_food_set:
            expanded_meals = [
                item
                for item in expanded_meals
                if str(item.get("food_id") or "").strip().lower() not in removed_food_set
                and str(item.get("food_name") or item.get("name") or "").strip().lower() not in removed_food_set
            ]
        cloned = _clone_plan_with_meals(plan, expanded_meals)
        if not getattr(cloned, "trainer_name", None) and _is_trainer_assigned_diet_plan(plan, member):
            resolved_tname = _safe_load_trainer_name(db, plan, member)
            if resolved_tname:
                cloned.trainer_name = resolved_tname
        expanded_effective_plans.append(cloned)
    effective_plans = expanded_effective_plans
    if primary_plan is not None and effective_plans:
        primary_plan = effective_plans[0]
        if not assigned_trainer_name and meal_source == "trainer":
            assigned_trainer_name = getattr(primary_plan, "trainer_name", None)

    plan_source_label, plan_source_description = _build_plan_source_metadata(
        meal_source=meal_source,
        primary_plan=primary_plan,
        workout_ctx=workout_ctx,
        target_date=target_date,
        assigned_trainer_name=assigned_trainer_name,
    )

    effective_burn_kcal = 0 if locked else active_burn_kcal
    total_target_kcal = base_target_kcal + effective_burn_kcal
    target_macros = calculate_macro_targets_grams(total_target_kcal, macro_split)

    water_logged_ml = max(
        0,
        int(extra_day["water_logged_ml"])
        if "water_logged_ml" in extra_day and extra_day["water_logged_ml"] is not None
        else int(getattr(db_log, "water_logged_ml", 0) or 0),
    )

    completed_kcal = completed_p = completed_c = completed_f = 0
    total_intakes = 0
    completed_intakes = 0
    completed_plan_id_set: set[str] = set()
    for plan in effective_plans:
        plan_meals = [m for m in _as_list(getattr(plan, "meals", None)) if isinstance(m, dict)]
        total_intakes += len(plan_meals)
        if meal_completed_on_date(completions, plan.id, target_date, tz=tz):
            completed_plan_id_set.add(str(plan.id))
            completed_intakes += len(plan_meals)
            totals = sum_plan_food_macros(plan_meals)
            plan_kcal = totals["calories"] if totals["calories"] > 0 else int(getattr(plan, "calories_per_day", 0) or 0)
            completed_kcal += plan_kcal
            if totals["protein_g"] > 0 or totals["carbs_g"] > 0 or totals["fat_g"] > 0:
                completed_p += totals["protein_g"]
                completed_c += totals["carbs_g"]
                completed_f += totals["fat_g"]
            else:
                inferred = calculate_macro_targets_grams(plan_kcal, macro_split)
                completed_p += inferred.protein_g
                completed_c += inferred.carbs_g
                completed_f += inferred.fat_g
        elif completed_food_set and plan_meals:
            checked_meals = [
                m
                for m in plan_meals
                if str(m.get("food_id") or "").strip().lower() in completed_food_set
                or (
                    not bool(m.get("is_split_take"))
                    and str(m.get("food_name") or m.get("name") or "").strip().lower() in completed_food_set
                )
            ]
            completed_intakes += len(checked_meals)
            if checked_meals:
                partial = sum_plan_food_macros(checked_meals)
                completed_kcal += partial["calories"]
                completed_p += partial["protein_g"]
                completed_c += partial["carbs_g"]
                completed_f += partial["fat_g"]

    all_meals_completed = total_intakes > 0 and completed_intakes >= total_intakes
    now_local = datetime.now(tz)
    daily_schedule = build_daily_completion_schedule(
        settings=reminder_settings,
        effective_plans=effective_plans,
        completed_food_set=completed_food_set,
        completed_plan_ids=completed_plan_id_set,
        water_logged_ml=water_logged_ml,
        water_target_ml=water_target_ml,
        target_date=target_date,
        now_local=now_local,
    )

    manual_kcal = int(_safe_float(extra_day.get("manual_calorie_offset")) or 0)
    manual_p = int(_safe_float(extra_day.get("manual_protein_g")) or 0)
    manual_c = int(_safe_float(extra_day.get("manual_carbs_g")) or 0)
    manual_f = int(_safe_float(extra_day.get("manual_fat_g")) or 0)

    db_food_kcal = int(getattr(db_log, "food_logged_kcal", 0) or 0)
    computed_food_kcal = max(0, completed_kcal + manual_kcal)
    food_logged_kcal = (
        computed_food_kcal
        if ("manual_calorie_offset" in extra_day or completed_kcal > 0)
        else max(0, db_food_kcal)
    )
    logged_protein_g = max(
        0,
        completed_p + manual_p
        if ("manual_protein_g" in extra_day or completed_p > 0)
        else int(getattr(db_log, "logged_protein_g", 0) or 0),
    )
    logged_carbs_g = max(
        0,
        completed_c + manual_c
        if ("manual_carbs_g" in extra_day or completed_c > 0)
        else int(getattr(db_log, "logged_carbs_g", 0) or 0),
    )
    logged_fat_g = max(
        0,
        completed_f + manual_f
        if ("manual_fat_g" in extra_day or completed_f > 0)
        else int(getattr(db_log, "logged_fat_g", 0) or 0),
    )

    return {
        "target_date": target_date,
        "day_name": workout_ctx.day_name,
        "date_label": _fmt_short_date(target_date),
        "workout_ctx": workout_ctx,
        "workout_meal_template": workout_meal_tpl,
        "meal_source": meal_source,
        "is_default_plan": meal_source == "default",
        "assigned_trainer_name": assigned_trainer_name,
        "plan_source_label": plan_source_label,
        "plan_source_description": plan_source_description,
        "default_plan_dismissed": default_plan_dismissed,
        "removed_default_foods": removed_default_foods,
        "completed_food_ids": completed_food_ids,
        "total_intakes": total_intakes,
        "completed_intakes": completed_intakes,
        "all_meals_completed": all_meals_completed,
        "reminder_settings": reminder_settings,
        "daily_schedule": daily_schedule,
        "primary_plan": primary_plan,
        "effective_plans": effective_plans,
        "base_target_kcal": base_target_kcal,
        "active_burn_kcal": active_burn_kcal,
        "effective_burn_kcal": effective_burn_kcal,
        "total_target_kcal": total_target_kcal,
        "food_logged_kcal": food_logged_kcal,
        "remaining_kcal": total_target_kcal - food_logged_kcal,
        "manual_calorie_offset": manual_kcal,
        "macro_split": macro_split,
        "target_protein_g": target_macros.protein_g,
        "target_carbs_g": target_macros.carbs_g,
        "target_fat_g": target_macros.fat_g,
        "logged_protein_g": logged_protein_g,
        "logged_carbs_g": logged_carbs_g,
        "logged_fat_g": logged_fat_g,
        "macro_target_locked": locked,
        "water_logged_ml": water_logged_ml,
        "water_target_ml": water_target_ml,
        "workout_sessions_completed": workout_sessions,
        "pre_workout_tip": workout_meal_tpl.pre_workout_tip,
        "post_workout_tip": workout_meal_tpl.post_workout_tip,
        "hydration_tip": workout_meal_tpl.hydration_tip,
    }


def build_weekly_nutrition_schedule(
    *,
    db: Session,
    member: Member,
    gym: Gym | None,
    db_diet_plans: list[DietPlan],
    trainer_workouts: list[Any],
    anchor_date: date,
    today: date,
    tz: tzinfo = UTC,
) -> list[dict[str, Any]]:
    """Build a Mon..Sun 7-day date-wise schedule showing each day's matched workout & meal plan."""
    week_start = _week_start_monday(anchor_date)
    extra = _as_dict(getattr(member, "extra_data", None))
    completions = _as_list(extra.get("meal_completions"))
    slots: list[dict[str, Any]] = []

    for offset, day_name in enumerate(WEEKDAYS_ORDERED):
        slot_date = week_start + timedelta(days=offset)
        day_state = resolve_effective_meal_plans_for_date(
            db=db,
            member=member,
            gym=gym,
            db_diet_plans=db_diet_plans,
            trainer_workouts=trainer_workouts,
            target_date=slot_date,
            tz=tz,
        )
        primary = day_state["primary_plan"]
        wctx: DayWorkoutContext = day_state["workout_ctx"]
        plan_id = primary.id if primary is not None else default_meal_uuid(member.id, slot_date)
        plan_title = primary.title if primary is not None else "No Meal Plan"
        slots.append(
            {
                "date": slot_date.isoformat(),
                "day": day_name,
                "short_day": WEEKDAY_SHORT[day_name],
                "date_label": _fmt_short_date(slot_date),
                "is_today": slot_date == today,
                "is_selected": slot_date == anchor_date,
                "is_rest_day": wctx.is_rest_day,
                "workout_key": wctx.workout_key,
                "workout_title": wctx.workout_title,
                "workout_source": wctx.workout_source,
                "workout_profile": wctx.workout_profile,
                "meal_source": day_state["meal_source"],
                "is_default_plan": day_state["is_default_plan"],
                "meal_plan_uuid": plan_id,
                "meal_plan_name": plan_title,
                "calories_target": day_state["total_target_kcal"],
                "water_target_ml": day_state["water_target_ml"],
                "completed": meal_completed_on_date(completions, primary.id, slot_date, tz=tz) if primary is not None else False,
            }
        )
    return slots


def persist_daily_nutrition_update(
    *,
    db: Session,
    member: Member,
    gym: Gym | None,
    db_diet_plans: list[DietPlan],
    trainer_workouts: list[Any],
    target_date: date,
    tz: tzinfo = UTC,
    actor_id: UUID | None = None,
    water_delta_ml: int | None = None,
    water_logged_ml: int | None = None,
    calories_delta_kcal: int | None = None,
    food_logged_kcal: int | None = None,
    protein_delta_g: int | None = None,
    carbs_delta_g: int | None = None,
    fat_delta_g: int | None = None,
    remove_food_id: str | None = None,
    restore_foods: bool | None = None,
    toggle_completed_food_id: str | None = None,
    food_completed: bool | None = None,
    delete_completed_food_id: str | None = None,
    split_food: dict[str, Any] | None = None,
    unsplit_food_id: str | None = None,
) -> dict[str, Any]:
    """Persist member water and/or calorie intake updates for `target_date` into extra_data and DailyMemberLog."""
    current = resolve_effective_meal_plans_for_date(
        db=db,
        member=member,
        gym=gym,
        db_diet_plans=db_diet_plans,
        trainer_workouts=trainer_workouts,
        target_date=target_date,
        tz=tz,
    )

    date_iso = target_date.isoformat()
    extra = dict(_as_dict(getattr(member, "extra_data", None)))
    logs_map = dict(_as_dict(extra.get(DAILY_NUTRITION_EXTRA_KEY)))
    day_entry = dict(_as_dict(logs_map.get(date_iso)))

    next_water = current["water_logged_ml"]
    if water_logged_ml is not None:
        next_water = max(0, min(10000, int(water_logged_ml)))
    elif water_delta_ml is not None:
        next_water = max(0, min(10000, next_water + int(water_delta_ml)))
    day_entry["water_logged_ml"] = next_water

    completed_kcal = max(0, current["food_logged_kcal"] - current["manual_calorie_offset"])
    next_manual_kcal = current["manual_calorie_offset"]
    next_manual_p = int(_safe_float(day_entry.get("manual_protein_g")) or 0)
    next_manual_c = int(_safe_float(day_entry.get("manual_carbs_g")) or 0)
    next_manual_f = int(_safe_float(day_entry.get("manual_fat_g")) or 0)

    if food_logged_kcal is not None:
        desired_total = max(0, min(20000, int(food_logged_kcal)))
        delta_applied = desired_total - current["food_logged_kcal"]
        next_manual_kcal = desired_total - completed_kcal
    elif calories_delta_kcal is not None:
        desired_total = max(0, min(20000, current["food_logged_kcal"] + int(calories_delta_kcal)))
        delta_applied = desired_total - current["food_logged_kcal"]
        next_manual_kcal = desired_total - completed_kcal
    else:
        delta_applied = 0

    if delta_applied != 0 and protein_delta_g is None and carbs_delta_g is None and fat_delta_g is None:
        sign = 1 if delta_applied >= 0 else -1
        delta_macros = calculate_macro_targets_grams(abs(delta_applied), current["macro_split"])
        next_manual_p += sign * delta_macros.protein_g
        next_manual_c += sign * delta_macros.carbs_g
        next_manual_f += sign * delta_macros.fat_g
    else:
        if protein_delta_g is not None:
            next_manual_p += int(protein_delta_g)
        if carbs_delta_g is not None:
            next_manual_c += int(carbs_delta_g)
        if fat_delta_g is not None:
            next_manual_f += int(fat_delta_g)

    day_entry["manual_calorie_offset"] = next_manual_kcal
    day_entry["manual_protein_g"] = next_manual_p
    day_entry["manual_carbs_g"] = next_manual_c
    day_entry["manual_fat_g"] = next_manual_f
    if restore_foods:
        day_entry["removed_default_foods"] = []
    elif remove_food_id and remove_food_id.strip():
        existing_removed = [
            str(item).strip()
            for item in _as_list(day_entry.get("removed_default_foods"))
            if str(item).strip()
        ]
        cleaned_food = remove_food_id.strip()
        if cleaned_food.lower() not in {x.lower() for x in existing_removed}:
            existing_removed.append(cleaned_food)
        day_entry["removed_default_foods"] = existing_removed[:30]
    if toggle_completed_food_id and toggle_completed_food_id.strip():
        cleaned_done = toggle_completed_food_id.strip()
        existing_done = [
            str(item).strip()
            for item in _as_list(day_entry.get("completed_food_ids"))
            if str(item).strip()
        ]
        done_lower = cleaned_done.lower()
        already_done = any(x.lower() == done_lower for x in existing_done)
        should_mark_done = (not already_done) if food_completed is None else bool(food_completed)
        if should_mark_done and not already_done:
            existing_done.append(cleaned_done)
        elif not should_mark_done and already_done:
            existing_done = [x for x in existing_done if x.lower() != done_lower]
        day_entry["completed_food_ids"] = existing_done[:50]
    if delete_completed_food_id and delete_completed_food_id.strip():
        cleaned_del = delete_completed_food_id.strip()
        del_lower = cleaned_del.lower()
        existing_done = [
            str(item).strip()
            for item in _as_list(day_entry.get("completed_food_ids"))
            if str(item).strip() and str(item).strip().lower() != del_lower
        ]
        day_entry["completed_food_ids"] = existing_done[:50]
        existing_removed = [
            str(item).strip()
            for item in _as_list(day_entry.get("removed_default_foods"))
            if str(item).strip()
        ]
        if del_lower not in {x.lower() for x in existing_removed}:
            existing_removed.append(cleaned_del)
        day_entry["removed_default_foods"] = existing_removed[:30]
    if split_food and isinstance(split_food, dict):
        split_target_id = str(split_food.get("food_id") or "").strip()
        try:
            split_parts = int(split_food.get("parts") or 2)
        except (TypeError, ValueError):
            split_parts = 2
        if split_target_id and 2 <= split_parts <= 4:
            splits_map = dict(_as_dict(day_entry.get("food_splits")))
            raw_times = [
                parse_hhmm(t, "12:00")[0]
                for t in _as_list(split_food.get("times"))
                if str(t or "").strip()
            ][:split_parts]
            splits_map[split_target_id] = {"parts": split_parts, "times": raw_times}
            day_entry["food_splits"] = splits_map
            # Clear parent completion so member completes each divided take individually
            parent_lower = split_target_id.lower()
            day_entry["completed_food_ids"] = [
                str(item).strip()
                for item in _as_list(day_entry.get("completed_food_ids"))
                if str(item).strip()
                and str(item).strip().lower() != parent_lower
                and not str(item).strip().lower().startswith(f"{parent_lower}::take-")
            ]
    if unsplit_food_id and unsplit_food_id.strip():
        unsplit_clean = unsplit_food_id.strip()
        unsplit_lower = unsplit_clean.lower()
        splits_map = dict(_as_dict(day_entry.get("food_splits")))
        for k in list(splits_map.keys()):
            if str(k).strip().lower() == unsplit_lower:
                splits_map.pop(k, None)
        day_entry["food_splits"] = splits_map
        day_entry["completed_food_ids"] = [
            str(item).strip()
            for item in _as_list(day_entry.get("completed_food_ids"))
            if str(item).strip()
            and not str(item).strip().lower().startswith(f"{unsplit_lower}::take-")
        ]
    day_entry["updated_at"] = datetime.now(UTC).isoformat()

    logs_map[date_iso] = day_entry
    if len(logs_map) > 90:
        for old_key in sorted(logs_map.keys())[:-90]:
            logs_map.pop(old_key, None)
    extra[DAILY_NUTRITION_EXTRA_KEY] = logs_map
    member.extra_data = extra
    member.updated_by = actor_id

    updated = resolve_effective_meal_plans_for_date(
        db=db,
        member=member,
        gym=gym,
        db_diet_plans=db_diet_plans,
        trainer_workouts=trainer_workouts,
        target_date=target_date,
        tz=tz,
    )

    # Auto-complete a plan ONLY when EVERY intake/take inside it is done (never from a single partial meal!)
    if toggle_completed_food_id and toggle_completed_food_id.strip():
        done_set = {str(x).strip().lower() for x in _as_list(day_entry.get("completed_food_ids")) if str(x).strip()}
        completions_list = list(_as_list(extra.get("meal_completions")))
        completions_changed = False
        for plan in updated["effective_plans"]:
            plan_meals = [m for m in _as_list(getattr(plan, "meals", None)) if isinstance(m, dict)]
            if not plan_meals:
                continue
            all_plan_intakes_done = all(
                (str(m.get("food_id") or "").strip().lower() in done_set)
                or (
                    not bool(m.get("is_split_take"))
                    and str(m.get("food_name") or m.get("name") or "").strip().lower() in done_set
                )
                for m in plan_meals
            )
            already_plan_done = meal_completed_on_date(completions_list, plan.id, target_date, tz=tz)
            if all_plan_intakes_done and not already_plan_done:
                completions_list.insert(
                    0,
                    {
                        "meal_plan_uuid": str(plan.id),
                        "meal_plan_name": plan.title,
                        "completed_at": datetime.now(UTC).isoformat(),
                        "completed_date": date_iso,
                        "status": "completed",
                        "is_default_plan": bool(getattr(plan, "is_default_plan", False)),
                        "auto_completed_from_intakes": True,
                    },
                )
                completions_changed = True
            elif not all_plan_intakes_done and already_plan_done and food_completed is False:
                completions_list = remove_meal_completion_on_date(completions_list, plan.id, target_date, tz=tz)
                completions_changed = True
        if completions_changed:
            extra["meal_completions"] = completions_list[:200]
            member.extra_data = extra
            updated = resolve_effective_meal_plans_for_date(
                db=db,
                member=member,
                gym=gym,
                db_diet_plans=db_diet_plans,
                trainer_workouts=trainer_workouts,
                target_date=target_date,
                tz=tz,
            )

    if hasattr(db, "add") and hasattr(db, "flush"):
        try:
            if hasattr(db, "begin_nested"):
                with db.begin_nested():
                    log_row = get_or_create_daily_member_log(
                        db,
                        member,
                        gym=gym,
                        target_date=target_date,
                        baseline_kcal_override=updated["base_target_kcal"],
                        actor_id=actor_id,
                    )
                    log_row.base_target_kcal = updated["base_target_kcal"]
                    log_row.active_burn_kcal = updated["active_burn_kcal"]
                    log_row.food_logged_kcal = updated["food_logged_kcal"]
                    log_row.water_logged_ml = updated["water_logged_ml"]
                    log_row.water_target_ml = updated["water_target_ml"]
                    log_row.macro_split_json = dict(updated["macro_split"])
                    log_row.logged_protein_g = updated["logged_protein_g"]
                    log_row.logged_carbs_g = updated["logged_carbs_g"]
                    log_row.logged_fat_g = updated["logged_fat_g"]
                    log_row.workout_sessions_completed = updated["workout_sessions_completed"]
                    recalculate_daily_log_targets(log_row)
                    log_row.updated_by = actor_id
                    db.flush()
            else:
                log_row = get_or_create_daily_member_log(
                    db,
                    member,
                    gym=gym,
                    target_date=target_date,
                    baseline_kcal_override=updated["base_target_kcal"],
                    actor_id=actor_id,
                )
                log_row.food_logged_kcal = updated["food_logged_kcal"]
                log_row.water_logged_ml = updated["water_logged_ml"]
                log_row.water_target_ml = updated["water_target_ml"]
                log_row.logged_protein_g = updated["logged_protein_g"]
                log_row.logged_carbs_g = updated["logged_carbs_g"]
                log_row.logged_fat_g = updated["logged_fat_g"]
                recalculate_daily_log_targets(log_row)
                log_row.updated_by = actor_id
                db.flush()
        except (ProgrammingError, OperationalError):
            pass

    return updated


def sync_member_daily_log_with_active_plan(
    db: Session,
    member: Member,
    gym: Gym | None,
    *,
    target_date: date,
    tz: tzinfo = UTC,
    actor_id: UUID | None = None,
) -> None:
    """Refresh an existing DailyMemberLog for `target_date` after trainer diet plan changes."""
    if not hasattr(db, "scalars"):
        return
    existing_log = _safe_load_daily_log_row(db, member, target_date)
    if existing_log is None:
        return
    try:
        from app.models.plans import WorkoutPlan

        db_diet_plans = list(
            db.scalars(
                select(DietPlan)
                .where(
                    DietPlan.gym_id == member.gym_id,
                    DietPlan.member_id == member.id,
                    DietPlan.is_active.is_(True),
                )
                .order_by(DietPlan.created_at.desc())
                .limit(100)
            ).all()
        )
        trainer_workouts = list(
            db.scalars(
                select(WorkoutPlan)
                .where(
                    WorkoutPlan.gym_id == member.gym_id,
                    WorkoutPlan.member_id == member.id,
                    WorkoutPlan.is_active.is_(True),
                )
                .order_by(WorkoutPlan.created_at.desc())
                .limit(100)
            ).all()
        )
    except (ProgrammingError, OperationalError):
        return

    day_state = resolve_effective_meal_plans_for_date(
        db=db,
        member=member,
        gym=gym,
        db_diet_plans=db_diet_plans,
        trainer_workouts=trainer_workouts,
        target_date=target_date,
        tz=tz,
    )
    existing_log.base_target_kcal = int(day_state["base_target_kcal"])
    existing_log.macro_split_json = dict(day_state["macro_split"])
    existing_log.water_target_ml = int(day_state["water_target_ml"])
    if day_state["meal_source"] == "trainer":
        existing_log.diet_plan_template_id = None
    recalculate_daily_log_targets(existing_log)
    if actor_id is not None:
        existing_log.updated_by = actor_id
    if hasattr(db, "flush"):
        db.flush()
