"""Default workout catalog and plan-based weekly repetition scheduler.

First defines all categorized gym workouts by workout type (Chest, Back, Legs & Glutes,
Shoulders, Arms, Core & Abs, Cardio & Conditioning, Full Body Foundation, Push, Pull,
Upper Body, Lower Body), then maps them into weekly repeating training plans (1x/week,
2x/week, or 3x/week per workout) based on the member's membership plan & fitness goal.

These default workouts are served automatically whenever a member has no active
trainer-assigned WorkoutPlan rows, and are immediately superseded once a trainer
assigns a custom workout plan.
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import date, timedelta, tzinfo
from types import SimpleNamespace
from typing import Any
from uuid import NAMESPACE_URL, UUID, uuid5

from app.services.workout_metrics import parse_completion_local_date

WEEKDAYS_ORDERED: tuple[str, ...] = (
    "Monday",
    "Tuesday",
    "Wednesday",
    "Thursday",
    "Friday",
    "Saturday",
    "Sunday",
)
WEEKDAY_SHORT: dict[str, str] = {
    "Monday": "Mon",
    "Tuesday": "Tue",
    "Wednesday": "Wed",
    "Thursday": "Thu",
    "Friday": "Fri",
    "Saturday": "Sat",
    "Sunday": "Sun",
}


@dataclass(frozen=True)
class ExerciseTemplate:
    slug: str
    name: str
    group: str
    sets: int
    reps: str
    rest: str
    equipment: str
    focus: str


@dataclass(frozen=True)
class WorkoutTypeTemplate:
    key: str
    title: str
    category: str
    goal: str
    level: str
    duration_minutes: int
    trainer_notes: str
    exercises: tuple[ExerciseTemplate, ...]


@dataclass(frozen=True)
class WeeklyProgramTemplate:
    key: str
    name: str
    subtitle: str
    repeat_frequency_label: str
    recommended_for: str
    # Mapping from Monday..Sunday -> workout_type key (Sunday ONLY = None for Rest & Recovery)
    schedule_by_day: dict[str, str | None]


# =============================================================================
# STEP 1: COMPLETE WORKOUT LIBRARY BY WORKOUT TYPE
# Every `slug` corresponds to a verified GIF in both male_image/ and female_image/.
# =============================================================================

DEFAULT_WORKOUT_TYPES: dict[str, WorkoutTypeTemplate] = {
    "chest": WorkoutTypeTemplate(
        key="chest",
        title="Chest Workout",
        category="Chest",
        goal="Chest Strength & Hypertrophy",
        level="Intermediate",
        duration_minutes=45,
        trainer_notes=(
            "Keep your shoulder blades retracted on every pressing movement. "
            "Control the lowering phase for 2-3 seconds and lock out smoothly."
        ),
        exercises=(
            ExerciseTemplate("bench_press", "Bench Press", "Chest", 4, "8-10", "90s", "Barbell", "Chest & shoulders"),
            ExerciseTemplate("incline_dumbbell_press", "Incline Dumbbell Press", "Chest", 4, "10-12", "75s", "Dumbbells", "Chest & shoulders"),
            ExerciseTemplate("cable_chest_press", "Cable Chest Press", "Chest", 3, "12", "60s", "Cable", "Chest & shoulders"),
            ExerciseTemplate("dumbbell_flyes", "Dumbbell Flyes", "Chest", 3, "12-15", "60s", "Dumbbells", "Chest & shoulders"),
            ExerciseTemplate("cable_flyes", "Cable Flyes", "Chest", 3, "15", "45s", "Cable", "Chest & shoulders"),
            ExerciseTemplate("push-ups", "Push-Ups", "Chest", 3, "15-20", "45s", "Bodyweight", "Chest & shoulders"),
        ),
    ),
    "back": WorkoutTypeTemplate(
        key="back",
        title="Back Workout",
        category="Back",
        goal="Back Width, Thickness & Posture",
        level="Intermediate",
        duration_minutes=48,
        trainer_notes=(
            "Initiate every pull by driving your elbows down and back rather than pulling "
            "with your biceps. Pause for 1 second at peak contraction."
        ),
        exercises=(
            ExerciseTemplate("lat_pulldown_machine", "Lat Pulldown Machine", "Back", 4, "10-12", "75s", "Cable", "Back"),
            ExerciseTemplate("bent_over_rows", "Bent Over Rows", "Back", 4, "8-10", "90s", "Barbell", "Back"),
            ExerciseTemplate("seated_cable_rows", "Seated Cable Rows", "Back", 3, "12", "60s", "Cable", "Back"),
            ExerciseTemplate("one_arm_dumbbell_rows", "One Arm Dumbbell Rows", "Back", 3, "10-12", "60s", "Dumbbells", "Back"),
            ExerciseTemplate("pull-ups", "Pull-Ups", "Back", 3, "8-10", "90s", "Bodyweight", "Back"),
            ExerciseTemplate("back_extensions", "Back Extensions", "Back", 3, "15", "45s", "Bodyweight", "Back"),
        ),
    ),
    "legs": WorkoutTypeTemplate(
        key="legs",
        title="Legs & Glutes Workout",
        category="Legs & Glutes",
        goal="Lower Body Strength & Glute Power",
        level="Intermediate",
        duration_minutes=52,
        trainer_notes=(
            "Warm up your hips, knees, and ankles for 5 minutes before loading squats. "
            "Drive through the mid-foot and maintain a braced core throughout."
        ),
        exercises=(
            ExerciseTemplate("barbell_squats", "Barbell Squats", "Legs & Glutes", 4, "8-10", "90s", "Barbell", "Legs & glutes"),
            ExerciseTemplate("leg_press", "Leg Press", "Legs & Glutes", 4, "10-12", "75s", "Gym equipment", "Legs & glutes"),
            ExerciseTemplate("romanian_deadlifts", "Romanian Deadlifts", "Legs & Glutes", 4, "10", "90s", "Barbell", "Legs & glutes"),
            ExerciseTemplate("lunges", "Lunges", "Legs & Glutes", 3, "12", "60s", "Bodyweight", "Legs & glutes"),
            ExerciseTemplate("leg_extensions", "Leg Extensions", "Legs & Glutes", 3, "12-15", "60s", "Gym equipment", "Legs & glutes"),
            ExerciseTemplate("hamstring_curls", "Hamstring Curls", "Legs & Glutes", 3, "12-15", "60s", "Gym equipment", "Legs & glutes"),
            ExerciseTemplate("standing_calf_raise", "Standing Calf Raise", "Legs & Glutes", 4, "15-20", "45s", "Gym equipment", "Legs & glutes"),
        ),
    ),
    "shoulders": WorkoutTypeTemplate(
        key="shoulders",
        title="Shoulders Workout",
        category="Shoulders",
        goal="Deltoid Strength & Shoulder Stability",
        level="Intermediate",
        duration_minutes=42,
        trainer_notes=(
            "Avoid swinging momentum on lateral and rear-delt raises. "
            "Keep a slight bend in your elbows and control every rep."
        ),
        exercises=(
            ExerciseTemplate("dumbbell_shoulder_press", "Dumbbell Shoulder Press", "Shoulders", 4, "8-10", "90s", "Dumbbells", "Chest & shoulders"),
            ExerciseTemplate("lateral_raises", "Lateral Raises", "Shoulders", 4, "12-15", "45s", "Dumbbells", "Chest & shoulders"),
            ExerciseTemplate("front_raises", "Front Raises", "Shoulders", 3, "12", "60s", "Dumbbells", "Chest & shoulders"),
            ExerciseTemplate("reverse_dumbbell_flyes", "Reverse Dumbbell Flyes", "Shoulders", 3, "15", "45s", "Dumbbells", "Chest & shoulders"),
            ExerciseTemplate("barbell_upright_rows", "Barbell Upright Rows", "Shoulders", 3, "10-12", "60s", "Barbell", "Chest & shoulders"),
            ExerciseTemplate("shrugs (using_dumbbells)", "Dumbbell Shrugs", "Shoulders", 3, "15", "45s", "Dumbbells", "Back"),
        ),
    ),
    "arms": WorkoutTypeTemplate(
        key="arms",
        title="Arms Workout (Biceps & Triceps)",
        category="Arms",
        goal="Arm Hypertrophy & Lockout Strength",
        level="Intermediate",
        duration_minutes=40,
        trainer_notes=(
            "Keep your upper arms pinned to your torso during curls and pushdowns "
            "to isolate biceps and triceps through a full stretch and squeeze."
        ),
        exercises=(
            ExerciseTemplate("standing_bicep_curls", "Standing Bicep Curls", "Arms", 4, "10-12", "60s", "Dumbbells", "Arms"),
            ExerciseTemplate("hammer_curls", "Hammer Curls", "Arms", 3, "12", "60s", "Dumbbells", "Arms"),
            ExerciseTemplate("preacher_curls", "Preacher Curls", "Arms", 3, "10-12", "60s", "Gym equipment", "Arms"),
            ExerciseTemplate("tricep_pushdowns", "Tricep Pushdowns", "Arms", 4, "12", "60s", "Cable", "Arms"),
            ExerciseTemplate("skull_crushers", "Skull Crushers", "Arms", 3, "10-12", "75s", "Barbell", "Arms"),
            ExerciseTemplate("overhead_tricep_extensions", "Overhead Tricep Extensions", "Arms", 3, "12-15", "60s", "Dumbbells", "Arms"),
        ),
    ),
    "core": WorkoutTypeTemplate(
        key="core",
        title="Core & Abs Workout",
        category="Core",
        goal="Core Stability & Abdominal Endurance",
        level="All Levels",
        duration_minutes=30,
        trainer_notes=(
            "Exhale forcefully on each crunch or leg raise and keep your lower back "
            "braced neutral on planks. Quality tension beats speed."
        ),
        exercises=(
            ExerciseTemplate("plank", "Plank", "Core", 4, "45s", "45s", "Bodyweight", "Core"),
            ExerciseTemplate("hanging_leg_raises", "Hanging Leg Raises", "Core", 3, "12-15", "60s", "Bodyweight", "Core"),
            ExerciseTemplate("russian_twists", "Russian Twists", "Core", 3, "20", "45s", "Bodyweight", "Core"),
            ExerciseTemplate("bicycle_crunches", "Bicycle Crunches", "Core", 3, "20", "45s", "Bodyweight", "Core"),
            ExerciseTemplate("mountain_climbers", "Mountain Climbers", "Core", 3, "30s", "45s", "Bodyweight", "Core"),
            ExerciseTemplate("reverse_crunches", "Reverse Crunches", "Core", 3, "15", "45s", "Bodyweight", "Core"),
        ),
    ),
    "cardio": WorkoutTypeTemplate(
        key="cardio",
        title="Cardio & Conditioning Workout",
        category="Cardio",
        goal="Fat Loss & Endurance Conditioning",
        level="All Levels",
        duration_minutes=38,
        trainer_notes=(
            "Pace your intervals so you can sustain strong output across every round. "
            "Hydrate between stations and cool down for 5 minutes at the end."
        ),
        exercises=(
            ExerciseTemplate("treadmill_running", "Treadmill Running", "Cardio", 1, "15 min", "60s", "Cardio machine", "Cardio & conditioning"),
            ExerciseTemplate("rowing_machine", "Rowing Machine", "Cardio", 3, "3 min", "60s", "Cardio machine", "Cardio & conditioning"),
            ExerciseTemplate("jump_rope", "Jump Rope", "Cardio", 4, "60s", "45s", "Bodyweight", "Cardio & conditioning"),
            ExerciseTemplate("kettlebell_swings", "Kettlebell Swings", "Cardio", 4, "15", "60s", "Kettlebell", "Cardio & conditioning"),
            ExerciseTemplate("burpees", "Burpees", "Cardio", 3, "12", "60s", "Bodyweight", "Cardio & conditioning"),
            ExerciseTemplate("battle_ropes", "Battle Ropes", "Cardio", 3, "40s", "45s", "Cardio machine", "Cardio & conditioning"),
        ),
    ),
    "full_body": WorkoutTypeTemplate(
        key="full_body",
        title="Full Body Foundation Workout",
        category="Full Body",
        goal="Full Body Strength & Mobility",
        level="Beginner",
        duration_minutes=42,
        trainer_notes=(
            "Focus on clean movement mechanics with 1-2 reps in reserve on every set. "
            "Increase weight gradually once all sets feel controlled."
        ),
        exercises=(
            ExerciseTemplate("goblet_squat", "Goblet Squat", "Legs & Glutes", 3, "12", "60s", "Kettlebell", "Legs & glutes"),
            ExerciseTemplate("dumbbell_bench_press", "Dumbbell Bench Press", "Chest", 3, "10-12", "60s", "Dumbbells", "Chest & shoulders"),
            ExerciseTemplate("dumbbell_row", "Dumbbell Row", "Back", 3, "10-12", "60s", "Dumbbells", "Back"),
            ExerciseTemplate("shoulder_press", "Shoulder Press", "Shoulders", 3, "10-12", "60s", "Dumbbells", "Chest & shoulders"),
            ExerciseTemplate("glute_bridges", "Glute Bridges", "Legs & Glutes", 3, "15", "45s", "Bodyweight", "Legs & glutes"),
            ExerciseTemplate("plank", "Plank", "Core", 3, "40s", "45s", "Bodyweight", "Core"),
        ),
    ),
    "push": WorkoutTypeTemplate(
        key="push",
        title="Push Workout (Chest, Shoulders & Triceps)",
        category="Chest",
        goal="Upper Push Strength & Hypertrophy",
        level="Intermediate",
        duration_minutes=48,
        trainer_notes=(
            "Lead with heavy compound chest and overhead presses while fresh, "
            "then finish with controlled lateral raises and tricep isolation."
        ),
        exercises=(
            ExerciseTemplate("bench_press", "Bench Press", "Chest", 4, "8-10", "90s", "Barbell", "Chest & shoulders"),
            ExerciseTemplate("incline_dumbbell_press", "Incline Dumbbell Press", "Chest", 3, "10-12", "75s", "Dumbbells", "Chest & shoulders"),
            ExerciseTemplate("dumbbell_shoulder_press", "Dumbbell Shoulder Press", "Shoulders", 3, "10", "75s", "Dumbbells", "Chest & shoulders"),
            ExerciseTemplate("lateral_raises", "Lateral Raises", "Shoulders", 4, "12-15", "45s", "Dumbbells", "Chest & shoulders"),
            ExerciseTemplate("tricep_pushdowns", "Tricep Pushdowns", "Arms", 3, "12-15", "60s", "Cable", "Arms"),
            ExerciseTemplate("overhead_tricep_extensions", "Overhead Tricep Extensions", "Arms", 3, "12", "60s", "Dumbbells", "Arms"),
        ),
    ),
    "pull": WorkoutTypeTemplate(
        key="pull",
        title="Pull Workout (Back & Biceps)",
        category="Back",
        goal="Upper Pull Strength & Back Density",
        level="Intermediate",
        duration_minutes=48,
        trainer_notes=(
            "Brace your core on deadlifts and rows, squeeze your lats on pulldowns, "
            "and finish with strict bicep curls."
        ),
        exercises=(
            ExerciseTemplate("deadlift", "Deadlift", "Back", 3, "6-8", "120s", "Barbell", "Back"),
            ExerciseTemplate("lat_pulldown_machine", "Lat Pulldown Machine", "Back", 4, "10-12", "75s", "Cable", "Back"),
            ExerciseTemplate("seated_cable_rows", "Seated Cable Rows", "Back", 4, "10-12", "60s", "Cable", "Back"),
            ExerciseTemplate("reverse_dumbbell_flyes", "Reverse Dumbbell Flyes", "Shoulders", 3, "15", "45s", "Dumbbells", "Back"),
            ExerciseTemplate("standing_bicep_curls", "Standing Bicep Curls", "Arms", 3, "12", "60s", "Dumbbells", "Arms"),
            ExerciseTemplate("hammer_curls", "Hammer Curls", "Arms", 3, "12", "60s", "Dumbbells", "Arms"),
        ),
    ),
    "upper_body": WorkoutTypeTemplate(
        key="upper_body",
        title="Upper Body Strength Workout",
        category="Chest",
        goal="Upper Body Balanced Strength",
        level="Intermediate",
        duration_minutes=46,
        trainer_notes=(
            "Alternate pushing and pulling movements so your chest, back, shoulders, "
            "and arms stay balanced with strong posture."
        ),
        exercises=(
            ExerciseTemplate("incline_bench_press", "Incline Bench Press", "Chest", 4, "8-10", "90s", "Barbell", "Chest & shoulders"),
            ExerciseTemplate("bent_over_rows", "Bent Over Rows", "Back", 4, "8-10", "90s", "Barbell", "Back"),
            ExerciseTemplate("dumbbell_shoulder_press", "Dumbbell Shoulder Press", "Shoulders", 3, "10-12", "75s", "Dumbbells", "Chest & shoulders"),
            ExerciseTemplate("lat_pulldown_machine", "Lat Pulldown Machine", "Back", 3, "10-12", "60s", "Cable", "Back"),
            ExerciseTemplate("bicep_curls", "Bicep Curls", "Arms", 3, "12", "60s", "Dumbbells", "Arms"),
            ExerciseTemplate("tricep_pushdowns", "Tricep Pushdowns", "Arms", 3, "12", "60s", "Cable", "Arms"),
        ),
    ),
    "lower_body": WorkoutTypeTemplate(
        key="lower_body",
        title="Lower Body & Core Workout",
        category="Legs & Glutes",
        goal="Lower Body Power & Core Stability",
        level="Intermediate",
        duration_minutes=46,
        trainer_notes=(
            "Control squat and hinge depth with steady breathing, then finish with "
            "calves and hanging leg raises for total lower-body stability."
        ),
        exercises=(
            ExerciseTemplate("barbell_squats", "Barbell Squats", "Legs & Glutes", 4, "8-10", "90s", "Barbell", "Legs & glutes"),
            ExerciseTemplate("romanian_deadlifts", "Romanian Deadlifts", "Legs & Glutes", 3, "10", "90s", "Barbell", "Legs & glutes"),
            ExerciseTemplate("bulgarian_split_squats", "Bulgarian Split Squats", "Legs & Glutes", 3, "10", "75s", "Bodyweight", "Legs & glutes"),
            ExerciseTemplate("hip_thrusts", "Hip Thrusts", "Legs & Glutes", 3, "12", "75s", "Barbell", "Legs & glutes"),
            ExerciseTemplate("standing_calf_raise", "Standing Calf Raise", "Legs & Glutes", 3, "15", "45s", "Gym equipment", "Legs & glutes"),
            ExerciseTemplate("hanging_leg_raises", "Hanging Leg Raises", "Core", 3, "12-15", "60s", "Bodyweight", "Core"),
        ),
    ),
}


# =============================================================================
# STEP 2: WEEKLY REPETITION PROGRAMS (1x/WEEK, 2x/WEEK, OR 3x/WEEK BASED ON PLAN)
# Once all workouts in the weekly cycle are complete, the schedule repeats every week.
# =============================================================================

DEFAULT_WEEKLY_PROGRAMS: dict[str, WeeklyProgramTemplate] = {
    "body_part_1x": WeeklyProgramTemplate(
        key="body_part_1x",
        name="Classic Body-Part Split (1x/Week)",
        subtitle="6 dedicated muscle-group workouts (Chest, Back, Legs, Shoulders, Arms, Core) repeating every week",
        repeat_frequency_label="1x / week",
        recommended_for="Standard / Monthly Plans & General Fitness",
        schedule_by_day={
            "Monday": "chest",
            "Tuesday": "back",
            "Wednesday": "legs",
            "Thursday": "shoulders",
            "Friday": "arms",
            "Saturday": "core",
            "Sunday": None,
        },
    ),
    "ppl_2x": WeeklyProgramTemplate(
        key="ppl_2x",
        name="Push / Pull / Legs (2x/Week)",
        subtitle="Complete Push, Pull & Legs twice every week (6 sessions/wk) for faster muscle & strength growth",
        repeat_frequency_label="2x / week",
        recommended_for="Pro / Elite / Annual Plans & Muscle Gain",
        schedule_by_day={
            "Monday": "push",
            "Tuesday": "pull",
            "Wednesday": "legs",
            "Thursday": "push",
            "Friday": "pull",
            "Saturday": "legs",
            "Sunday": None,
        },
    ),
    "upper_lower_2x": WeeklyProgramTemplate(
        key="upper_lower_2x",
        name="Upper / Lower + Cardio (2x/Week)",
        subtitle="Train Upper, Lower & Cardio twice weekly (6 sessions/wk) with Sunday Rest & Recovery",
        repeat_frequency_label="2x / week",
        recommended_for="Plus / Quarterly Plans, Fat Loss & Endurance",
        schedule_by_day={
            "Monday": "upper_body",
            "Tuesday": "lower_body",
            "Wednesday": "cardio",
            "Thursday": "upper_body",
            "Friday": "lower_body",
            "Saturday": "cardio",
            "Sunday": None,
        },
    ),
    "full_body_3x": WeeklyProgramTemplate(
        key="full_body_3x",
        name="Full Body Starter (3x/Week)",
        subtitle="Full Body Foundation 3x/week (Mon/Wed/Fri) plus Core & Cardio on Tue/Thu/Sat (6 sessions/wk, Sunday Rest)",
        repeat_frequency_label="3x / week",
        recommended_for="Starter / Trial Plans & Beginners",
        schedule_by_day={
            "Monday": "full_body",
            "Tuesday": "core",
            "Wednesday": "full_body",
            "Thursday": "cardio",
            "Friday": "full_body",
            "Saturday": "core",
            "Sunday": None,
        },
    ),
}

PROGRAM_ORDER: tuple[str, ...] = (
    "body_part_1x",
    "ppl_2x",
    "upper_lower_2x",
    "full_body_3x",
)


def _as_dict(value: Any) -> dict[str, Any]:
    return value if isinstance(value, dict) else {}


def _as_list(value: Any) -> list[Any]:
    return value if isinstance(value, list) else []


def explicit_member_gender(member: Any) -> str | None:
    """Return 'Male' or 'Female' when member has an explicit gender set, else None."""
    extra = _as_dict(getattr(member, "extra_data", None))
    raw = str(extra.get("gender") or getattr(member, "gender", None) or "").strip().lower()
    if not raw:
        return None
    if raw.startswith("f") or raw in {"woman", "female"}:
        return "Female"
    if raw.startswith("m") or raw in {"man", "male"}:
        return "Male"
    return None


def _member_gender_label(member: Any) -> str:
    return explicit_member_gender(member) or "Male"


def _rewrite_gender_media_record(record: dict[str, Any], gender: str) -> dict[str, Any]:
    folder = "female_image" if gender == "Female" else "male_image"
    updated = dict(record)
    updated["gender"] = gender
    raw_image = updated.get("image")
    if isinstance(raw_image, str) and raw_image.strip():
        cleaned = raw_image.strip()
        if cleaned.startswith("male_image/"):
            updated["image"] = f"{folder}/{cleaned[len('male_image/'):]}"
        elif cleaned.startswith("female_image/"):
            updated["image"] = f"{folder}/{cleaned[len('female_image/'):]}"
    else:
        slug = str(updated.get("slug") or updated.get("exerciseId") or updated.get("exercise_id") or "").strip().lower()
        if slug:
            updated["image"] = f"{folder}/{slug}.gif"
    if isinstance(updated.get("exercises"), list):
        updated["exercises"] = [
            _rewrite_gender_media_record(ex, gender) if isinstance(ex, dict) else ex
            for ex in updated["exercises"]
        ]
    return updated


def apply_member_gender_to_sessions(
    sessions: list[dict[str, Any]],
    member: Any,
) -> list[dict[str, Any]]:
    """Ensure returned workout sessions & exercises match the member's selected gender (Male/Female)."""
    gender = explicit_member_gender(member)
    if not gender or not sessions:
        return sessions
    return [_rewrite_gender_media_record(item, gender) for item in sessions]


def recommend_program_for_member(member: Any) -> tuple[str, str]:
    """Choose the best default weekly repetition program from member's plan & fitness goal."""
    extra = _as_dict(getattr(member, "extra_data", None))
    goal_raw = str(extra.get("fitness_goal") or "").strip()
    goal = goal_raw.lower()

    plan_obj = getattr(member, "membership_plan", None)
    plan_name = str(
        getattr(plan_obj, "name", None)
        or getattr(member, "membership_plan_name", None)
        or ""
    ).strip()
    plan_lower = plan_name.lower()
    duration_days = getattr(plan_obj, "duration_days", None)

    # 1. Explicit fitness goal signals
    if any(kw in goal for kw in ("fat", "weight loss", "lose", "slim", "cut", "cardio", "endurance", "stamina", "lean")):
        return "upper_lower_2x", f"Auto-selected for your {goal_raw} goal (2x/week Upper/Lower + Cardio)"
    if any(kw in goal for kw in ("muscle", "bulk", "hypertrophy", "bodybuild", "strength", "mass", "gain", "athletic")):
        return "ppl_2x", f"Auto-selected for your {goal_raw} goal (2x/week Push/Pull/Legs)"
    if any(kw in goal for kw in ("beginner", "start", "mobility", "rehab", "flexibility", "new")):
        return "full_body_3x", f"Auto-selected for your {goal_raw} goal (3x/week Full Body)"

    # 2. Membership plan tier signals
    if any(kw in plan_lower for kw in ("pro", "elite", "premium", "vip", "annual", "yearly", "platinum", "gold", "transform")):
        label = plan_name or "Pro Plan"
        return "ppl_2x", f"Auto-selected for your {label} (2x/week Push/Pull/Legs repeat)"
    if isinstance(duration_days, int) and duration_days >= 180:
        label = plan_name or f"{duration_days}-Day Plan"
        return "ppl_2x", f"Auto-selected for your {label} (2x/week Push/Pull/Legs repeat)"

    if any(kw in plan_lower for kw in ("plus", "quarter", "90", "half", "burn", "cardio", "active")):
        label = plan_name or "Plus Plan"
        return "upper_lower_2x", f"Auto-selected for your {label} (2x/week Upper/Lower + Cardio)"
    if isinstance(duration_days, int) and 80 <= duration_days < 180:
        label = plan_name or f"{duration_days}-Day Plan"
        return "upper_lower_2x", f"Auto-selected for your {label} (2x/week Upper/Lower + Cardio)"

    if any(kw in plan_lower for kw in ("starter", "trial", "beginner", "lite")):
        label = plan_name or "Starter Plan"
        return "full_body_3x", f"Auto-selected for your {label} (3x/week Full Body repeat)"
    if isinstance(duration_days, int) and 0 < duration_days <= 14:
        label = plan_name or f"{duration_days}-Day Plan"
        return "full_body_3x", f"Auto-selected for your {label} (3x/week Full Body repeat)"

    # 3. Classic Body-Part Split (1x/week per muscle group: Chest, Back, Legs, Shoulders, Arms, Core)
    if plan_name:
        return "body_part_1x", f"Auto-selected for your {plan_name} (1x/week Body-Part Split)"
    return "body_part_1x", "Default weekly Body-Part Split (1x/week per workout)"


def resolve_member_program(member: Any) -> tuple[WeeklyProgramTemplate, str, str]:
    """Return (active_program, selection_reason, recommended_program_key)."""
    recommended_key, recommended_reason = recommend_program_for_member(member)
    extra = _as_dict(getattr(member, "extra_data", None))
    preferred_key = str(extra.get("default_workout_program") or "").strip()
    if preferred_key in DEFAULT_WEEKLY_PROGRAMS:
        program = DEFAULT_WEEKLY_PROGRAMS[preferred_key]
        reason = (
            recommended_reason
            if preferred_key == recommended_key
            else f"Selected by you ({program.repeat_frequency_label} weekly rotation)"
        )
        return program, reason, recommended_key
    return DEFAULT_WEEKLY_PROGRAMS[recommended_key], recommended_reason, recommended_key


def default_workout_uuid(member_id: UUID, program_key: str, workout_key: str) -> UUID:
    """Deterministic UUID per (member, program, workout_type) for persistent completion tracking."""
    return uuid5(NAMESPACE_URL, f"pulsefit:default-workout:{member_id}:{program_key}:{workout_key}")


def _program_workout_days(program: WeeklyProgramTemplate) -> list[tuple[str, list[str]]]:
    """Return unique (workout_key, [scheduled weekdays]) preserving Mon->Sun first-appearance order."""
    ordered: list[str] = []
    days_map: dict[str, list[str]] = {}
    for day in WEEKDAYS_ORDERED:
        wk = program.schedule_by_day.get(day)
        if not wk:
            continue
        if wk not in days_map:
            ordered.append(wk)
            days_map[wk] = []
        days_map[wk].append(day)
    return [(wk, days_map[wk]) for wk in ordered]


def normalize_weekdays(days: list[str]) -> list[str]:
    """Validate and order weekday names cleanly Mon->Sun without duplicates."""
    lookup: dict[str, str] = {}
    for full in WEEKDAYS_ORDERED:
        lookup[full.lower()] = full
        lookup[WEEKDAY_SHORT[full].lower()] = full
    seen: set[str] = set()
    for raw in days:
        canonical = lookup.get(str(raw or "").strip().lower())
        if canonical:
            seen.add(canonical)
    return [d for d in WEEKDAYS_ORDERED if d in seen]


def extract_scheduled_days_from_plan(plan: Any) -> list[str]:
    """Extract canonical Mon->Sun weekdays from a trainer/owner WorkoutPlan's sessions."""
    sessions = [s for s in _as_list(getattr(plan, "sessions", None)) if isinstance(s, dict)]
    if not sessions:
        return []
    found: set[str] = set()
    lookup: dict[str, str] = {}
    for full in WEEKDAYS_ORDERED:
        lookup[full.lower()] = full
        lookup[WEEKDAY_SHORT[full].lower()] = full
    for item in sessions:
        raw_days_list = item.get("days")
        if isinstance(raw_days_list, list):
            for d in raw_days_list:
                canon = lookup.get(str(d or "").strip().lower())
                if canon:
                    found.add(canon)
        raw_day = str(item.get("day") or item.get("weekday") or "").strip().lower()
        if not raw_day:
            continue
        if raw_day in {"daily", "every day", "everyday", "all", "all days"}:
            return list(WEEKDAYS_ORDERED)
        tokens = [t.strip() for t in raw_day.replace("/", ",").replace("|", ",").split(",") if t.strip()]
        for tok in tokens:
            for key, canon in lookup.items():
                if tok == key or (len(key) == 3 and tok.startswith(key)):
                    found.add(canon)
                    break
    return [d for d in WEEKDAYS_ORDERED if d in found]


def _fmt_short_date(d: date) -> str:
    """Format a calendar date concisely without leading zeros, e.g. 'Dec 9'."""
    return f"{d.strftime('%b')} {d.day}"


def _fmt_full_date(d: date) -> str:
    """Format a calendar date cleanly, e.g. 'Dec 9, 2026'."""
    return f"{d.strftime('%b')} {d.day}, {d.year}"


def normalize_specific_dates(raw_dates: list[date | str] | None) -> list[date]:
    """Validate, deduplicate, and sort calendar dates ascending."""
    if not raw_dates:
        return []
    seen: set[date] = set()
    for item in raw_dates:
        if isinstance(item, date):
            seen.add(item)
        else:
            text = str(item or "").strip()
            if len(text) >= 10:
                try:
                    seen.add(date.fromisoformat(text[:10]))
                except ValueError:
                    continue
    return sorted(seen)


def extract_scheduled_dates_from_plan(plan: Any) -> list[str]:
    """Extract sorted ISO date strings (`YYYY-MM-DD`) explicitly tagged on a plan's sessions."""
    sessions = [s for s in _as_list(getattr(plan, "sessions", None)) if isinstance(s, dict)]
    found: set[str] = set()
    for item in sessions:
        single = str(item.get("date") or "").strip()
        if len(single) >= 10:
            try:
                found.add(date.fromisoformat(single[:10]).isoformat())
            except ValueError:
                pass
        raw_dates = item.get("dates")
        if isinstance(raw_dates, list):
            for raw in raw_dates:
                text = str(raw or "").strip()
                if len(text) >= 10:
                    try:
                        found.add(date.fromisoformat(text[:10]).isoformat())
                    except ValueError:
                        pass
    return sorted(found)


def resolve_member_subscription_window(
    member: Any,
    *,
    today: date,
    db: Any | None = None,
    payments: list[Any] | None = None,
) -> dict[str, Any]:
    """Resolve the member's subscription validity window (start_date, end_date, status, days_remaining)."""
    start_date: date | None = getattr(member, "membership_starts_at", None)
    end_date: date | None = getattr(member, "membership_ends_at", None)
    plan_obj = getattr(member, "membership_plan", None)
    plan_name: str | None = (
        getattr(plan_obj, "name", None)
        or getattr(member, "membership_plan_name", None)
    )

    if end_date is None and (db is not None or payments is not None):
        try:
            from app.services.membership_expiry_notifications import (
                resolve_member_membership_period,
            )

            _, resolved_name, resolved_start, resolved_end = resolve_member_membership_period(
                db, member, payments=payments
            )
            if resolved_end is not None:
                end_date = resolved_end
                start_date = resolved_start or start_date
                plan_name = resolved_name or plan_name
        except Exception:
            pass

    raw_status = str(getattr(member, "status", "active") or "active").strip().lower()
    inactive_statuses = {"cancelled", "canceled", "suspended", "inactive"}
    is_inactive = raw_status in inactive_statuses

    if end_date is not None:
        is_expired = (end_date < today) or (raw_status == "expired") or is_inactive
        is_upcoming = (not is_expired) and (start_date is not None) and (start_date > today)
        status_label = "expired" if is_expired else ("upcoming" if is_upcoming else "active")
        days_remaining = 0 if is_expired else max((end_date - today).days + 1, 0)
    else:
        is_expired = (raw_status == "expired") or is_inactive
        is_upcoming = (not is_expired) and (start_date is not None) and (start_date > today)
        status_label = "expired" if is_expired else ("upcoming" if is_upcoming else "active")
        days_remaining = 0

    return {
        "start_date": start_date,
        "end_date": end_date,
        "plan_name": plan_name,
        "status": status_label,
        "is_expired": status_label == "expired",
        "is_valid_today": status_label == "active",
        "has_expiry_date": end_date is not None,
        "days_remaining": days_remaining,
    }


def is_date_within_subscription(
    target_date: date,
    sub_window: dict[str, Any],
) -> bool:
    """Return True when `target_date` falls inside the member's valid subscription period."""
    start_date: date | None = sub_window.get("start_date")
    end_date: date | None = sub_window.get("end_date")
    if sub_window.get("is_expired"):
        # If there's an explicit past end_date, past dates inside [start_date, end_date]
        # were valid historically, while anything after end_date is strictly invalid.
        if end_date is None:
            return False
        if target_date > end_date:
            return False
        if start_date is not None and target_date < start_date:
            return False
        return True
    if start_date is not None and target_date < start_date:
        return False
    if end_date is not None and target_date > end_date:
        return False
    return True


def resolve_trainer_plan_for_date(
    trainer_plans: list[Any],
    target_date: date,
) -> tuple[Any | None, int]:
    """Select the highest-priority active trainer WorkoutPlan scheduled on `target_date`.

    Priority: explicit calendar date (3) > week/date-range plan (2) > ongoing recurring plan (1).
    Ties within the same priority keep the earliest entry in `trainer_plans` (newest created_at first).
    """
    if not trainer_plans:
        return None, 0
    from app.services.workout_metrics import plan_date_match_priority

    best_plan: Any | None = None
    best_prio = 0
    for plan in trainer_plans:
        sessions = [s for s in _as_list(getattr(plan, "sessions", None)) if isinstance(s, dict)]
        prio = plan_date_match_priority(
            starts_at=getattr(plan, "starts_at", None),
            ends_at=getattr(plan, "ends_at", None),
            sessions=sessions,
            target_date=target_date,
        )
        if prio > best_prio:
            best_plan = plan
            best_prio = prio
    return best_plan, best_prio


def classify_trainer_assignment_scope(match_priority: int) -> str:
    if match_priority >= 3:
        return "date"
    if match_priority == 2:
        return "week"
    return "recurring"


def resolve_trainer_day_coverage(
    trainer_plans: list[Any],
    week_start: date,
) -> dict[str, Any]:
    """Return mapping of weekday name -> winning active trainer WorkoutPlan scheduled on that week's date."""
    if not trainer_plans:
        return {}
    covered: dict[str, Any] = {}
    for offset, day_name in enumerate(WEEKDAYS_ORDERED):
        slot_date = week_start + timedelta(days=offset)
        matched, _ = resolve_trainer_plan_for_date(trainer_plans, slot_date)
        if matched is not None:
            covered[day_name] = matched
    return covered


def serialize_default_workout_catalog() -> dict[str, Any]:
    """Return all 12 default workouts and 4 weekly repeating programs for the Gym Owner & Trainer panel."""
    # Map each workout key to programs & days that include it
    program_refs: dict[str, list[str]] = {k: [] for k in DEFAULT_WORKOUT_TYPES}
    default_days_by_key: dict[str, list[str]] = {k: [] for k in DEFAULT_WORKOUT_TYPES}
    for pkey in PROGRAM_ORDER:
        prog = DEFAULT_WEEKLY_PROGRAMS[pkey]
        for wk, days in _program_workout_days(prog):
            program_refs.setdefault(wk, []).append(pkey)
            if not default_days_by_key.get(wk):
                default_days_by_key[wk] = list(days)

    workouts_out: list[dict[str, Any]] = []
    for key, template in DEFAULT_WORKOUT_TYPES.items():
        workouts_out.append(
            {
                "key": template.key,
                "title": template.title,
                "category": template.category,
                "goal": template.goal,
                "level": template.level,
                "duration_minutes": template.duration_minutes,
                "trainer_notes": template.trainer_notes,
                "exercise_count": len(template.exercises),
                "default_days": default_days_by_key.get(key, []),
                "program_keys": program_refs.get(key, []),
                "exercises": [
                    {
                        "slug": ex.slug,
                        "name": ex.name,
                        "group": ex.group,
                        "sets": ex.sets,
                        "reps": ex.reps,
                        "rest": ex.rest,
                        "equipment": ex.equipment,
                        "focus": ex.focus,
                    }
                    for ex in template.exercises
                ],
            }
        )

    programs_out: list[dict[str, Any]] = []
    for pkey in PROGRAM_ORDER:
        prog = DEFAULT_WEEKLY_PROGRAMS[pkey]
        wk_list = _program_workout_days(prog)
        programs_out.append(
            {
                "program_key": prog.key,
                "name": prog.name,
                "subtitle": prog.subtitle,
                "repeat_frequency_label": prog.repeat_frequency_label,
                "sessions_per_week": sum(len(days) for _, days in wk_list),
                "recommended_for": prog.recommended_for,
                "workout_types": [DEFAULT_WORKOUT_TYPES[wk].title for wk, _ in wk_list],
                "schedule_by_day": dict(prog.schedule_by_day),
            }
        )

    return {
        "workouts": workouts_out,
        "programs": programs_out,
        "weekdays": list(WEEKDAYS_ORDERED),
    }


def build_day_wise_session_payload(
    *,
    workout_key: str,
    days: list[str] | None = None,
    specific_dates: list[date | str] | None = None,
    member: Any,
    title: str | None = None,
    notes: str | None = None,
    starts_at: date | None = None,
    ends_at: date | None = None,
) -> tuple[WorkoutTypeTemplate, list[str], list[dict[str, Any]]]:
    """Build a date- and/or day-tagged `sessions` payload for assigning one of the 12 workouts."""
    template = DEFAULT_WORKOUT_TYPES.get(workout_key)
    if template is None:
        raise ValueError(f"Unsupported workout_key: {workout_key}")
    ordered_days = normalize_weekdays(list(days or []))
    ordered_dates = normalize_specific_dates(specific_dates)
    if not ordered_days and not ordered_dates:
        raise ValueError("At least one valid weekday (Monday-Sunday) or specific date is required.")

    gender = _member_gender_label(member)
    effective_title = (title or "").strip() or template.title
    effective_notes = (notes or "").strip() or template.trainer_notes
    exercises = [
        {
            "exerciseId": ex.slug,
            "slug": ex.slug,
            "name": ex.name,
            "group": ex.group,
            "category": ex.group,
            "focus": ex.focus,
            "sets": ex.sets,
            "reps": ex.reps,
            "rest": ex.rest,
            "equipment": ex.equipment,
            "gender": gender,
            "image": f"{'female_image' if gender == 'Female' else 'male_image'}/{ex.slug}.gif",
        }
        for ex in template.exercises
    ]

    session: dict[str, Any] = {
        "title": effective_title,
        "workout_type": template.key,
        "category": template.category,
        "focus": template.category,
        "duration_minutes": template.duration_minutes,
        "trainer_notes": effective_notes,
        "exercises": exercises,
    }

    if ordered_dates and not ordered_days:
        iso_dates = [d.isoformat() for d in ordered_dates]
        date_labels = ", ".join(_fmt_short_date(d) for d in ordered_dates[:4])
        if len(ordered_dates) > 4:
            date_labels += f" +{len(ordered_dates) - 4} more"
        session["dates"] = iso_dates
        if len(iso_dates) == 1:
            session["date"] = iso_dates[0]
        session["short_days"] = date_labels
        session["weekly_frequency"] = len(iso_dates)
        session["repeat_summary"] = (
            f"Assigned for {_fmt_full_date(ordered_dates[0])}"
            if len(ordered_dates) == 1
            else f"Assigned for {len(ordered_dates)} dates ({date_labels})"
        )
        return template, [WEEKDAYS_ORDERED[d.weekday()] for d in ordered_dates], [session]

    day_csv = ", ".join(ordered_days)
    short_days = ", ".join(WEEKDAY_SHORT[d] for d in ordered_days)
    freq = len(ordered_days)
    session["day"] = day_csv
    session["days"] = ordered_days
    session["short_days"] = short_days
    session["weekly_frequency"] = freq
    if ordered_dates:
        session["dates"] = [d.isoformat() for d in ordered_dates]
        if len(ordered_dates) == 1:
            session["date"] = ordered_dates[0].isoformat()

    if starts_at is not None and ends_at is not None:
        session["repeat_summary"] = (
            f"Assigned ({short_days}) • {_fmt_short_date(starts_at)} – {_fmt_short_date(ends_at)}"
        )
    elif starts_at is not None:
        session["repeat_summary"] = f"Assigned ({short_days}) • From {_fmt_short_date(starts_at)}"
    elif ends_at is not None:
        session["repeat_summary"] = f"Assigned ({short_days}) • Until {_fmt_short_date(ends_at)}"
    else:
        session["repeat_summary"] = f"Assigned {freq}x/week ({short_days})"

    return template, ordered_days, [session]


def _week_bounds(today: date) -> tuple[date, date, date]:
    """Return (monday_of_this_week, sunday_of_this_week, next_monday)."""
    week_start = today - timedelta(days=today.weekday())
    week_end = week_start + timedelta(days=6)
    next_repeat = week_start + timedelta(days=7)
    return week_start, week_end, next_repeat


def _build_session_dict(
    template: WorkoutTypeTemplate,
    scheduled_days: list[str],
    gender: str,
    program: WeeklyProgramTemplate,
    excluded_dates: list[str] | None = None,
) -> dict[str, Any]:
    day_csv = ", ".join(scheduled_days)
    short_days = ", ".join(WEEKDAY_SHORT[d] for d in scheduled_days)
    freq = len(scheduled_days)
    freq_label = f"{freq}x/week"
    exercises = [
        {
            "exerciseId": ex.slug,
            "slug": ex.slug,
            "name": ex.name,
            "group": ex.group,
            "category": ex.group,
            "focus": ex.focus,
            "sets": ex.sets,
            "reps": ex.reps,
            "rest": ex.rest,
            "equipment": ex.equipment,
            "gender": gender,
            "image": f"{'female_image' if gender == 'Female' else 'male_image'}/{ex.slug}.gif",
        }
        for ex in template.exercises
    ]
    payload: dict[str, Any] = {
        "day": day_csv,
        "days": list(scheduled_days),
        "short_days": short_days,
        "title": template.title,
        "workout_type": template.key,
        "category": template.category,
        "focus": template.category,
        "duration_minutes": template.duration_minutes,
        "weekly_frequency": freq,
        "repeat_summary": f"Repeats {freq_label} ({short_days}) • {program.name}",
        "trainer_notes": template.trainer_notes,
        "exercises": exercises,
    }
    if excluded_dates:
        payload["excluded_dates"] = sorted(set(excluded_dates))
    return payload


def _compute_weekly_cycle_stats(
    *,
    program: WeeklyProgramTemplate,
    member_id: UUID,
    completions: list[Any],
    today: date,
    tz: tzinfo,
    week_start_override: date | None = None,
) -> dict[str, Any]:
    """Compute per-workout and whole-week completion counts and historical completed cycles."""
    week_start, week_end, next_repeat = _week_bounds(week_start_override or today)
    workout_days = _program_workout_days(program)
    plan_id_to_key: dict[str, str] = {
        str(default_workout_uuid(member_id, program.key, wk)): wk for wk, _ in workout_days
    }
    valid_workout_keys = set(plan_id_to_key.values())
    total_sessions_per_week = sum(len(days) for _, days in workout_days)

    # Track unique (week_start, completion_date, workout_key) so double-logging same workout
    # on the same day doesn't inflate weekly cycle count.
    per_week_events: dict[date, set[tuple[date, str]]] = {}
    this_week_per_workout_dates: dict[str, set[date]] = {wk: set() for wk in valid_workout_keys}

    for entry in completions:
        if not isinstance(entry, dict):
            continue
        if str(entry.get("status") or "completed").lower() != "completed":
            continue
        comp_date = parse_completion_local_date(entry.get("completed_at"), tz)
        if comp_date is None:
            continue

        entry_plan_id = str(entry.get("workout_plan_uuid") or "")
        matched_wk = plan_id_to_key.get(entry_plan_id)
        if matched_wk is None:
            # Also match by workout_type if completed under same workout type in same program
            raw_type = str(entry.get("workout_type") or "").strip()
            if raw_type in valid_workout_keys and str(entry.get("program_key") or "") == program.key:
                matched_wk = raw_type
        if matched_wk is None:
            continue

        entry_week_start = comp_date - timedelta(days=comp_date.weekday())
        per_week_events.setdefault(entry_week_start, set()).add((comp_date, matched_wk))
        if week_start <= comp_date <= week_end:
            this_week_per_workout_dates[matched_wk].add(comp_date)

    completed_this_week_by_key: dict[str, int] = {}
    capped_completed_this_week = 0
    for wk, days in workout_days:
        raw_count = len(this_week_per_workout_dates.get(wk, set()))
        completed_this_week_by_key[wk] = raw_count
        capped_completed_this_week += min(raw_count, len(days))

    completed_cycles_total = 0
    for wk_monday, events in per_week_events.items():
        if total_sessions_per_week <= 0:
            continue
        # Count per workout capped at its weekly frequency for that ISO week
        counts: dict[str, int] = {}
        for _, wk_key in events:
            counts[wk_key] = counts.get(wk_key, 0) + 1
        wk_total = sum(min(counts.get(wk, 0), len(days)) for wk, days in workout_days)
        if wk_total >= total_sessions_per_week:
            completed_cycles_total += 1

    return {
        "week_start": week_start,
        "week_end": week_end,
        "next_repeat_date": next_repeat,
        "total_sessions_per_week": total_sessions_per_week,
        "completed_sessions_this_week": capped_completed_this_week,
        "week_cycle_completed": total_sessions_per_week > 0 and capped_completed_this_week >= total_sessions_per_week,
        "completed_cycles_total": completed_cycles_total,
        "completed_this_week_by_key": completed_this_week_by_key,
        "this_week_dates_by_key": this_week_per_workout_dates,
    }


def _scan_valid_default_coverage(
    *,
    program: WeeklyProgramTemplate,
    trainer_plans: list[Any],
    sub_window: dict[str, Any],
    today: date,
) -> tuple[dict[str, list[str]], dict[str, list[str]], dict[str, date]]:
    """Scan all valid subscription dates to find which default weekdays are uncovered vs excluded.

    Returns:
      - uncovered_weekdays_by_wk: workout_key -> ordered weekdays having >= 1 uncovered valid date
      - excluded_dates_by_wk: workout_key -> sorted ISO dates covered by a trainer plan
      - next_date_by_wk: workout_key -> earliest upcoming (>= today) uncovered valid date
    """
    week_start, week_end, _ = _week_bounds(today)
    start_bound: date | None = sub_window.get("start_date")
    end_bound: date | None = sub_window.get("end_date")

    if sub_window.get("is_expired"):
        return {}, {}, {}

    upcoming_start = max(today, start_bound) if start_bound and start_bound > today else today
    if end_bound is not None:
        scan_end = min(end_bound, upcoming_start + timedelta(days=365))
    else:
        scan_end = upcoming_start + timedelta(days=27)

    scan_start = min(week_start, upcoming_start)
    if start_bound is not None and scan_start < start_bound:
        scan_start = start_bound

    uncovered_weekdays_set: dict[str, set[str]] = {}
    excluded_dates_set: dict[str, set[str]] = {}
    next_date_by_wk: dict[str, date] = {}

    if scan_start <= scan_end:
        cursor = scan_start
        while cursor <= scan_end:
            if is_date_within_subscription(cursor, sub_window):
                day_name = WEEKDAYS_ORDERED[cursor.weekday()]
                wk_key = program.schedule_by_day.get(day_name)
                if wk_key:
                    trainer_plan, _ = resolve_trainer_plan_for_date(trainer_plans, cursor)
                    if trainer_plan is not None:
                        excluded_dates_set.setdefault(wk_key, set()).add(cursor.isoformat())
                    else:
                        uncovered_weekdays_set.setdefault(wk_key, set()).add(day_name)
                        if cursor >= today and wk_key not in next_date_by_wk:
                            next_date_by_wk[wk_key] = cursor
            cursor += timedelta(days=1)

    uncovered_weekdays_by_wk: dict[str, list[str]] = {
        wk: [d for d in WEEKDAYS_ORDERED if d in days_set]
        for wk, days_set in uncovered_weekdays_set.items()
    }
    excluded_dates_by_wk: dict[str, list[str]] = {
        wk: sorted(dates_set) for wk, dates_set in excluded_dates_set.items()
    }
    return uncovered_weekdays_by_wk, excluded_dates_by_wk, next_date_by_wk


def build_default_workout_plans(
    *,
    member: Any,
    gym: Any | None,
    today: date,
    tz: tzinfo,
    excluded_days: set[str] | None = None,
    excluded_dates_by_workout: dict[str, list[str]] | None = None,
    allowed_weekdays_by_workout: dict[str, list[str]] | None = None,
    starts_at: date | None = None,
    ends_at: date | None = None,
) -> tuple[list[SimpleNamespace], WeeklyProgramTemplate, str, str, dict[str, Any]]:
    """Build virtual WorkoutPlan-compatible objects for a member's unassigned valid days.

    Supports both weekday-level exclusions (`excluded_days`) and exact date-level
    exclusions (`excluded_dates_by_workout`) + subscription date bounds (`starts_at`, `ends_at`)
    so trainer date/week overrides never collide or double-count with default workouts.
    """
    program, reason, recommended_key = resolve_member_program(member)
    gender = _member_gender_label(member)
    gym_id = getattr(member, "gym_id", None) or getattr(gym, "id", None)
    gym_name = getattr(gym, "name", None) or getattr(member, "gym_name", None)
    extra = _as_dict(getattr(member, "extra_data", None))
    completions = _as_list(extra.get("workout_completions"))
    blocked_days = excluded_days or set()
    excluded_dates_map = excluded_dates_by_workout or {}

    cycle_stats = _compute_weekly_cycle_stats(
        program=program,
        member_id=member.id,
        completions=completions,
        today=today,
        tz=tz,
    )

    today_iso = today.isoformat()
    today_weekday = WEEKDAYS_ORDERED[today.weekday()]
    candidate_today_wk = (
        None if today_weekday in blocked_days else program.schedule_by_day.get(today_weekday)
    )
    if candidate_today_wk and today_iso in excluded_dates_map.get(candidate_today_wk, []):
        candidate_today_wk = None
    if ends_at is not None and today > ends_at:
        candidate_today_wk = None
    if starts_at is not None and today < starts_at:
        candidate_today_wk = None
    today_workout_key = candidate_today_wk

    workout_days = _program_workout_days(program)

    plans: list[SimpleNamespace] = []
    for wk_key, all_scheduled_days in workout_days:
        if allowed_weekdays_by_workout is not None:
            allowed_set = set(allowed_weekdays_by_workout.get(wk_key, []))
            scheduled_days = [d for d in all_scheduled_days if d in allowed_set and d not in blocked_days]
        else:
            scheduled_days = [d for d in all_scheduled_days if d not in blocked_days]
        if not scheduled_days:
            continue
        template = DEFAULT_WORKOUT_TYPES[wk_key]
        plan_uuid = default_workout_uuid(member.id, program.key, wk_key)
        wk_excluded_dates = excluded_dates_map.get(wk_key, [])
        session_dict = _build_session_dict(
            template,
            scheduled_days,
            gender,
            program,
            excluded_dates=wk_excluded_dates,
        )
        freq = len(scheduled_days)
        short_days = ", ".join(WEEKDAY_SHORT[d] for d in scheduled_days)
        plans.append(
            SimpleNamespace(
                id=plan_uuid,
                gym_id=gym_id,
                gym_name=gym_name,
                member_id=member.id,
                member_name=getattr(member, "member_name", "Member"),
                trainer_id=None,
                trainer_name=None,
                title=template.title,
                goal=template.goal,
                level=template.level,
                starts_at=starts_at,
                ends_at=ends_at,
                sessions=[session_dict],
                # Default workout metadata attributes read by _workout_response
                is_default_plan=True,
                workout_source="default",
                workout_type=wk_key,
                category=template.category,
                program_key=program.key,
                program_name=program.name,
                scheduled_days=list(scheduled_days),
                weekly_frequency=freq,
                completed_this_week=cycle_stats["completed_this_week_by_key"].get(wk_key, 0),
                cycle_completed_sessions=cycle_stats["completed_sessions_this_week"],
                cycle_total_sessions=cycle_stats["total_sessions_per_week"],
                cycle_completed_weeks=cycle_stats["completed_cycles_total"],
                repeat_summary=f"Repeats {freq}x/week ({short_days}) • Weekly cycle",
                trainer_notes=template.trainer_notes,
            )
        )

    # Place today's scheduled workout at index 0 so dashboard & mobile auto-expand highlight it
    if today_workout_key:
        plans.sort(key=lambda p: (0 if p.workout_type == today_workout_key else 1))

    return plans, program, reason, recommended_key, cycle_stats


def build_effective_member_workout_plans(
    *,
    trainer_plans: list[Any],
    member: Any,
    gym: Any | None,
    today: date,
    tz: tzinfo,
    db: Any | None = None,
    payments: list[Any] | None = None,
) -> list[Any]:
    """Merge trainer/owner date- & week-wise plans with default workouts for unassigned valid days.

    - Days/dates assigned by a trainer/owner ALWAYS show the trainer/owner's workout.
    - Unassigned days inside the member's valid subscription automatically show default workouts.
    - Today's scheduled workout (trainer or default) is ordered first.
    """
    from app.services.workout_metrics import is_plan_scheduled_for_date

    sub_window = resolve_member_subscription_window(member, today=today, db=db, payments=payments)
    program, _, _ = resolve_member_program(member)

    if sub_window["is_expired"]:
        default_plans: list[SimpleNamespace] = []
    else:
        uncovered_by_wk, excluded_dates_by_wk, _ = _scan_valid_default_coverage(
            program=program,
            trainer_plans=trainer_plans,
            sub_window=sub_window,
            today=today,
        )
        default_plans, _, _, _, _ = build_default_workout_plans(
            member=member,
            gym=gym,
            today=today,
            tz=tz,
            allowed_weekdays_by_workout=uncovered_by_wk,
            excluded_dates_by_workout=excluded_dates_by_wk,
            starts_at=sub_window["start_date"],
            ends_at=sub_window["end_date"],
        )

    combined: list[Any] = list(trainer_plans) + list(default_plans)
    if not combined:
        return []

    def _sort_key(plan: Any) -> tuple[int, int]:
        sessions = [s for s in _as_list(getattr(plan, "sessions", None)) if isinstance(s, dict)]
        is_today = is_plan_scheduled_for_date(
            starts_at=getattr(plan, "starts_at", None),
            ends_at=getattr(plan, "ends_at", None),
            sessions=sessions,
            target_date=today,
        )
        is_default = bool(getattr(plan, "is_default_plan", False))
        # Today's workout first (trainer before default if somehow tied), then trainer plans, then default plans
        return (0 if is_today else 1, 1 if is_default else 0)

    combined.sort(key=_sort_key)
    return combined


def find_default_workout_by_id(
    *,
    plan_id: UUID,
    member: Any,
    gym: Any | None,
    today: date,
    tz: tzinfo,
    trainer_plans: list[Any] | None = None,
    db: Any | None = None,
    payments: list[Any] | None = None,
) -> tuple[SimpleNamespace | None, list[Any]]:
    """Locate an active default fallback workout by UUID (respecting subscription & trainer overrides)."""
    active_trainer_plans = list(trainer_plans or [])
    effective_all = build_effective_member_workout_plans(
        trainer_plans=active_trainer_plans,
        member=member,
        gym=gym,
        today=today,
        tz=tz,
        db=db,
        payments=payments,
    )
    match = next(
        (p for p in effective_all if getattr(p, "is_default_plan", False) and p.id == plan_id),
        None,
    )
    return match, effective_all


def _build_available_programs_payload(
    active_program: WeeklyProgramTemplate,
    recommended_key: str,
) -> list[dict[str, Any]]:
    return [
        {
            "program_key": DEFAULT_WEEKLY_PROGRAMS[pkey].key,
            "name": DEFAULT_WEEKLY_PROGRAMS[pkey].name,
            "subtitle": DEFAULT_WEEKLY_PROGRAMS[pkey].subtitle,
            "repeat_frequency_label": DEFAULT_WEEKLY_PROGRAMS[pkey].repeat_frequency_label,
            "sessions_per_week": sum(
                len(days) for _, days in _program_workout_days(DEFAULT_WEEKLY_PROGRAMS[pkey])
            ),
            "workout_types": [
                DEFAULT_WORKOUT_TYPES[wk].title
                for wk, _ in _program_workout_days(DEFAULT_WEEKLY_PROGRAMS[pkey])
            ],
            "recommended_for": DEFAULT_WEEKLY_PROGRAMS[pkey].recommended_for,
            "is_selected": pkey == active_program.key,
            "is_recommended": pkey == recommended_key,
        }
        for pkey in PROGRAM_ORDER
    ]


def build_weekly_schedule_overview(
    *,
    member: Any,
    gym: Any | None,
    trainer_plans: list[Any],
    today: date,
    tz: tzinfo,
    db: Any | None = None,
    payments: list[Any] | None = None,
    week_offset: int = 0,
    horizon_days: int = 60,
) -> dict[str, Any]:
    """Build date- & week-aware schedule merging trainer plans with default workouts across valid subscription dates."""
    from app.services.workout_metrics import (
        collect_day_exercises,
        estimate_workout_duration_minutes,
        extract_day_workout_item,
    )

    safe_week_offset = max(0, min(int(week_offset or 0), 52))
    safe_horizon = max(7, min(int(horizon_days or 60), 366))

    sub_window = resolve_member_subscription_window(member, today=today, db=db, payments=payments)
    this_week_start, _, _ = _week_bounds(today)

    if sub_window["end_date"] is not None and sub_window["end_date"] >= today:
        end_week_start = sub_window["end_date"] - timedelta(days=sub_window["end_date"].weekday())
        max_week_offset = max(0, (end_week_start - this_week_start).days // 7)
    elif sub_window["is_expired"]:
        max_week_offset = 0
    else:
        max_week_offset = 8

    view_week_start = this_week_start + timedelta(days=7 * safe_week_offset)
    view_week_end = view_week_start + timedelta(days=6)
    next_repeat = view_week_start + timedelta(days=7)

    extra = _as_dict(getattr(member, "extra_data", None))
    completions = _as_list(extra.get("workout_completions"))
    program, reason, recommended_key = resolve_member_program(member)

    default_cycle_stats = _compute_weekly_cycle_stats(
        program=program,
        member_id=member.id,
        completions=completions,
        today=today,
        tz=tz,
        week_start_override=view_week_start,
    )

    # Track completed dates per plan UUID across all completions for both viewed week & upcoming days
    trainer_ids = {str(p.id) for p in trainer_plans}
    trainer_completed_dates_all: dict[str, set[date]] = {}
    trainer_completed_dates_week: dict[str, set[date]] = {}
    trainer_any_completed_week: set[date] = set()
    default_completed_dates_by_key: dict[str, set[date]] = {}
    default_id_to_key = {
        str(default_workout_uuid(member.id, program.key, wk)): wk
        for wk, _ in _program_workout_days(program)
    }

    for entry in completions:
        if not isinstance(entry, dict):
            continue
        if str(entry.get("status") or "completed").lower() != "completed":
            continue
        cdate = parse_completion_local_date(entry.get("completed_at"), tz)
        if cdate is None:
            continue
        pid = str(entry.get("workout_plan_uuid") or "")
        if pid in trainer_ids:
            trainer_completed_dates_all.setdefault(pid, set()).add(cdate)
            if view_week_start <= cdate <= view_week_end:
                trainer_completed_dates_week.setdefault(pid, set()).add(cdate)
                trainer_any_completed_week.add(cdate)
        else:
            matched_wk = default_id_to_key.get(pid)
            if matched_wk is None:
                raw_type = str(entry.get("workout_type") or "").strip()
                if raw_type in default_id_to_key.values() and str(entry.get("program_key") or "") == program.key:
                    matched_wk = raw_type
            if matched_wk:
                default_completed_dates_by_key.setdefault(matched_wk, set()).add(cdate)

    # Resolve Mon-Sun coverage for the viewed week
    week_trainer_matches: dict[str, tuple[Any, int]] = {}
    trainer_plan_day_counts: dict[str, int] = {}
    uncovered_days_by_default_key: dict[str, list[str]] = {}
    for offset, day_name in enumerate(WEEKDAYS_ORDERED):
        slot_date = view_week_start + timedelta(days=offset)
        if not is_date_within_subscription(slot_date, sub_window):
            continue
        matched, prio = resolve_trainer_plan_for_date(trainer_plans, slot_date)
        if matched is not None:
            week_trainer_matches[day_name] = (matched, prio)
            pid = str(matched.id)
            trainer_plan_day_counts[pid] = trainer_plan_day_counts.get(pid, 0) + 1
        else:
            wk_key = program.schedule_by_day.get(day_name)
            if wk_key:
                uncovered_days_by_default_key.setdefault(wk_key, []).append(day_name)

    slots: list[dict[str, Any]] = []
    trainer_occ: dict[str, int] = {}
    default_occ: dict[str, int] = {}
    today_uuid: UUID | None = None
    today_title: str | None = None
    trainer_slot_count = 0
    default_slot_count = 0
    completed_slots_count = 0

    for offset, day_name in enumerate(WEEKDAYS_ORDERED):
        slot_date = view_week_start + timedelta(days=offset)
        is_today = slot_date == today
        is_past = slot_date < today
        sub_valid = is_date_within_subscription(slot_date, sub_window)

        if not sub_valid:
            is_before_start = (
                sub_window["start_date"] is not None and slot_date < sub_window["start_date"]
            )
            slots.append(
                {
                    "workout_date": slot_date,
                    "date_label": _fmt_short_date(slot_date),
                    "day": day_name,
                    "short_day": WEEKDAY_SHORT[day_name],
                    "source": "expired",
                    "assignment_scope": "expired",
                    "is_rest_day": False,
                    "is_today": is_today,
                    "is_past": is_past,
                    "is_subscription_valid": False,
                    "workout_key": None,
                    "workout_plan_uuid": None,
                    "workout_title": (
                        f"Starts {_fmt_short_date(sub_window['start_date'])}"
                        if is_before_start and sub_window["start_date"]
                        else "Subscription Ended"
                    ),
                    "focus": "Plan starts soon" if is_before_start else "Renew plan to unlock",
                    "trainer_name": None,
                    "duration_minutes": 0,
                    "weekly_frequency": 0,
                    "occurrence_index": 0,
                    "completed_this_week": False,
                }
            )
            continue

        trainer_entry = week_trainer_matches.get(day_name)
        if trainer_entry is not None:
            trainer_plan, prio = trainer_entry
            trainer_slot_count += 1
            pid = str(trainer_plan.id)
            trainer_occ[pid] = trainer_occ.get(pid, 0) + 1
            occ_idx = trainer_occ[pid]
            plan_sessions = [s for s in _as_list(getattr(trainer_plan, "sessions", None)) if isinstance(s, dict)]
            day_item = extract_day_workout_item(plan_sessions, slot_date)
            dur = estimate_workout_duration_minutes(
                today_workout=day_item,
                sessions=plan_sessions,
                is_assigned_today=True,
            )
            p_dates = trainer_completed_dates_week.get(pid, set())
            slot_done = (slot_date in p_dates) or (slot_date in trainer_any_completed_week)
            if slot_done:
                completed_slots_count += 1
            if is_today:
                today_uuid = trainer_plan.id
                today_title = trainer_plan.title

            focus_label = (
                str((day_item or {}).get("category") or (day_item or {}).get("focus") or "").strip()
                or getattr(trainer_plan, "goal", "Assigned Training")
            )
            slots.append(
                {
                    "workout_date": slot_date,
                    "date_label": _fmt_short_date(slot_date),
                    "day": day_name,
                    "short_day": WEEKDAY_SHORT[day_name],
                    "source": "trainer",
                    "assignment_scope": classify_trainer_assignment_scope(prio),
                    "is_rest_day": False,
                    "is_today": is_today,
                    "is_past": is_past,
                    "is_subscription_valid": True,
                    "workout_key": (day_item or {}).get("workout_type"),
                    "workout_plan_uuid": trainer_plan.id,
                    "workout_title": trainer_plan.title,
                    "focus": focus_label,
                    "trainer_name": getattr(trainer_plan, "trainer_name", None),
                    "duration_minutes": dur,
                    "weekly_frequency": trainer_plan_day_counts.get(pid, 1),
                    "occurrence_index": occ_idx,
                    "completed_this_week": slot_done,
                }
            )
            continue

        wk_key = program.schedule_by_day.get(day_name)
        if not wk_key:
            slots.append(
                {
                    "workout_date": slot_date,
                    "date_label": _fmt_short_date(slot_date),
                    "day": day_name,
                    "short_day": WEEKDAY_SHORT[day_name],
                    "source": "rest",
                    "assignment_scope": "rest",
                    "is_rest_day": True,
                    "is_today": is_today,
                    "is_past": is_past,
                    "is_subscription_valid": True,
                    "workout_key": None,
                    "workout_plan_uuid": None,
                    "workout_title": "Rest & Recovery",
                    "focus": "Mobility, stretching & recovery",
                    "trainer_name": None,
                    "duration_minutes": 0,
                    "weekly_frequency": 0,
                    "occurrence_index": 0,
                    "completed_this_week": False,
                }
            )
            continue

        default_slot_count += 1
        template = DEFAULT_WORKOUT_TYPES[wk_key]
        plan_uuid = default_workout_uuid(member.id, program.key, wk_key)
        default_occ[wk_key] = default_occ.get(wk_key, 0) + 1
        occ_idx = default_occ[wk_key]
        freq = len(uncovered_days_by_default_key.get(wk_key, []))
        wk_dates = default_cycle_stats["this_week_dates_by_key"].get(wk_key, set())
        slot_done = (slot_date in wk_dates) or (len(wk_dates) >= occ_idx)
        if slot_done:
            completed_slots_count += 1
        if is_today:
            today_uuid = plan_uuid
            today_title = template.title

        slots.append(
            {
                "workout_date": slot_date,
                "date_label": _fmt_short_date(slot_date),
                "day": day_name,
                "short_day": WEEKDAY_SHORT[day_name],
                "source": "default",
                "assignment_scope": "default",
                "is_rest_day": False,
                "is_today": is_today,
                "is_past": is_past,
                "is_subscription_valid": True,
                "workout_key": wk_key,
                "workout_plan_uuid": plan_uuid,
                "workout_title": template.title,
                "focus": template.category,
                "trainer_name": None,
                "duration_minutes": template.duration_minutes,
                "weekly_frequency": freq,
                "occurrence_index": occ_idx,
                "completed_this_week": slot_done,
            }
        )

    # Always resolve today's workout even if the caller is viewing a future week (week_offset > 0)
    if safe_week_offset > 0 and is_date_within_subscription(today, sub_window):
        today_trainer, _ = resolve_trainer_plan_for_date(trainer_plans, today)
        if today_trainer is not None:
            today_uuid = today_trainer.id
            today_title = today_trainer.title
        else:
            today_wk = program.schedule_by_day.get(WEEKDAYS_ORDERED[today.weekday()])
            if today_wk:
                today_uuid = default_workout_uuid(member.id, program.key, today_wk)
                today_title = DEFAULT_WORKOUT_TYPES[today_wk].title

    # Build Next Days Workouts timeline strictly within the member's valid subscription period
    upcoming_days: list[dict[str, Any]] = []
    upcoming_days_total = 0
    upcoming_trainer_days = 0
    upcoming_default_days = 0

    if not sub_window["is_expired"]:
        start_bound = sub_window["start_date"]
        end_bound = sub_window["end_date"]
        upcoming_start = max(today, start_bound) if start_bound and start_bound > today else today
        if end_bound is not None:
            if end_bound >= upcoming_start:
                upcoming_days_total = (end_bound - upcoming_start).days + 1
                emit_end = min(end_bound, upcoming_start + timedelta(days=safe_horizon - 1))
            else:
                emit_end = upcoming_start - timedelta(days=1)
        else:
            upcoming_days_total = min(safe_horizon, 28)
            emit_end = upcoming_start + timedelta(days=upcoming_days_total - 1)

        cursor = upcoming_start
        while cursor <= emit_end:
            day_name = WEEKDAYS_ORDERED[cursor.weekday()]
            wk_mon = cursor - timedelta(days=cursor.weekday())
            wk_sun = wk_mon + timedelta(days=6)
            w_idx = max(0, (wk_mon - this_week_start).days // 7)
            if w_idx == 0:
                wk_label = f"This Week ({_fmt_short_date(wk_mon)} – {_fmt_short_date(wk_sun)})"
            elif w_idx == 1:
                wk_label = f"Next Week ({_fmt_short_date(wk_mon)} – {_fmt_short_date(wk_sun)})"
            else:
                wk_label = f"Week {w_idx + 1} ({_fmt_short_date(wk_mon)} – {_fmt_short_date(wk_sun)})"

            rel_label = (
                "Today"
                if cursor == today
                else ("Tomorrow" if cursor == today + timedelta(days=1) else None)
            )
            matched_trainer, prio = resolve_trainer_plan_for_date(trainer_plans, cursor)
            if matched_trainer is not None:
                upcoming_trainer_days += 1
                pid = str(matched_trainer.id)
                plan_sessions = [
                    s for s in _as_list(getattr(matched_trainer, "sessions", None)) if isinstance(s, dict)
                ]
                day_item = extract_day_workout_item(plan_sessions, cursor)
                day_exercises = collect_day_exercises(day_item, plan_sessions)
                dur = estimate_workout_duration_minutes(
                    today_workout=day_item,
                    sessions=plan_sessions,
                    is_assigned_today=True,
                )
                focus_label = (
                    str((day_item or {}).get("category") or (day_item or {}).get("focus") or "").strip()
                    or getattr(matched_trainer, "goal", "Assigned Training")
                )
                upcoming_days.append(
                    {
                        "workout_date": cursor,
                        "day": day_name,
                        "short_day": WEEKDAY_SHORT[day_name],
                        "date_label": _fmt_short_date(cursor),
                        "relative_label": rel_label,
                        "week_index": w_idx,
                        "week_label": wk_label,
                        "source": "trainer",
                        "assignment_scope": classify_trainer_assignment_scope(prio),
                        "is_today": cursor == today,
                        "is_rest_day": False,
                        "is_subscription_valid": True,
                        "workout_key": (day_item or {}).get("workout_type"),
                        "workout_plan_uuid": matched_trainer.id,
                        "workout_title": matched_trainer.title,
                        "focus": focus_label,
                        "trainer_name": getattr(matched_trainer, "trainer_name", None),
                        "duration_minutes": dur,
                        "exercise_count": len(day_exercises),
                        "completed": cursor in trainer_completed_dates_all.get(pid, set()),
                    }
                )
            else:
                wk_key = program.schedule_by_day.get(day_name)
                if not wk_key:
                    upcoming_days.append(
                        {
                            "workout_date": cursor,
                            "day": day_name,
                            "short_day": WEEKDAY_SHORT[day_name],
                            "date_label": _fmt_short_date(cursor),
                            "relative_label": rel_label,
                            "week_index": w_idx,
                            "week_label": wk_label,
                            "source": "rest",
                            "assignment_scope": "rest",
                            "is_today": cursor == today,
                            "is_rest_day": True,
                            "is_subscription_valid": True,
                            "workout_key": None,
                            "workout_plan_uuid": None,
                            "workout_title": "Rest & Recovery",
                            "focus": "Mobility, stretching & recovery",
                            "trainer_name": None,
                            "duration_minutes": 0,
                            "exercise_count": 0,
                            "completed": False,
                        }
                    )
                else:
                    upcoming_default_days += 1
                    template = DEFAULT_WORKOUT_TYPES[wk_key]
                    plan_uuid = default_workout_uuid(member.id, program.key, wk_key)
                    upcoming_days.append(
                        {
                            "workout_date": cursor,
                            "day": day_name,
                            "short_day": WEEKDAY_SHORT[day_name],
                            "date_label": _fmt_short_date(cursor),
                            "relative_label": rel_label,
                            "week_index": w_idx,
                            "week_label": wk_label,
                            "source": "default",
                            "assignment_scope": "default",
                            "is_today": cursor == today,
                            "is_rest_day": False,
                            "is_subscription_valid": True,
                            "workout_key": wk_key,
                            "workout_plan_uuid": plan_uuid,
                            "workout_title": template.title,
                            "focus": template.category,
                            "trainer_name": None,
                            "duration_minutes": template.duration_minutes,
                            "exercise_count": len(template.exercises),
                            "completed": cursor in default_completed_dates_by_key.get(wk_key, set()),
                        }
                    )
            cursor += timedelta(days=1)

    total_sess = trainer_slot_count + default_slot_count
    uses_defaults_anywhere = (default_slot_count > 0) or (upcoming_default_days > 0)
    sub_end_text = (
        f"Valid until {_fmt_full_date(sub_window['end_date'])}"
        if sub_window["end_date"] is not None and not sub_window["is_expired"]
        else ("Subscription expired" if sub_window["is_expired"] else None)
    )

    if trainer_slot_count > 0 and default_slot_count == 0:
        overall_source = "trainer"
        active_program_key = program.key if upcoming_default_days > 0 else None
        active_program_name = (
            trainer_plans[0].title if len(trainer_plans) == 1 else f"{len(trainer_plans)} Assigned Plans"
        )
        selection_reason = (
            f"Assigned by your trainer this week • {upcoming_default_days} upcoming unassigned days use {program.name}"
            if upcoming_default_days > 0
            else "Assigned by your trainer"
        )
        repeat_rule = (
            f"Trainer-assigned schedule ({trainer_slot_count} training day"
            f"{'s' if trainer_slot_count != 1 else ''}/week)"
        )
        available_programs = (
            _build_available_programs_payload(program, recommended_key)
            if uses_defaults_anywhere
            else []
        )
        completed_cycles_total = (
            default_cycle_stats["completed_cycles_total"] if uses_defaults_anywhere else 0
        )
    elif trainer_slot_count > 0 and default_slot_count > 0:
        overall_source = "hybrid"
        active_program_key = program.key
        active_program_name = f"Day-Wise Schedule ({trainer_slot_count} Assigned · {default_slot_count} Default)"
        selection_reason = (
            f"{trainer_slot_count} day{'s' if trainer_slot_count != 1 else ''} assigned by trainer/gym • "
            f"{default_slot_count} unassigned day{'s' if default_slot_count != 1 else ''} auto-filled from {program.name}"
        )
        repeat_rule = (
            f"Repeats every week ({total_sess} workouts/week). Assigned dates & weeks run your trainer's workout; "
            f"other valid subscription days automatically run {program.name}."
        )
        available_programs = _build_available_programs_payload(program, recommended_key)
        completed_cycles_total = default_cycle_stats["completed_cycles_total"]
    else:
        overall_source = "default"
        active_program_key = program.key
        active_program_name = program.name
        selection_reason = (
            f"Subscription expired on {_fmt_full_date(sub_window['end_date'])}. Renew your plan to unlock upcoming workouts."
            if sub_window["is_expired"] and sub_window["end_date"]
            else (
                "Subscription is not active. Renew your plan to unlock upcoming workouts."
                if sub_window["is_expired"]
                else (f"{reason} • {sub_end_text}" if sub_end_text else reason)
            )
        )
        repeat_rule = (
            "Renew your gym membership to resume your weekly workout schedule."
            if sub_window["is_expired"]
            else (
                f"Repeats every week ({program.repeat_frequency_label} • {total_sess} workouts/week). "
                f"Once all {total_sess} workouts finish, the cycle repeats every Monday"
                + (f" through {_fmt_short_date(sub_window['end_date'])}." if sub_window["end_date"] else ".")
            )
        )
        available_programs = (
            [] if sub_window["is_expired"] else _build_available_programs_payload(program, recommended_key)
        )
        completed_cycles_total = default_cycle_stats["completed_cycles_total"]

    return {
        "source": overall_source,
        "has_trainer_workouts": trainer_slot_count > 0 or upcoming_trainer_days > 0,
        "active_program_key": active_program_key,
        "active_program_name": active_program_name,
        "selection_reason": selection_reason,
        "repeat_rule": repeat_rule,
        "week_offset": safe_week_offset,
        "max_week_offset": max_week_offset,
        "week_start": view_week_start,
        "week_end": view_week_end,
        "next_repeat_date": next_repeat,
        "subscription_start_date": sub_window["start_date"],
        "subscription_end_date": sub_window["end_date"],
        "subscription_status": sub_window["status"],
        "subscription_days_remaining": sub_window["days_remaining"],
        "completed_sessions_this_week": completed_slots_count,
        "total_sessions_per_week": total_sess,
        "week_cycle_completed": total_sess > 0 and completed_slots_count >= total_sess,
        "completed_cycles_total": completed_cycles_total,
        "today_workout_uuid": today_uuid,
        "today_workout_title": today_title,
        "weekly_schedule": slots,
        "upcoming_days_total": upcoming_days_total,
        "upcoming_trainer_days": upcoming_trainer_days,
        "upcoming_default_days": upcoming_default_days,
        "upcoming_days": upcoming_days,
        "available_programs": available_programs,
    }
