"""Specificity-based day warm-up generator using the 3-Step Formula (Raise, Mobilize & Activate, Rehearse).

Matches each day's scheduled workout (default or trainer-assigned) to a targeted 5-10 min
warm-up routine targeting the exact joints and muscle groups about to be trained, with
gender-matched GIF assets (male_image/ or female_image/) and Google Material Symbols SVGs.
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from app.services.default_workouts import _member_gender_label


@dataclass(frozen=True)
class WarmupExerciseTemplate:
    name: str
    phase: str  # "Raise" | "Mobilize & Activate" | "Rehearse"
    prescription: str
    cue: str
    slug: str
    svg_icon: str
    duration_seconds: int = 90
    rehearse_first_lift: bool = False


@dataclass(frozen=True)
class WarmupProfileTemplate:
    profile_key: str
    title: str
    workout_match_label: str
    focus_areas: str
    duration_minutes: int
    svg_icon: str
    exercises: tuple[WarmupExerciseTemplate, ...]


THREE_STEP_FORMULA: tuple[dict[str, str], ...] = (
    {
        "step": "1",
        "title": "Raise",
        "duration": "2–3 mins",
        "description": "Light cardio movement to raise heart rate and break a light sweat.",
        "svg_icon": "local_fire_department",
    },
    {
        "step": "2",
        "title": "Mobilize & Activate",
        "duration": "3–4 mins",
        "description": "Move the specific joints you are about to load and activate supporting muscles.",
        "svg_icon": "self_improvement",
    },
    {
        "step": "3",
        "title": "Rehearse",
        "duration": "2–3 mins",
        "description": "Practice your first main exercise with bodyweight or very light load before working sets.",
        "svg_icon": "fitness_center",
    },
)


WARMUP_PROFILES: dict[str, WarmupProfileTemplate] = {
    "upper_body": WarmupProfileTemplate(
        profile_key="upper_body",
        title="Upper Body / Push-Pull Warm-Up",
        workout_match_label="Upper Body / Push-Pull",
        focus_areas="Shoulders, chest, upper back, elbows",
        duration_minutes=7,
        svg_icon="accessibility_new",
        exercises=(
            WarmupExerciseTemplate(
                name="Light Cardio (Arm Swings / Rowing)",
                phase="Raise",
                prescription="2 min",
                cue="Easy rhythmic pace with relaxed shoulders.",
                slug="rowing_machine",
                svg_icon="rowing",
                duration_seconds=120,
            ),
            WarmupExerciseTemplate(
                name="Band Pull-Aparts & Scapular Push-Ups",
                phase="Mobilize & Activate",
                prescription="2 × 12",
                cue="Squeeze shoulder blades smoothly.",
                slug="band_pull_aparts",
                svg_icon="accessibility_new",
                duration_seconds=90,
            ),
            WarmupExerciseTemplate(
                name="Thoracic Rotations & Shoulder Openers",
                phase="Mobilize & Activate",
                prescription="8 / side",
                cue="Rotate through upper back with square hips.",
                slug="cross_chest_shoulder_stretches",
                svg_icon="self_improvement",
                duration_seconds=90,
            ),
            WarmupExerciseTemplate(
                name="Light Warm-Up Sets of First Lift",
                phase="Rehearse",
                prescription="1–2 light sets",
                cue="40–50% working weight with braced core.",
                slug="push-ups",
                svg_icon="fitness_center",
                duration_seconds=120,
                rehearse_first_lift=True,
            ),
        ),
    ),
    "lower_body": WarmupProfileTemplate(
        profile_key="lower_body",
        title="Lower Body / Leg Day Warm-Up",
        workout_match_label="Lower Body / Leg Day",
        focus_areas="Hips, knees, ankles, glutes, core",
        duration_minutes=8,
        svg_icon="directions_walk",
        exercises=(
            WarmupExerciseTemplate(
                name="Incline Walk or Light Cycling",
                phase="Raise",
                prescription="2 min",
                cue="Gentle warmth through quads and hips.",
                slug="stationary_bike",
                svg_icon="pedal_bike",
                duration_seconds=120,
            ),
            WarmupExerciseTemplate(
                name="Leg Swings & Ankle Rocks",
                phase="Mobilize & Activate",
                prescription="10 / side",
                cue="Smooth swings and knee-over-toe rocks.",
                slug="side_leg_lift (using_resistance_bands)",
                svg_icon="directions_walk",
                duration_seconds=120,
            ),
            WarmupExerciseTemplate(
                name="Glute Bridges & Bodyweight Squats",
                phase="Mobilize & Activate",
                prescription="2 × 12",
                cue="Pause at top of bridges, balanced squats.",
                slug="glute_bridges",
                svg_icon="sports_gymnastics",
                duration_seconds=120,
            ),
            WarmupExerciseTemplate(
                name="Empty-Barbell or Goblet Warm-Up Squats",
                phase="Rehearse",
                prescription="1–2 light sets",
                cue="Match stance width and depth lightly.",
                slug="goblet_squat",
                svg_icon="fitness_center",
                duration_seconds=120,
                rehearse_first_lift=True,
            ),
        ),
    ),
    "cardio": WarmupProfileTemplate(
        profile_key="cardio",
        title="Running / Cardio Warm-Up",
        workout_match_label="Running or Cardio",
        focus_areas="Calves, hip flexors, hamstrings, lungs",
        duration_minutes=8,
        svg_icon="directions_run",
        exercises=(
            WarmupExerciseTemplate(
                name="Brisk Walk into a Slow Jog",
                phase="Raise",
                prescription="3 min",
                cue="Gradually lift cadence to a light jog.",
                slug="treadmill_jog",
                svg_icon="directions_run",
                duration_seconds=180,
            ),
            WarmupExerciseTemplate(
                name="Walking Knee Hugs & Heel-to-Butt Kicks",
                phase="Mobilize & Activate",
                prescription="20m",
                cue="Stay tall to open hips and hamstrings.",
                slug="butt_kicks",
                svg_icon="self_improvement",
                duration_seconds=120,
            ),
            WarmupExerciseTemplate(
                name="A-Skips or High Knees",
                phase="Mobilize & Activate",
                prescription="2 × 20s",
                cue="Soft mid-foot strike with crisp arm drive.",
                slug="high_knees",
                svg_icon="sprint",
                duration_seconds=60,
            ),
            WarmupExerciseTemplate(
                name="Short Progressive Strides",
                phase="Rehearse",
                prescription="2–3 strides",
                cue="Build smoothly to 75% effort then float down.",
                slug="treadmill_running",
                svg_icon="directions_run",
                duration_seconds=120,
            ),
        ),
    ),
    "full_body": WarmupProfileTemplate(
        profile_key="full_body",
        title="HIIT / Full Body Warm-Up",
        workout_match_label="HIIT or Full Body",
        focus_areas="Total body joints, heart rate, core",
        duration_minutes=7,
        svg_icon="sports_gymnastics",
        exercises=(
            WarmupExerciseTemplate(
                name="Jumping Jacks or Jump Rope",
                phase="Raise",
                prescription="2 min",
                cue="Light landing on balls of feet.",
                slug="jumping_jacks",
                svg_icon="local_fire_department",
                duration_seconds=120,
            ),
            WarmupExerciseTemplate(
                name="World's Greatest Stretch (Lunge + Twist)",
                phase="Mobilize & Activate",
                prescription="5 / side",
                cue="Elbow to instep then reach skyward.",
                slug="lunges",
                svg_icon="self_improvement",
                duration_seconds=120,
            ),
            WarmupExerciseTemplate(
                name="Inchworms to Push-Up",
                phase="Mobilize & Activate",
                prescription="6–8 reps",
                cue="Walk out to braced plank, 1 clean push-up.",
                slug="push-ups",
                svg_icon="sports_gymnastics",
                duration_seconds=90,
            ),
            WarmupExerciseTemplate(
                name="Low-Impact Rehearsal of Circuit Moves",
                phase="Rehearse",
                prescription="1–2 light rounds",
                cue="Smooth half-speed practice before working sets.",
                slug="bodyweight_squats",
                svg_icon="exercise",
                duration_seconds=90,
                rehearse_first_lift=True,
            ),
        ),
    ),
    "core": WarmupProfileTemplate(
        profile_key="core",
        title="Core & Abs Warm-Up",
        workout_match_label="Core & Abs",
        focus_areas="Spine, hip flexors, obliques, deep core",
        duration_minutes=6,
        svg_icon="self_improvement",
        exercises=(
            WarmupExerciseTemplate(
                name="Light Jumping Jacks or Brisk March",
                phase="Raise",
                prescription="2 min",
                cue="Gentle heart-rate lift with loose arms.",
                slug="jumping_jacks",
                svg_icon="local_fire_department",
                duration_seconds=120,
            ),
            WarmupExerciseTemplate(
                name="Cat-Cow Spine Mobility & Glute Bridges",
                phase="Mobilize & Activate",
                prescription="2 × 10",
                cue="Smooth spine motion and glute squeeze.",
                slug="cat_stretches",
                svg_icon="self_improvement",
                duration_seconds=90,
            ),
            WarmupExerciseTemplate(
                name="High-Plank Bracing Activation",
                phase="Mobilize & Activate",
                prescription="2 × 20s",
                cue="Exhale, ribs down, neutral lower back.",
                slug="plank",
                svg_icon="sports_gymnastics",
                duration_seconds=60,
            ),
            WarmupExerciseTemplate(
                name="Slow Controlled Core Rehearsal",
                phase="Rehearse",
                prescription="1 light set",
                cue="8 slow bodyweight reps of opening move.",
                slug="russian_twists",
                svg_icon="exercise",
                duration_seconds=90,
                rehearse_first_lift=True,
            ),
        ),
    ),
    "sports": WarmupProfileTemplate(
        profile_key="sports",
        title="Sports & Agility Warm-Up",
        workout_match_label="Sports (Cricket, Football, etc.)",
        focus_areas="Multi-directional agility, reaction, joints",
        duration_minutes=9,
        svg_icon="sports_soccer",
        exercises=(
            WarmupExerciseTemplate(
                name="Light Jog + Side Shuffles + Carioca",
                phase="Raise",
                prescription="3 min",
                cue="Stay light across forward & lateral steps.",
                slug="treadmill_jog",
                svg_icon="directions_run",
                duration_seconds=180,
            ),
            WarmupExerciseTemplate(
                name='Dynamic Hip Openers ("Open / Close Gate")',
                phase="Mobilize & Activate",
                prescription="10 / side",
                cue="High knee out and in to unlock hips.",
                slug="side_lunge",
                svg_icon="self_improvement",
                duration_seconds=120,
            ),
            WarmupExerciseTemplate(
                name="Pogo Hops & Decelerations",
                phase="Mobilize & Activate",
                prescription="2 × 15s",
                cue="Springy ankles and crisp landing control.",
                slug="jump_rope",
                svg_icon="sprint",
                duration_seconds=90,
            ),
            WarmupExerciseTemplate(
                name="Light Practice Drills (Throws, Dribbles, Swings)",
                phase="Rehearse",
                prescription="2–3 min",
                cue="Ramp gradually from 50% to 80% game speed.",
                slug="kettlebell_swings",
                svg_icon="sports_cricket",
                duration_seconds=150,
            ),
        ),
    ),
}


def classify_warmup_profile_key(
    *,
    workout_type: str | None = None,
    category: str | None = None,
    title: str | None = None,
    goal: str | None = None,
) -> str:
    """Resolve the best-fit specificity warm-up profile key for any workout."""
    wt = str(workout_type or "").strip().lower()
    if wt in {"chest", "back", "shoulders", "arms", "push", "pull", "upper_body"}:
        return "upper_body"
    if wt in {"legs", "lower_body"}:
        return "lower_body"
    if wt == "cardio":
        return "cardio"
    if wt == "core":
        return "core"
    if wt == "full_body":
        return "full_body"
    if wt == "sports":
        return "sports"

    combined = f"{category or ''} {title or ''} {goal or ''}".lower()
    if any(kw in combined for kw in ("cricket", "football", "soccer", "basketball", "tennis", "badminton", "sport", "agility", "athletic")):
        return "sports"
    if any(kw in combined for kw in ("cardio", "run", "jog", "sprint", "treadmill", "endurance", "conditioning", "stamina")):
        return "cardio"
    if any(kw in combined for kw in ("leg", "glute", "lower", "squat", "deadlift", "hamstring", "quad", "calf")):
        return "lower_body"
    if any(kw in combined for kw in ("hiit", "full body", "full-body", "circuit", "total body", "metabolic")):
        return "full_body"
    if any(kw in combined for kw in ("core", "abs", "abdominal", "oblique", "plank")):
        return "core"
    if any(kw in combined for kw in ("upper", "chest", "back", "shoulder", "arm", "bicep", "tricep", "push", "pull", "bench", "row")):
        return "upper_body"
    return "full_body"


def _extract_first_exercise_info(
    today_workout: dict[str, Any] | None,
    sessions: list[dict[str, Any]],
) -> tuple[str | None, str | None]:
    candidates: list[dict[str, Any]] = []
    if isinstance(today_workout, dict) and isinstance(today_workout.get("exercises"), list):
        candidates = [e for e in today_workout["exercises"] if isinstance(e, dict)]
    if not candidates:
        for sess in sessions:
            if isinstance(sess, dict) and isinstance(sess.get("exercises"), list):
                candidates = [e for e in sess["exercises"] if isinstance(e, dict)]
                if candidates:
                    break
    if not candidates:
        candidates = [s for s in sessions if isinstance(s, dict) and (s.get("name") or s.get("exercise_name"))]
    if not candidates:
        return None, None
    first = candidates[0]
    name = str(first.get("name") or first.get("exercise_name") or first.get("title") or "").strip() or None
    slug = str(first.get("slug") or first.get("exerciseId") or first.get("exercise_id") or "").strip().lower() or None
    return name, slug


def build_workout_warmup(
    *,
    member: Any,
    workout_type: str | None = None,
    category: str | None = None,
    title: str | None = None,
    goal: str | None = None,
    today_workout: dict[str, Any] | None = None,
    sessions: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """Build a complete, gender-personalized specificity warm-up routine for a workout."""
    profile_key = classify_warmup_profile_key(
        workout_type=workout_type,
        category=category,
        title=title,
        goal=goal,
    )
    profile = WARMUP_PROFILES[profile_key]
    gender = _member_gender_label(member)
    folder = "female_image" if gender == "Female" else "male_image"
    first_ex_name, first_ex_slug = _extract_first_exercise_info(today_workout, sessions or [])

    exercises_out: list[dict[str, Any]] = []
    for ex in profile.exercises:
        ex_name = ex.name
        ex_slug = ex.slug
        if ex.rehearse_first_lift and first_ex_name:
            ex_name = f"Light Warm-Up Sets: {first_ex_name}"
            if first_ex_slug:
                ex_slug = first_ex_slug
        exercises_out.append(
            {
                "name": ex_name,
                "phase": ex.phase,
                "prescription": ex.prescription,
                "cue": ex.cue,
                "slug": ex_slug,
                "gender": gender,
                "image": f"{folder}/{ex_slug}.gif",
                "svg_icon": ex.svg_icon,
                "duration_seconds": ex.duration_seconds,
            }
        )

    return {
        "profile_key": profile.profile_key,
        "title": profile.title,
        "workout_match_label": profile.workout_match_label,
        "focus_areas": profile.focus_areas,
        "duration_minutes": profile.duration_minutes,
        "svg_icon": profile.svg_icon,
        "formula_steps": [dict(step) for step in THREE_STEP_FORMULA],
        "exercises": exercises_out,
    }
