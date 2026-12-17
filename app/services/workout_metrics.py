"""Day-based workout duration, active energy, assignment, and month-wise consistency helpers."""
from __future__ import annotations

import calendar
from datetime import UTC, date, datetime, timedelta, tzinfo
from typing import Any
from zoneinfo import ZoneInfo

from app.services.member_activity import DEFAULT_WEIGHT_KG, estimate_session_active_calories

_EXERCISE_NAME_KEYS = ("name", "title", "exercise_name", "exercise")
_DURATION_KEYS = ("duration_minutes", "duration")
_CALORIE_KEYS = ("calories_kcal", "calories", "estimated_calories", "calories_burned", "active_calories")


def _safe_positive_int(record: dict[str, Any], keys: tuple[str, ...]) -> int | None:
    for key in keys:
        raw = record.get(key)
        if raw is None or raw == "":
            continue
        try:
            num = float(raw)
        except (TypeError, ValueError):
            continue
        if num > 0:
            return int(round(num))
    return None


def _is_exercise_dict(item: Any) -> bool:
    if not isinstance(item, dict):
        return False
    for key in _EXERCISE_NAME_KEYS:
        val = item.get(key)
        if isinstance(val, (str, int, float)) and str(val).strip():
            return True
    return False


def _extract_iso_dates(item: dict[str, Any]) -> list[str]:
    out: list[str] = []
    single = str(item.get("date") or "").strip()
    if len(single) >= 10:
        out.append(single[:10])
    raw_dates = item.get("dates")
    if isinstance(raw_dates, list):
        for raw in raw_dates:
            val = str(raw or "").strip()
            if len(val) >= 10:
                out.append(val[:10])
    return out


def _has_weekday_tag(item: dict[str, Any]) -> bool:
    raw_days = item.get("days")
    if isinstance(raw_days, list) and any(str(d or "").strip() for d in raw_days):
        return True
    return bool(str(item.get("day") or "").strip() or str(item.get("weekday") or "").strip())


def _has_schedule_tag(item: dict[str, Any]) -> bool:
    return bool(_extract_iso_dates(item) or _has_weekday_tag(item))


def _matches_explicit_date(item: dict[str, Any], target_date: date) -> bool:
    target_iso = target_date.isoformat()
    return target_iso in _extract_iso_dates(item)


def _matches_weekday_tag(item: dict[str, Any], target_date: date) -> bool:
    weekday_full = target_date.strftime("%A").lower()
    weekday_short = target_date.strftime("%a").lower()

    raw_days = item.get("days")
    if isinstance(raw_days, list):
        for raw in raw_days:
            tok = str(raw or "").strip().lower()
            if not tok:
                continue
            if tok in {"daily", "every day", "everyday", "all", "all days"}:
                return True
            if tok == weekday_full or tok == weekday_short or tok.startswith(weekday_short):
                return True

    raw_day = str(item.get("day") or item.get("weekday") or "").strip().lower()
    if not raw_day:
        return False
    if raw_day in {"daily", "every day", "everyday", "all", "all days"}:
        return True
    tokens = [tok.strip() for tok in raw_day.replace("/", ",").replace("|", ",").split(",") if tok.strip()]
    for tok in tokens:
        if tok == weekday_full or tok == weekday_short or tok.startswith(weekday_short):
            return True
    return False


def _is_date_excluded(item: dict[str, Any], target_date: date) -> bool:
    raw_excluded = item.get("excluded_dates")
    if not isinstance(raw_excluded, list):
        return False
    target_iso = target_date.isoformat()
    return any(str(val or "").strip()[:10] == target_iso for val in raw_excluded)


def _matches_target_date(item: dict[str, Any], target_date: date) -> bool:
    if _is_date_excluded(item, target_date):
        return False
    if _matches_explicit_date(item, target_date):
        return True
    if _has_weekday_tag(item):
        return _matches_weekday_tag(item, target_date)
    return False


def plan_date_match_priority(
    *,
    starts_at: date | None,
    ends_at: date | None,
    sessions: list[dict[str, Any]],
    target_date: date,
) -> int:
    """Return match specificity for `target_date` (0 = not scheduled).

    Priority tiers:
      3 = explicit calendar date (`date` / `dates`) match or single-day `[starts_at == ends_at == target_date]`
      2 = date-bounded week/range plan (`starts_at` or `ends_at` set) matching `target_date`
      1 = ongoing recurring weekday or unbounded plan matching `target_date`
    """
    if starts_at is not None and target_date < starts_at:
        return 0
    if ends_at is not None and target_date > ends_at:
        return 0

    dict_sessions = [item for item in sessions if isinstance(item, dict)]
    if any(_is_date_excluded(item, target_date) for item in dict_sessions) and not any(
        _matches_target_date(item, target_date) for item in dict_sessions
    ):
        return 0

    tagged = [item for item in dict_sessions if _has_schedule_tag(item)]
    if not tagged:
        if starts_at is not None and ends_at is not None and starts_at == ends_at == target_date:
            return 3
        if starts_at is not None or ends_at is not None:
            return 2
        return 1

    best = 0
    for item in tagged:
        if not _matches_target_date(item, target_date):
            continue
        if _matches_explicit_date(item, target_date) or (
            starts_at is not None and ends_at is not None and starts_at == ends_at == target_date
        ):
            best = max(best, 3)
        elif starts_at is not None or ends_at is not None:
            best = max(best, 2)
        else:
            best = max(best, 1)
    return best


def resolve_gym_tz(gym: Any | None) -> tzinfo:
    raw_tz = getattr(gym, "timezone", None) if gym is not None else None
    if isinstance(raw_tz, str) and raw_tz.strip():
        try:
            return ZoneInfo(raw_tz.strip())
        except Exception:
            pass
    return UTC


def parse_completion_local_date(completed_at: Any, tz: tzinfo = UTC) -> date | None:
    if not completed_at:
        return None
    if isinstance(completed_at, datetime):
        dt = completed_at
    else:
        raw = str(completed_at).strip()
        if not raw:
            return None
        try:
            dt = datetime.fromisoformat(raw.replace("Z", "+00:00"))
        except ValueError:
            try:
                return date.fromisoformat(raw[:10])
            except ValueError:
                return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=UTC)
    return dt.astimezone(tz).date()


def is_plan_scheduled_for_date(
    *,
    starts_at: date | None,
    ends_at: date | None,
    sessions: list[dict[str, Any]],
    target_date: date,
) -> bool:
    """Return True when a workout plan is active and scheduled on `target_date`."""
    return (
        plan_date_match_priority(
            starts_at=starts_at,
            ends_at=ends_at,
            sessions=sessions,
            target_date=target_date,
        )
        > 0
    )


def extract_day_workout_item(
    sessions: list[dict[str, Any]],
    target_date: date,
) -> dict[str, Any] | None:
    """Return the session item for `target_date` (or None if day-tagged plan has a rest day)."""
    if not sessions:
        return None
    tagged = [item for item in sessions if isinstance(item, dict) and _has_schedule_tag(item)]
    if tagged:
        # Prefer explicit date match before weekday match
        for item in tagged:
            if not _is_date_excluded(item, target_date) and _matches_explicit_date(item, target_date):
                return item
        for item in tagged:
            if _matches_target_date(item, target_date):
                return item
        return None
    return sessions[0]


def collect_day_exercises(
    today_workout: dict[str, Any] | None,
    sessions: list[dict[str, Any]],
) -> list[dict[str, Any]]:
    """Extract the exercise entries for today's workout consistently with the mobile app."""
    if isinstance(today_workout, dict) and isinstance(today_workout.get("exercises"), list):
        nested = [ex for ex in today_workout["exercises"] if _is_exercise_dict(ex)]
        if nested:
            return nested

    nested_sessions: list[dict[str, Any]] = []
    for item in sessions:
        if isinstance(item, dict) and isinstance(item.get("exercises"), list):
            for ex in item["exercises"]:
                if _is_exercise_dict(ex):
                    nested_sessions.append(ex)
    if nested_sessions:
        return nested_sessions

    flat = [item for item in sessions if _is_exercise_dict(item)]
    if flat:
        return flat

    if isinstance(today_workout, dict) and _is_exercise_dict(today_workout):
        return [today_workout]

    return []


def estimate_workout_duration_minutes(
    *,
    today_workout: dict[str, Any] | None,
    sessions: list[dict[str, Any]],
    is_assigned_today: bool = True,
) -> int:
    """Compute how many minutes today's assigned workout takes."""
    if not is_assigned_today:
        return 0

    if isinstance(today_workout, dict):
        explicit = _safe_positive_int(today_workout, _DURATION_KEYS)
        if explicit is not None:
            return explicit

    exercises = collect_day_exercises(today_workout, sessions)
    explicit_sum = sum(_safe_positive_int(ex, _DURATION_KEYS) or 0 for ex in exercises)
    if explicit_sum > 0:
        return explicit_sum

    if exercises:
        # Matches frontend assignedWorkoutPlans.ts (max(15, count * 8) minutes)
        return max(15, len(exercises) * 8)

    return 30


def resolve_workout_intensity(level: str | None, goal: str | None) -> str:
    combined = f"{level or ''} {goal or ''}".lower()
    if any(
        kw in combined
        for kw in ("hiit", "advanced", "intense", "fat loss", "conditioning", "circuit", "athletic", "cardio", "crossfit")
    ):
        return "vigorous"
    if any(
        kw in combined
        for kw in ("recovery", "mobility", "stretch", "yoga", "pilates", "rehab", "deload", "light")
    ):
        return "light"
    return "moderate"


def estimate_workout_energy_kcal(
    *,
    duration_minutes: int,
    today_workout: dict[str, Any] | None,
    level: str | None,
    goal: str | None,
    weight_kg: float | None = None,
) -> int:
    """Compute active energy (kcal) for today's workout using explicit value or ACSM net METs."""
    if isinstance(today_workout, dict):
        explicit = _safe_positive_int(today_workout, _CALORIE_KEYS)
        if explicit is not None:
            return explicit

    if duration_minutes <= 0:
        return 0

    effective_weight = (
        float(weight_kg)
        if isinstance(weight_kg, (int, float)) and 25.0 <= float(weight_kg) <= 300.0
        else DEFAULT_WEIGHT_KG
    )
    intensity = resolve_workout_intensity(level, goal)
    return estimate_session_active_calories(
        activity_type="gym_workout",
        intensity=intensity,
        duration_minutes=duration_minutes,
        weight_kg=effective_weight,
    )


def compute_monthly_workout_consistency(
    *,
    completions: list[Any],
    plans: list[Any],
    today: date,
    tz: tzinfo = UTC,
) -> dict[str, Any]:
    """Compute full-month workout consistency for the entire current calendar month."""
    month_start = date(today.year, today.month, 1)
    days_in_month = calendar.monthrange(today.year, today.month)[1]
    month_end = date(today.year, today.month, days_in_month)

    completed_dates_in_month: set[date] = set()
    for entry in completions:
        if not isinstance(entry, dict):
            continue
        if str(entry.get("status") or "completed").lower() != "completed":
            continue
        completed_day = parse_completion_local_date(entry.get("completed_at"), tz)
        if completed_day is not None and month_start <= completed_day <= month_end:
            completed_dates_in_month.add(completed_day)

    scheduled_days_in_month = 0
    scheduled_days_elapsed = 0
    if plans:
        cursor = month_start
        while cursor <= month_end:
            for plan in plans:
                plan_sessions = [
                    item for item in (getattr(plan, "sessions", None) or []) if isinstance(item, dict)
                ]
                if is_plan_scheduled_for_date(
                    starts_at=getattr(plan, "starts_at", None),
                    ends_at=getattr(plan, "ends_at", None),
                    sessions=plan_sessions,
                    target_date=cursor,
                ):
                    scheduled_days_in_month += 1
                    if cursor <= today:
                        scheduled_days_elapsed += 1
                    break
            cursor += timedelta(days=1)

    completed_days = len(completed_dates_in_month)
    target_days = max(scheduled_days_in_month, completed_days)
    elapsed_target_days = max(scheduled_days_elapsed, completed_days)
    if target_days == 0 and completed_days == 0 and not plans:
        consistency_pct = 0.0
    elif target_days > 0:
        consistency_pct = min(100.0, round((completed_days / target_days) * 100.0, 1))
    else:
        consistency_pct = 0.0

    return {
        "monthly_consistency": consistency_pct,
        "monthly_completed_days": completed_days,
        "monthly_target_days": target_days,
        "monthly_elapsed_target_days": elapsed_target_days,
        "monthly_total_days": days_in_month,
        "monthly_month_label": today.strftime("%b %Y"),
    }
