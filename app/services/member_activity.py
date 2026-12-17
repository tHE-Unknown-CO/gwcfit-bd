"""Daily activity tracking, personalized energy calculations, goals, and privacy helpers."""
from __future__ import annotations

from datetime import UTC, date, datetime, timedelta, timezone
from math import isfinite
from typing import Any

from app.schemas.member_dashboard import (
    ActivityDataSourceRecord,
    ActivityGoalSettings,
    ActivityGoalSettingsUpdate,
    ActivityNotificationPreferences,
    ActivitySessionRecord,
    DeviceSyncRecord,
    MemberActivityDay,
    MemberActivityPeriodSummary,
    MemberActivityStreaks,
    MemberActivitySync,
    MemberHealthSettings,
    MemberHealthSettingsUpdate,
)

# Private member health/activity keys stored in members.metadata (extra_data) that MUST NOT
# leak to gym staff (owners, receptionists, trainers) without explicit member consent.
PRIVATE_HEALTH_METADATA_KEYS = frozenset({
    "daily_activity",
    "daily_goal_settings",
    "daily_goal_history",
    "calorie_goal_history",
    "activity_utc_offset_minutes",
    "activity_sessions",
    "activity_sources",
    "device_sync_records",
    "health_settings",
    "notification_activity_prefs",
    "goal_notifications_sent",
    "progress_logs",
    "medical_conditions",
    "weight",
    "height",
    "bmi",
    "fitness_goals",
    "workout_completions",
    "meal_completions",
    "daily_nutrition_logs",
    "nutrition_reminder_settings",
    "nutrition_reminders_sent",
    "nutrition_reminder_sound_blob",
    "activity_sync_ids",
})

# Net MET tables (gross MET minus 1.0 resting MET so we estimate ACTIVE calories only).
ACTIVITY_NET_METS: dict[str, dict[str, float]] = {
    "walking": {"light": 1.8, "moderate": 2.5, "vigorous": 3.5},
    "running": {"light": 7.3, "moderate": 8.8, "vigorous": 10.5},
    "cycling": {"light": 3.0, "moderate": 5.8, "vigorous": 9.0},
    "gym_workout": {"light": 2.5, "moderate": 4.5, "vigorous": 7.0},
    "other": {"light": 2.0, "moderate": 3.5, "vigorous": 5.5},
}

DEFAULT_STRIDE_LENGTH_M = 0.75
DEFAULT_WEIGHT_KG = 70.0
MEASURED_STEP_SOURCES = frozenset({"ios_pedometer", "android_foreground", "health_kit", "health_connect"})
MEASURED_DISTANCE_SOURCES = frozenset({"health_kit", "health_connect", "gps"})


def redact_member_extra_data_for_staff(
    extra: dict[str, Any] | None,
    *,
    is_assigned_trainer: bool = False,
) -> dict[str, Any]:
    """Strip private member health, sensor, and activity records for non-self callers."""
    raw = extra if isinstance(extra, dict) else {}
    health = raw.get("health_settings") if isinstance(raw.get("health_settings"), dict) else {}
    allow_trainer_summary = bool(is_assigned_trainer and health.get("share_activity_with_trainer") is True)
    cleaned: dict[str, Any] = {}
    for key, value in raw.items():
        if key in PRIVATE_HEALTH_METADATA_KEYS:
            if allow_trainer_summary and key == "fitness_goals":
                cleaned[key] = value
            continue
        cleaned[key] = value
    return cleaned


def _safe_float(value: Any) -> float | None:
    try:
        num = float(value)
        return num if isfinite(num) else None
    except (TypeError, ValueError):
        return None


def resolve_stride_length_m(extra: dict[str, Any], saved: dict[str, Any] | None = None, is_today: bool = True) -> float:
    """Personalized stride length from member height/gender; preserves 0.75m default when height is absent."""
    if not is_today and saved and _safe_float(saved.get("stride_length_m")):
        return round(float(saved["stride_length_m"]), 4)
    height_cm = _safe_float(extra.get("height"))
    if height_cm is None or height_cm < 100.0 or height_cm > 250.0:
        return DEFAULT_STRIDE_LENGTH_M
    gender = str(extra.get("gender") or "").strip().lower()
    factor = 0.413 if gender in {"female", "f", "woman"} else 0.415
    stride = (height_cm * factor) / 100.0
    return round(min(max(stride, 0.55), 0.95), 4)


def estimate_resting_calories_day(extra: dict[str, Any], effective_weight_kg: float) -> int:
    """Separate resting BMR estimate (never added to active calories)."""
    height_cm = _safe_float(extra.get("height"))
    gender = str(extra.get("gender") or "").strip().lower()
    age_years = 30.0
    dob = extra.get("date_of_birth")
    if isinstance(dob, str) and len(dob) >= 4:
        try:
            birth = date.fromisoformat(dob[:10])
            age_years = max(13.0, min(95.0, (date.today() - birth).days / 365.25))
        except ValueError:
            pass
    if height_cm is not None and 100.0 <= height_cm <= 250.0:
        # Mifflin-St Jeor equation
        base = (10.0 * effective_weight_kg) + (6.25 * height_cm) - (5.0 * age_years)
        offset = -161.0 if gender in {"female", "f", "woman"} else 5.0
        return max(900, round(base + offset))
    return max(900, round(effective_weight_kg * 22.0))


def estimate_session_active_calories(
    activity_type: str,
    intensity: str,
    duration_minutes: int,
    weight_kg: float,
    distance_km: float | None = None,
) -> int:
    """Activity-specific net active calorie burn (excludes resting energy)."""
    if duration_minutes <= 0:
        return 0
    if activity_type == "running" and distance_km and distance_km > 0:
        # Running net energy cost ~0.95 kcal/kg/km (Margaria / ACSM net running cost)
        return max(1, round(distance_km * weight_kg * 0.95))
    if activity_type == "walking" and distance_km and distance_km > 0:
        return max(1, round(distance_km * weight_kg * 0.5))
    net_met = ACTIVITY_NET_METS.get(activity_type, ACTIVITY_NET_METS["other"]).get(intensity, 3.5)
    # Net active kcal = net_MET * 3.5 * weight_kg / 200 * duration_min
    return max(1, round((net_met * 3.5 * weight_kg / 200.0) * duration_minutes))


def active_calorie_target(extra: dict[str, Any]) -> int:
    goals = extra.get("fitness_goals", [])
    for goal in goals:
        if isinstance(goal, dict) and goal.get("status") == "active" and (goal.get("calories_goal") or 0) > 0:
            return int(goal["calories_goal"])
    goal_settings = extra.get("daily_goal_settings")
    if isinstance(goal_settings, dict) and (goal_settings.get("calories_goal") or 0) > 0:
        return int(goal_settings["calories_goal"])
    return 0


def get_activity_goal_settings(extra: dict[str, Any]) -> ActivityGoalSettings:
    raw = extra.get("daily_goal_settings") if isinstance(extra.get("daily_goal_settings"), dict) else {}
    legacy_cal = active_calorie_target(extra)
    merged = dict(raw)
    if "calories_goal" not in merged and legacy_cal > 0:
        merged["calories_goal"] = legacy_cal
    try:
        return ActivityGoalSettings(**merged)
    except Exception:
        return ActivityGoalSettings()


def update_activity_goal_settings(
    extra: dict[str, Any],
    update: ActivityGoalSettingsUpdate,
    now: datetime,
) -> tuple[dict[str, Any], ActivityGoalSettings]:
    """Update member's daily/weekly goals without altering previously recorded historical days."""
    current = get_activity_goal_settings(extra).model_dump()
    changes = update.model_dump(exclude_unset=True)
    current.update(changes)
    current["updated_at"] = now.isoformat()
    validated = ActivityGoalSettings(**current)

    updated_extra = {
        **extra,
        "daily_goal_settings": validated.model_dump(mode="json"),
    }

    # Keep active fitness_goals calorie target synchronized if calories_goal was changed
    if "calories_goal" in changes and changes["calories_goal"] is not None:
        goals = [dict(g) for g in extra.get("fitness_goals", []) if isinstance(g, dict)]
        active_idx = next((i for i, g in enumerate(goals) if g.get("status") == "active"), None)
        if active_idx is not None:
            goals[active_idx]["calories_goal"] = validated.calories_goal
            updated_extra["fitness_goals"] = goals
        updated_extra = record_calorie_target(updated_extra, now)

    updated_extra = snapshot_today(updated_extra, now)
    return updated_extra, validated


def get_member_health_settings(extra: dict[str, Any]) -> MemberHealthSettings:
    goals = get_activity_goal_settings(extra)
    raw_health = extra.get("health_settings") if isinstance(extra.get("health_settings"), dict) else {}
    raw_prefs = extra.get("notification_activity_prefs") if isinstance(extra.get("notification_activity_prefs"), dict) else {}
    raw_sources = extra.get("activity_sources") if isinstance(extra.get("activity_sources"), dict) else {}
    raw_devices = extra.get("device_sync_records") if isinstance(extra.get("device_sync_records"), dict) else {}

    default_source_ids = ("health_kit", "health_connect", "device_pedometer", "gps_location")
    data_sources: list[ActivityDataSourceRecord] = []
    for sid in default_source_ids:
        entry = raw_sources.get(sid) if isinstance(raw_sources.get(sid), dict) else {}
        try:
            data_sources.append(ActivityDataSourceRecord(source_id=sid, **entry))
        except Exception:
            data_sources.append(ActivityDataSourceRecord(source_id=sid))

    device_records: list[DeviceSyncRecord] = []
    last_synced_candidates: list[datetime] = []
    for dev_id, rec in raw_devices.items():
        if not isinstance(rec, dict):
            continue
        try:
            item = DeviceSyncRecord(
                device_id=str(dev_id),
                source=str(rec.get("source") or "dashboard"),
                last_synced_at=rec.get("last_synced_at"),
                last_activity_date=rec.get("last_activity_date"),
            )
            device_records.append(item)
            if item.last_synced_at:
                last_synced_candidates.append(item.last_synced_at)
        except Exception:
            continue

    try:
        notif_prefs = ActivityNotificationPreferences(**raw_prefs)
    except Exception:
        notif_prefs = ActivityNotificationPreferences()

    return MemberHealthSettings(
        goals=goals,
        background_sync_enabled=bool(raw_health.get("background_sync_enabled", True)),
        share_activity_with_trainer=bool(raw_health.get("share_activity_with_trainer", False)),
        data_sources=data_sources,
        notification_preferences=notif_prefs,
        device_sync_records=device_records,
        last_synced_at=max(last_synced_candidates) if last_synced_candidates else None,
    )


def update_member_health_settings(
    extra: dict[str, Any],
    payload: MemberHealthSettingsUpdate,
    now: datetime,
) -> tuple[dict[str, Any], MemberHealthSettings]:
    next_extra = dict(extra)
    raw_health = dict(extra.get("health_settings") or {}) if isinstance(extra.get("health_settings"), dict) else {}
    if payload.background_sync_enabled is not None:
        raw_health["background_sync_enabled"] = payload.background_sync_enabled
    if payload.share_activity_with_trainer is not None:
        raw_health["share_activity_with_trainer"] = payload.share_activity_with_trainer
    raw_health["updated_at"] = now.isoformat()
    next_extra["health_settings"] = raw_health

    if payload.data_sources is not None:
        sources = dict(extra.get("activity_sources") or {}) if isinstance(extra.get("activity_sources"), dict) else {}
        for src in payload.data_sources:
            dumped = src.model_dump(mode="json")
            sid = dumped.pop("source_id")
            sources[sid] = dumped
        next_extra["activity_sources"] = sources

    if payload.notification_preferences is not None:
        current_prefs = get_member_health_settings(next_extra).notification_preferences.model_dump()
        current_prefs.update(payload.notification_preferences.model_dump(exclude_unset=True))
        validated_prefs = ActivityNotificationPreferences(**current_prefs)
        next_extra["notification_activity_prefs"] = validated_prefs.model_dump(mode="json")

    return next_extra, get_member_health_settings(next_extra)


def disconnect_activity_source(
    extra: dict[str, Any],
    source_id: str,
    now: datetime,
) -> tuple[dict[str, Any], MemberHealthSettings]:
    sources = dict(extra.get("activity_sources") or {}) if isinstance(extra.get("activity_sources"), dict) else {}
    existing = dict(sources.get(source_id) or {}) if isinstance(sources.get(source_id), dict) else {}
    sources[source_id] = {
        **existing,
        "connected": False,
        "permission_status": existing.get("permission_status", "undetermined"),
        "disconnected_at": now.isoformat(),
    }
    next_extra = {**extra, "activity_sources": sources}
    return next_extra, get_member_health_settings(next_extra)


def clear_activity_history(extra: dict[str, Any]) -> tuple[dict[str, Any], int]:
    """Delete recorded daily activity history and device sync records while keeping goals/settings."""
    existing = extra.get("daily_activity") if isinstance(extra.get("daily_activity"), dict) else {}
    deleted_days = len(existing)
    next_extra = {
        **extra,
        "daily_activity": {},
        "device_sync_records": {},
        "activity_sync_ids": [],
        "goal_notifications_sent": {},
    }
    return next_extra, deleted_days


def record_calorie_target(extra: dict[str, Any], now: datetime) -> dict[str, Any]:
    events = list(extra.get("calorie_goal_history", []))
    target = active_calorie_target(extra)
    if not events or events[-1]["target"] != target:
        events.append({"effective_at": now.isoformat(), "target": target})
    return {**extra, "calorie_goal_history": events}


def historical_target(extra: dict[str, Any], day: date, offset: int) -> int:
    tz = timezone(timedelta(minutes=offset))
    for event in reversed(extra.get("calorie_goal_history", [])):
        if datetime.fromisoformat(event["effective_at"]).astimezone(tz).date() <= day:
            return event["target"]
    for goal in extra.get("fitness_goals", []):
        try:
            created = datetime.fromisoformat(goal["created_at"].replace("Z", "+00:00"))
            if created.astimezone(tz).date() <= day and (goal.get("calories_goal") or 0) > 0:
                return int(goal["calories_goal"])
        except (ValueError, KeyError, TypeError):
            continue
    return 0


def logged_calories(extra: dict[str, Any], day: date, offset: int) -> int:
    total = 0
    tz = timezone(timedelta(minutes=offset))
    for log in extra.get("progress_logs", []):
        try:
            stamp = datetime.fromisoformat(log["logged_at"].replace("Z", "+00:00"))
            if stamp.tzinfo is None:
                stamp = stamp.replace(tzinfo=UTC)
            if stamp.astimezone(tz).date() == day:
                total += max(0, int(log.get("calories_burned") or 0))
        except (ValueError, TypeError, KeyError):
            continue
    for completion in extra.get("workout_completions", []):
        try:
            stamp = datetime.fromisoformat(str(completion["completed_at"]).replace("Z", "+00:00"))
            if stamp.tzinfo is None:
                stamp = stamp.replace(tzinfo=UTC)
            if stamp.astimezone(tz).date() == day and completion.get("status") == "completed":
                total += max(0, int(completion.get("calories_burned") or 180))
        except (ValueError, TypeError, KeyError):
            continue
    return total


def activity_day(extra: dict[str, Any], day: date, offset: int, today: date) -> MemberActivityDay:
    saved = extra.get("daily_activity", {}).get(day.isoformat(), {})
    hours = saved.get("hourly_steps", [0] * 24)
    total_steps = sum(hours)
    is_today = day == today
    goal_settings = get_activity_goal_settings(extra)

    target = active_calorie_target(extra) if is_today else saved.get("calories_target", 0)
    steps_goal = goal_settings.steps_goal if is_today else int(saved.get("steps_goal", goal_settings.steps_goal))
    distance_goal_km = (
        goal_settings.distance_goal_km
        if is_today
        else float(saved.get("distance_goal_km", goal_settings.distance_goal_km))
    )
    active_minutes_goal = (
        goal_settings.active_minutes_goal
        if is_today
        else int(saved.get("active_minutes_goal", goal_settings.active_minutes_goal))
    )

    previous_logged = saved.get("calories_logged", saved.get("calories_completed", 0))
    logged = (
        previous_logged
        if not is_today and "calories_completed" in saved
        else max(previous_logged, logged_calories(extra, day, offset))
    )

    archived_weight = (
        saved.get("calorie_estimate_weight_kg")
        if not is_today and not saved.get("calorie_estimate_uses_default_weight")
        else None
    )
    weight_raw = archived_weight if archived_weight is not None else extra.get("weight")
    weight = _safe_float(weight_raw)
    has_weight = weight is not None and weight > 0
    effective_weight = weight if has_weight and weight is not None else DEFAULT_WEIGHT_KG
    uses_default_weight = not has_weight

    stride_m = resolve_stride_length_m(extra, saved=saved, is_today=is_today)

    # Reconstruct stored multi-activity sessions (walking/running/cycling/gym_workout)
    raw_sessions = saved.get("sessions", []) if isinstance(saved.get("sessions"), list) else []
    sessions: list[ActivitySessionRecord] = []
    session_active_calories = 0
    session_active_minutes = 0
    has_cycling_session = False
    for item in raw_sessions:
        if not isinstance(item, dict):
            continue
        try:
            est_cal = estimate_session_active_calories(
                str(item.get("activity_type") or "walking"),
                str(item.get("intensity") or "moderate"),
                int(item.get("duration_minutes") or 0),
                effective_weight,
                _safe_float(item.get("distance_km")),
            )
            measured_cal = item.get("active_calories")
            use_measured_cal = isinstance(measured_cal, int) and measured_cal > 0 and bool(item.get("is_measured", True))
            rec = ActivitySessionRecord(
                **{
                    **item,
                    "estimated_active_calories": est_cal,
                    "calories_is_measured": use_measured_cal,
                }
            )
            sessions.append(rec)
            session_active_calories += measured_cal if use_measured_cal and measured_cal is not None else est_cal
            session_active_minutes += rec.duration_minutes
            if rec.activity_type == "cycling":
                has_cycling_session = True
        except Exception:
            continue

    # Distance: prefer authorized measured distance (HealthKit/Health Connect/GPS) if valid, else personalized stride
    estimated_distance_km = round((total_steps * stride_m) / 1000.0, 4)
    stored_measured_dist = _safe_float(saved.get("measured_distance_km"))
    stored_dist_source = str(saved.get("distance_source") or "estimated_stride")
    max_plausible_stride_dist = max(1.0, (total_steps * 1.6) / 1000.0)
    if (
        stored_measured_dist is not None
        and stored_measured_dist > 0
        and stored_dist_source in MEASURED_DISTANCE_SOURCES
        and (has_cycling_session or total_steps == 0 or stored_measured_dist <= max_plausible_stride_dist)
    ):
        distance_km = round(stored_measured_dist, 4)
        distance_is_measured = True
        distance_source = stored_dist_source
    else:
        distance_km = estimated_distance_km
        distance_is_measured = False
        distance_source = "estimated_stride"

    # Active calories: ACSM level-walking active energy (0.5 kcal/kg/km) OR activity-specific session energy,
    # deduplicated against manually logged calories by taking max (never double counting overlapping activity).
    walk_estimated = round(estimated_distance_km * effective_weight * 0.5)
    estimated = max(walk_estimated, session_active_calories)
    calories = max(logged, estimated)
    if session_active_calories > max(walk_estimated, logged):
        calorie_source = "sessions"
    elif estimated > logged:
        calorie_source = "steps"
    elif logged > 0:
        calorie_source = "logged"
    else:
        calorie_source = "none"

    # Active minutes: measured/synced active_minutes OR sessions OR brisk-step cadence estimate (~100 steps/min)
    synced_active_mins = int(saved.get("active_minutes_reported") or 0)
    step_active_mins = round(total_steps / 100.0) if total_steps >= 100 else 0
    active_minutes = max(synced_active_mins, session_active_minutes, step_active_mins)

    resting_calories = estimate_resting_calories_day(extra, effective_weight)
    source = saved.get("source")
    steps_is_measured = bool(total_steps > 0 and source in MEASURED_STEP_SOURCES)
    data_sources = sorted({
        s for s in [source, distance_source if distance_is_measured else None, *(r.source for r in sessions)]
        if s and s != "dashboard" and s != "estimated_stride"
    })

    return MemberActivityDay(
        activity_date=day,
        steps=total_steps,
        distance_km=distance_km,
        hourly_steps=hours,
        calories_completed=calories,
        calories_logged=logged,
        calories_estimated=estimated,
        calories_source=calorie_source,
        calorie_estimate_weight_kg=effective_weight,
        calorie_estimate_uses_default_weight=uses_default_weight,
        calories_target=target,
        calories_remaining=max(0, target - calories),
        completion_percentage=round(calories / target * 100, 2) if target else 0,
        steps_goal=steps_goal,
        distance_goal_km=distance_goal_km,
        active_minutes=active_minutes,
        active_minutes_goal=active_minutes_goal,
        resting_calories_estimated=resting_calories,
        distance_source=distance_source,
        distance_is_measured=distance_is_measured,
        stride_length_m=stride_m,
        steps_is_measured=steps_is_measured,
        sessions=sessions,
        data_sources=data_sources,
        source=source,
        updated_at=saved.get("updated_at"),
    )


def merge_activity(
    extra: dict[str, Any],
    payload: MemberActivitySync,
    now: datetime,
) -> tuple[dict[str, Any], MemberActivityDay]:
    today = now.astimezone(timezone(timedelta(minutes=payload.utc_offset_minutes))).date()
    key = payload.activity_date.isoformat()
    history = dict(extra.get("daily_activity", {}))
    saved = dict(history.get(key, {}))
    devices = dict(saved.get("devices", {}))

    # Idempotency guard for retried offline sync batches
    seen_sync_ids = list(extra.get("activity_sync_ids", [])) if isinstance(extra.get("activity_sync_ids"), list) else []
    already_processed_sync = bool(payload.client_sync_id and payload.client_sync_id in seen_sync_ids)

    if not already_processed_sync:
        if payload.hourly_steps is not None:
            previous = devices.get(payload.device_id, [0] * 24)
            devices[payload.device_id] = [max(a, b) for a, b in zip(previous, payload.hourly_steps)]
            # Deduplicate multiple phones / HealthKit / Health Connect observing the same walk:
            # use the largest daily device total rather than summing both.
            saved["hourly_steps"] = max(devices.values(), key=sum)
            saved["devices"] = devices
            saved["source"] = payload.source

        if payload.measured_distance_km is not None and payload.measured_distance_km > 0:
            prev_dist = _safe_float(saved.get("measured_distance_km")) or 0.0
            if payload.measured_distance_km >= prev_dist:
                saved["measured_distance_km"] = round(payload.measured_distance_km, 4)
                saved["distance_source"] = payload.distance_source or (
                    payload.source if payload.source in MEASURED_DISTANCE_SOURCES else "gps"
                )

        if payload.active_minutes is not None and payload.active_minutes > 0:
            saved["active_minutes_reported"] = max(
                int(saved.get("active_minutes_reported") or 0),
                int(payload.active_minutes),
            )

        if payload.sessions:
            existing_sessions = (
                [dict(s) for s in saved.get("sessions", []) if isinstance(s, dict)]
                if isinstance(saved.get("sessions"), list)
                else []
            )
            by_id = {str(s.get("session_id")): s for s in existing_sessions if s.get("session_id")}
            for incoming in payload.sessions:
                by_id[incoming.session_id] = incoming.model_dump(mode="json")
            saved["sessions"] = list(by_id.values())[:50]

        if payload.client_sync_id:
            seen_sync_ids.append(payload.client_sync_id)
            seen_sync_ids = seen_sync_ids[-200:]

    goal_settings = get_activity_goal_settings(extra)
    if "calories_target" not in saved or payload.activity_date == today:
        saved["calories_target"] = (
            active_calorie_target(extra)
            if payload.activity_date == today
            else historical_target(extra, payload.activity_date, payload.utc_offset_minutes)
        )
    if "steps_goal" not in saved or payload.activity_date == today:
        saved["steps_goal"] = goal_settings.steps_goal
    if "distance_goal_km" not in saved or payload.activity_date == today:
        saved["distance_goal_km"] = goal_settings.distance_goal_km
    if "active_minutes_goal" not in saved or payload.activity_date == today:
        saved["active_minutes_goal"] = goal_settings.active_minutes_goal

    saved["updated_at"] = now.isoformat()
    history[key] = saved

    device_sync_records = (
        dict(extra.get("device_sync_records", {}))
        if isinstance(extra.get("device_sync_records"), dict)
        else {}
    )
    device_sync_records[payload.device_id] = {
        "source": payload.source,
        "last_synced_at": now.isoformat(),
        "last_activity_date": key,
    }

    result_extra: dict[str, Any] = {
        **extra,
        "daily_activity": history,
        "device_sync_records": device_sync_records,
        "activity_sync_ids": seen_sync_ids,
    }
    if payload.activity_date == today:
        result_extra["activity_utc_offset_minutes"] = payload.utc_offset_minutes

    result = activity_day(result_extra, payload.activity_date, payload.utc_offset_minutes, today)
    history[key] = {**saved, **result.model_dump(mode="json")}
    return result_extra, result


def compute_activity_aggregates(
    extra: dict[str, Any],
    offset: int,
    today: date,
) -> tuple[MemberActivityPeriodSummary, MemberActivityPeriodSummary, MemberActivityStreaks]:
    """Compute real weekly/monthly totals, personal records, and active streaks from persisted days."""
    raw_days = extra.get("daily_activity") if isinstance(extra.get("daily_activity"), dict) else {}
    parsed_days: list[MemberActivityDay] = []
    for day_key in sorted(raw_days.keys(), reverse=True):
        try:
            day_date = date.fromisoformat(day_key)
        except ValueError:
            continue
        parsed_days.append(activity_day(extra, day_date, offset, today))

    def summarize(window_days: int, period_name: str) -> MemberActivityPeriodSummary:
        cutoff = today - timedelta(days=window_days - 1)
        window = [d for d in parsed_days if cutoff <= d.activity_date <= today]
        total_steps = sum(d.steps for d in window)
        total_dist = round(sum(d.distance_km for d in window), 2)
        total_cal = sum(d.calories_completed for d in window)
        total_mins = sum(d.active_minutes for d in window)
        active_days = sum(
            1
            for d in window
            if d.steps >= max(1000, round(d.steps_goal * 0.5))
            or d.active_minutes >= max(10, round(d.active_minutes_goal * 0.5))
            or d.calories_completed > 0
        )
        return MemberActivityPeriodSummary(
            period=period_name,  # type: ignore[arg-type]
            days_tracked=len(window),
            active_days=active_days,
            total_steps=total_steps,
            total_distance_km=total_dist,
            total_active_calories=total_cal,
            total_active_minutes=total_mins,
            average_daily_steps=round(total_steps / len(window)) if window else 0,
        )

    weekly = summarize(7, "weekly")
    monthly = summarize(30, "monthly")

    # Streaks & Personal Records
    active_date_set = {
        d.activity_date
        for d in parsed_days
        if d.steps > 0 or d.calories_completed > 0 or d.active_minutes > 0
    }
    current_streak = 0
    cursor = today if today in active_date_set else today - timedelta(days=1)
    while cursor in active_date_set:
        current_streak += 1
        cursor -= timedelta(days=1)

    longest_streak = 0
    run = 0
    prev_day: date | None = None
    for d_date in sorted(active_date_set):
        if prev_day is not None and (d_date - prev_day).days == 1:
            run += 1
        else:
            run = 1
        longest_streak = max(longest_streak, run)
        prev_day = d_date

    best_steps_day = 0
    best_steps_date: str | None = None
    best_distance_km = 0.0
    best_calories_day = 0
    for d in parsed_days:
        if d.steps > best_steps_day:
            best_steps_day = d.steps
            best_steps_date = d.activity_date.isoformat()
        if d.distance_km > best_distance_km:
            best_distance_km = round(d.distance_km, 2)
        if d.calories_completed > best_calories_day:
            best_calories_day = d.calories_completed

    streaks = MemberActivityStreaks(
        current_streak_days=current_streak,
        longest_streak_days=longest_streak,
        best_steps_day=best_steps_day,
        best_steps_date=best_steps_date,
        best_distance_km=best_distance_km,
        best_calories_day=best_calories_day,
    )
    return weekly, monthly, streaks


def check_goal_achievement_notifications(
    extra: dict[str, Any],
    day_snapshot: MemberActivityDay,
) -> tuple[dict[str, Any], list[tuple[str, str, str]]]:
    """
    Determine newly crossed daily goals (deduplicated max once/day per goal) honoring member notification prefs.
    Returns (updated_extra, list of (category, title, body)).
    """
    prefs = get_member_health_settings(extra).notification_preferences
    sent_map = dict(extra.get("goal_notifications_sent") or {}) if isinstance(extra.get("goal_notifications_sent"), dict) else {}
    day_key = day_snapshot.activity_date.isoformat()
    sent_today = set(sent_map.get(day_key, [])) if isinstance(sent_map.get(day_key), list) else set()
    to_notify: list[tuple[str, str, str]] = []

    if (
        prefs.step_goal_achieved
        and day_snapshot.steps_goal > 0
        and day_snapshot.steps >= day_snapshot.steps_goal
        and "step_goal_achieved" not in sent_today
    ):
        sent_today.add("step_goal_achieved")
        to_notify.append((
            "step_goal_achieved",
            "Daily Step Goal Achieved!",
            f"You reached {day_snapshot.steps:,} / {day_snapshot.steps_goal:,} steps today.",
        ))

    if (
        prefs.distance_goal_achieved
        and day_snapshot.distance_goal_km > 0
        and day_snapshot.distance_km >= day_snapshot.distance_goal_km
        and "distance_goal_achieved" not in sent_today
    ):
        sent_today.add("distance_goal_achieved")
        to_notify.append((
            "distance_goal_achieved",
            "Daily Distance Goal Achieved!",
            f"You covered {day_snapshot.distance_km:.2f} km out of your {day_snapshot.distance_goal_km:.1f} km goal today.",
        ))

    if (
        prefs.calorie_goal_achieved
        and day_snapshot.calories_target > 0
        and day_snapshot.calories_completed >= day_snapshot.calories_target
        and "calorie_goal_achieved" not in sent_today
    ):
        sent_today.add("calorie_goal_achieved")
        to_notify.append((
            "calorie_goal_achieved",
            "Daily Calorie Burn Goal Achieved!",
            f"You burned {day_snapshot.calories_completed:,} / {day_snapshot.calories_target:,} active kcal today.",
        ))

    if not to_notify:
        return extra, []

    sent_map[day_key] = sorted(sent_today)
    # Keep last 30 days of dedup markers
    recent_keys = sorted(sent_map.keys(), reverse=True)[:30]
    trimmed = {k: sent_map[k] for k in recent_keys}
    return {**extra, "goal_notifications_sent": trimmed}, to_notify


def snapshot_today(extra: dict[str, Any], now: datetime) -> dict[str, Any]:
    offset = extra.get("activity_utc_offset_minutes")
    if offset is None:
        return extra
    today = now.astimezone(timezone(timedelta(minutes=offset))).date()
    result, _ = merge_activity(
        extra,
        MemberActivitySync(
            activity_date=today,
            utc_offset_minutes=offset,
            device_id="server",
            source="dashboard",
        ),
        now,
    )
    return result
