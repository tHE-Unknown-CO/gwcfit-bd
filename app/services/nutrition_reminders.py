"""Daily meal & water reminder scheduler, custom alarm sound storage, and multi-take food splitter."""
from __future__ import annotations

import base64
import binascii
import re
from copy import deepcopy
from datetime import UTC, date, datetime, tzinfo
from pathlib import Path
from typing import Any
from uuid import UUID, uuid4

from app.models.member import Member

REMINDER_SETTINGS_EXTRA_KEY = "nutrition_reminder_settings"
REMINDER_SENT_LOG_KEY = "nutrition_reminders_sent"
REMINDER_SOUND_BLOB_KEY = "nutrition_reminder_sound_blob"

ALLOWED_REMINDER_MODES: tuple[str, ...] = ("alarm", "notification")
ALLOWED_ALARM_TONES: tuple[str, ...] = (
    "pulse_alarm",
    "morning_bell",
    "gentle_chime",
    "hydration_drop",
    "custom",
)
MAX_AUDIO_UPLOAD_BYTES = 1_500_000  # 1.5 MB validated audio clip

_HHMM_RE = re.compile(r"^([01]\d|2[0-3]):([0-5]\d)$")
_SAFE_FILENAME_RE = re.compile(r"[^A-Za-z0-9._ -]+")


def _as_dict(value: Any) -> dict[str, Any]:
    return value if isinstance(value, dict) else {}


def _as_list(value: Any) -> list[Any]:
    return value if isinstance(value, list) else []


def parse_hhmm(raw: str | None, fallback: str = "08:00") -> tuple[str, int]:
    """Validate and convert an 'HH:MM' time string into (normalized_str, minutes_since_midnight)."""
    candidate = str(raw or "").strip()
    match = _HHMM_RE.match(candidate)
    if not match:
        match = _HHMM_RE.match(fallback)
        if not match:
            return "08:00", 8 * 60
        candidate = fallback
    hours, mins = int(match.group(1)), int(match.group(2))
    return f"{hours:02d}:{mins:02d}", hours * 60 + mins


def format_minutes_hhmm(minutes: int) -> str:
    clamped = max(0, min(23 * 60 + 59, int(minutes)))
    return f"{clamped // 60:02d}:{clamped % 60:02d}"


def normalize_reminder_settings(raw: dict[str, Any] | None) -> dict[str, Any]:
    """Return a clean, fully-populated NutritionReminderSettings dictionary."""
    src = _as_dict(raw)
    wake_str, wake_min = parse_hhmm(src.get("wake_time"), "07:00")
    sleep_str, sleep_min = parse_hhmm(src.get("sleep_time"), "22:30")
    if sleep_min <= wake_min + 60:
        sleep_str, sleep_min = "22:30", 22 * 60 + 30
        if wake_min >= sleep_min - 60:
            wake_str = "07:00"

    meal_mode = str(src.get("meal_reminder_mode") or "alarm").strip().lower()
    if meal_mode not in ALLOWED_REMINDER_MODES:
        meal_mode = "alarm"

    water_mode = str(src.get("water_reminder_mode") or "notification").strip().lower()
    if water_mode not in ALLOWED_REMINDER_MODES:
        water_mode = "notification"

    try:
        water_interval = int(src.get("water_interval_minutes") or 120)
    except (TypeError, ValueError):
        water_interval = 120
    water_interval = max(45, min(240, water_interval))

    try:
        snooze_min = int(src.get("snooze_minutes") or 10)
    except (TypeError, ValueError):
        snooze_min = 10
    snooze_min = max(5, min(30, snooze_min))

    custom_sound_id = str(src.get("custom_sound_id") or "").strip() or None
    custom_sound_name = str(src.get("custom_sound_name") or "").strip() or None
    custom_sound_mime = str(src.get("custom_sound_mime") or "").strip() or None

    alarm_tone = str(src.get("alarm_tone") or "pulse_alarm").strip().lower()
    if alarm_tone not in ALLOWED_ALARM_TONES:
        alarm_tone = "pulse_alarm"
    if alarm_tone == "custom" and not custom_sound_id:
        alarm_tone = "pulse_alarm"

    raw_overrides = _as_dict(src.get("meal_time_overrides"))
    meal_time_overrides: dict[str, str] = {}
    for k, v in raw_overrides.items():
        key_clean = str(k or "").strip()
        if not key_clean or not _HHMM_RE.match(str(v or "").strip()):
            continue
        meal_time_overrides[key_clean] = str(v).strip()

    raw_water_times = _as_list(src.get("water_custom_times"))
    water_custom_times: list[str] = []
    for item in raw_water_times:
        t_clean = str(item or "").strip()
        if _HHMM_RE.match(t_clean) and t_clean not in water_custom_times:
            water_custom_times.append(t_clean)
    water_custom_times.sort()

    return {
        "enabled": bool(src.get("enabled", True)),
        "wake_time": wake_str,
        "sleep_time": sleep_str,
        "meal_reminders_enabled": bool(src.get("meal_reminders_enabled", True)),
        "meal_reminder_mode": meal_mode,
        "water_reminders_enabled": bool(src.get("water_reminders_enabled", True)),
        "water_reminder_mode": water_mode,
        "water_interval_minutes": water_interval,
        "alarm_tone": alarm_tone,
        "custom_sound_id": custom_sound_id,
        "custom_sound_name": custom_sound_name,
        "custom_sound_mime": custom_sound_mime,
        "custom_sound_url": (
            f"/api/v1/member/nutrition/reminder-sound/{custom_sound_id}"
            if custom_sound_id
            else None
        ),
        "snooze_minutes": snooze_min,
        "meal_time_overrides": meal_time_overrides,
        "water_custom_times": water_custom_times[:16],
    }


def get_member_reminder_settings(member: Member) -> dict[str, Any]:
    extra = _as_dict(getattr(member, "extra_data", None))
    return normalize_reminder_settings(extra.get(REMINDER_SETTINGS_EXTRA_KEY))


def save_member_reminder_settings(
    member: Member,
    updates: dict[str, Any],
    *,
    actor_id: UUID | None = None,
) -> dict[str, Any]:
    extra = dict(_as_dict(getattr(member, "extra_data", None)))
    current = dict(_as_dict(extra.get(REMINDER_SETTINGS_EXTRA_KEY)))
    for key, val in updates.items():
        if val is not None:
            current[key] = val
    normalized = normalize_reminder_settings(current)
    # Preserve internal extension metadata for disk lookups
    if current.get("custom_sound_ext") and normalized.get("custom_sound_id"):
        stored = dict(normalized)
        stored["custom_sound_ext"] = current["custom_sound_ext"]
    else:
        stored = dict(normalized)
    extra[REMINDER_SETTINGS_EXTRA_KEY] = stored
    member.extra_data = extra
    if actor_id is not None:
        member.updated_by = actor_id
    return normalized


def _detect_audio_format(data: bytes) -> tuple[str, str] | None:
    """Strictly verify audio magic bytes and return (mime_type, extension)."""
    if len(data) < 4:
        return None
    if data[:4] == b"RIFF" and len(data) >= 12 and data[8:12] == b"WAVE":
        return "audio/wav", ".wav"
    if data[:3] == b"ID3":
        return "audio/mpeg", ".mp3"
    if data[:4] == b"OggS":
        return "audio/ogg", ".ogg"
    if len(data) >= 12 and data[4:8] == b"ftyp":
        return "audio/mp4", ".m4a"
    if data[:4] == b"\x1a\x45\xdf\xa3":
        return "audio/webm", ".webm"
    # Raw MP3 frame sync (0xFF 0xE0..0xFF) or ADTS AAC sync (0xFF 0xF0..0xF9)
    if data[0] == 0xFF and (data[1] & 0xE0) == 0xE0:
        if (data[1] & 0xF6) == 0xF0:
            return "audio/aac", ".aac"
        return "audio/mpeg", ".mp3"
    return None


def validate_and_store_custom_alarm_sound(
    member: Member,
    *,
    filename: str,
    content_base64: str,
    mime_type: str | None = None,
    actor_id: UUID | None = None,
) -> dict[str, Any]:
    """Validate an uploaded audio clip via magic bytes and store it scoped to the member (works on read-only containers)."""
    raw_b64 = str(content_base64 or "").strip()
    if raw_b64.startswith("data:") and "," in raw_b64:
        raw_b64 = raw_b64.split(",", 1)[1].strip()
    if not raw_b64:
        raise ValueError("Audio file content is required.")

    try:
        audio_bytes = base64.b64decode(raw_b64, validate=True)
    except (binascii.Error, ValueError) as exc:
        raise ValueError("Invalid base64 audio payload.") from exc

    if not audio_bytes:
        raise ValueError("Audio file is empty.")
    if len(audio_bytes) > MAX_AUDIO_UPLOAD_BYTES:
        raise ValueError("Alarm sound must be 1.5 MB or smaller.")

    detected = _detect_audio_format(audio_bytes)
    if detected is None:
        raise ValueError(
            "Unsupported audio format. Please upload an MP3, WAV, M4A, OGG, or AAC file."
        )
    resolved_mime, ext = detected

    clean_name = _SAFE_FILENAME_RE.sub("", Path(str(filename or "custom-alarm")).name).strip()
    if not clean_name:
        clean_name = f"custom-alarm{ext}"
    if "." not in clean_name:
        clean_name = f"{clean_name}{ext}"
    clean_name = clean_name[:100]

    sound_id = str(uuid4())
    extra = dict(_as_dict(getattr(member, "extra_data", None)))
    current = dict(_as_dict(extra.get(REMINDER_SETTINGS_EXTRA_KEY)))
    current["custom_sound_id"] = sound_id
    current["custom_sound_name"] = clean_name
    current["custom_sound_mime"] = resolved_mime
    current["custom_sound_ext"] = ext
    current["alarm_tone"] = "custom"
    normalized = normalize_reminder_settings(current)
    stored = dict(normalized)
    stored["custom_sound_ext"] = ext
    extra[REMINDER_SETTINGS_EXTRA_KEY] = stored
    extra[REMINDER_SOUND_BLOB_KEY] = {
        "sound_id": sound_id,
        "mime_type": resolved_mime,
        "filename": clean_name,
        "data_b64": base64.b64encode(audio_bytes).decode("ascii"),
    }
    member.extra_data = extra
    if actor_id is not None:
        member.updated_by = actor_id
    return normalized


def read_custom_alarm_sound(member: Member, sound_id: str) -> tuple[bytes, str, str] | None:
    """Load the member's own uploaded custom alarm sound bytes safely."""
    extra = _as_dict(getattr(member, "extra_data", None))
    raw_settings = _as_dict(extra.get(REMINDER_SETTINGS_EXTRA_KEY))
    expected_id = str(raw_settings.get("custom_sound_id") or "").strip()
    if not expected_id or expected_id != str(sound_id or "").strip():
        return None
    blob = _as_dict(extra.get(REMINDER_SOUND_BLOB_KEY))
    if str(blob.get("sound_id") or "").strip() != expected_id:
        return None
    data_b64 = str(blob.get("data_b64") or "").strip()
    if not data_b64:
        return None
    try:
        audio_bytes = base64.b64decode(data_b64, validate=True)
    except (binascii.Error, ValueError):
        return None
    mime = str(blob.get("mime_type") or raw_settings.get("custom_sound_mime") or "audio/mpeg").strip()
    name = str(blob.get("filename") or raw_settings.get("custom_sound_name") or "alarm.mp3").strip()
    return audio_bytes, mime, name


def delete_custom_alarm_sound(member: Member, *, actor_id: UUID | None = None) -> dict[str, Any]:
    """Delete any custom uploaded alarm sound for `member` and revert tone to pulse_alarm."""
    extra = dict(_as_dict(getattr(member, "extra_data", None)))
    extra.pop(REMINDER_SOUND_BLOB_KEY, None)
    current = dict(_as_dict(extra.get(REMINDER_SETTINGS_EXTRA_KEY)))
    current["custom_sound_id"] = None
    current["custom_sound_name"] = None
    current["custom_sound_mime"] = None
    current.pop("custom_sound_ext", None)
    if current.get("alarm_tone") == "custom":
        current["alarm_tone"] = "pulse_alarm"
    normalized = normalize_reminder_settings(current)
    extra[REMINDER_SETTINGS_EXTRA_KEY] = dict(normalized)
    member.extra_data = extra
    if actor_id is not None:
        member.updated_by = actor_id
    return normalized


def _default_split_times(base_time: str, parts: int) -> list[str]:
    """Generate clean evenly-spaced times for `parts` takes starting near `base_time`."""
    _, start_min = parse_hhmm(base_time, "09:00")
    step = 180 if parts == 2 else 150 if parts == 3 else 120
    # Ensure all takes fit within 06:00..22:30
    end_limit = 22 * 60 + 30
    if start_min + step * (parts - 1) > end_limit:
        start_min = max(6 * 60, end_limit - step * (parts - 1))
    return [format_minutes_hhmm(start_min + step * idx) for idx in range(parts)]


def _distribute_int(total: int, parts: int) -> list[int]:
    """Split an integer across `parts` with exact conservation (sum == total)."""
    total = max(0, int(total))
    base = total // parts
    rem = total % parts
    return [base + (1 if idx < rem else 0) for idx in range(parts)]


def _distribute_float(total: float, parts: int) -> list[float]:
    """Split a float (1 decimal) across `parts` cleanly."""
    total_tenths = max(0, round(float(total) * 10))
    chunks = _distribute_int(total_tenths, parts)
    return [round(c / 10.0, 1) for c in chunks]


def split_food_items_for_day(
    meals: list[dict[str, Any]],
    *,
    food_splits: dict[str, Any] | None = None,
    meal_time_overrides: dict[str, str] | None = None,
    plan_id_prefix: str = "MEAL",
) -> list[dict[str, Any]]:
    """Expand any food item configured in `food_splits` into 2..4 separate takes with exact kcal/macro sum."""
    splits_map = {str(k).strip().lower(): _as_dict(v) for k, v in _as_dict(food_splits).items() if str(k).strip()}
    overrides_map = {
        str(k).strip().lower(): str(v).strip()
        for k, v in _as_dict(meal_time_overrides).items()
        if str(k).strip() and _HHMM_RE.match(str(v or "").strip())
    }
    default_slot_times = ("08:00", "11:00", "13:30", "16:30", "20:00", "21:30")
    expanded: list[dict[str, Any]] = []

    for idx, raw in enumerate(meals):
        if not isinstance(raw, dict):
            continue
        item = deepcopy(raw)
        name = str(item.get("food_name") or item.get("name") or item.get("title") or f"Meal {idx + 1}").strip()
        base_id = str(item.get("food_id") or "").strip() or f"{plan_id_prefix}-{idx + 1}"
        item["food_id"] = base_id
        item.setdefault("food_name", name)
        item.setdefault("name", name)

        raw_time = str(item.get("scheduled_time") or "").strip()
        fallback_time = default_slot_times[idx % len(default_slot_times)]
        norm_time, _ = parse_hhmm(raw_time, fallback_time)
        base_override = overrides_map.get(base_id.lower()) or overrides_map.get(name.lower())
        item["scheduled_time"] = base_override or norm_time

        split_cfg = splits_map.get(base_id.lower()) or splits_map.get(name.lower())
        parts = int(split_cfg.get("parts") or 1) if split_cfg else 1
        if parts < 2 or parts > 4:
            item["is_split_take"] = False
            item["parent_food_id"] = base_id
            item["split_part_index"] = 1
            item["split_total_parts"] = 1
            expanded.append(item)
            continue

        raw_times = [
            str(t).strip()
            for t in _as_list(split_cfg.get("times"))
            if _HHMM_RE.match(str(t or "").strip())
        ]
        default_times = _default_split_times(item["scheduled_time"], parts)
        take_times = [raw_times[i] if i < len(raw_times) else default_times[i] for i in range(parts)]

        orig_kcal = int(round(float(item.get("calories") or item.get("kcal") or 0)))
        orig_p = float(item.get("protein_g") if item.get("protein_g") is not None else item.get("protein") or 0)
        orig_c = float(item.get("carbs_g") if item.get("carbs_g") is not None else item.get("carbs") or 0)
        orig_f = float(item.get("fat_g") if item.get("fat_g") is not None else item.get("fat") or 0)
        orig_qty = str(item.get("quantity") or "").strip()
        orig_alts = _as_list(item.get("alternatives"))

        kcal_chunks = _distribute_int(orig_kcal, parts)
        p_chunks = _distribute_float(orig_p, parts)
        c_chunks = _distribute_float(orig_c, parts)
        f_chunks = _distribute_float(orig_f, parts)

        for p_idx in range(parts):
            take_id = f"{base_id}::take-{p_idx + 1}"
            take_override = overrides_map.get(take_id.lower())
            take_time = take_override or take_times[p_idx]
            take_item = deepcopy(item)
            take_item["food_id"] = take_id
            take_item["parent_food_id"] = base_id
            take_item["is_split_take"] = True
            take_item["split_part_index"] = p_idx + 1
            take_item["split_total_parts"] = parts
            take_item["scheduled_time"] = take_time
            take_item["calories"] = kcal_chunks[p_idx]
            take_item["protein_g"] = p_chunks[p_idx]
            take_item["carbs_g"] = c_chunks[p_idx]
            take_item["fat_g"] = f_chunks[p_idx]
            take_item["protein"] = p_chunks[p_idx]
            take_item["carbs"] = c_chunks[p_idx]
            take_item["fat"] = f_chunks[p_idx]
            take_item["quantity"] = (
                f"Take {p_idx + 1}/{parts}" + (f" · {orig_qty}" if orig_qty else "")
            )
            if orig_alts:
                scaled_alts = []
                for alt in orig_alts:
                    if not isinstance(alt, dict):
                        continue
                    alt_copy = deepcopy(alt)
                    alt_copy["calories"] = kcal_chunks[p_idx]
                    alt_copy["protein_g"] = p_chunks[p_idx]
                    alt_copy["carbs_g"] = c_chunks[p_idx]
                    alt_copy["fat_g"] = f_chunks[p_idx]
                    alt_qty = str(alt_copy.get("quantity") or "").strip()
                    alt_copy["quantity"] = f"Take {p_idx + 1}/{parts}" + (f" · {alt_qty}" if alt_qty else "")
                    scaled_alts.append(alt_copy)
                take_item["alternatives"] = scaled_alts
            expanded.append(take_item)

    return expanded


def _build_water_slot_times(settings: dict[str, Any]) -> list[str]:
    custom_times = settings.get("water_custom_times") or []
    if custom_times:
        return list(custom_times)
    _, wake_min = parse_hhmm(settings.get("wake_time"), "07:00")
    _, sleep_min = parse_hhmm(settings.get("sleep_time"), "22:30")
    interval = int(settings.get("water_interval_minutes") or 120)
    # Start first water reminder 30 min after waking, stop at least 30 min before sleep
    first_min = wake_min + 30
    last_min = max(first_min, sleep_min - 30)
    times: list[str] = []
    cur = first_min
    while cur <= last_min and len(times) < 16:
        times.append(format_minutes_hhmm(cur))
        cur += interval
    if not times:
        times = ["08:00", "11:00", "14:00", "17:00", "20:00"]
    return times


def build_daily_completion_schedule(
    *,
    settings: dict[str, Any],
    effective_plans: list[Any],
    completed_food_set: set[str],
    completed_plan_ids: set[str],
    water_logged_ml: int,
    water_target_ml: int,
    target_date: date,
    now_local: datetime,
) -> list[dict[str, Any]]:
    """Build a unified chronological schedule showing every meal/take and water slot to finish 100% of the day."""
    is_today = target_date == now_local.date()
    is_past_day = target_date < now_local.date()
    now_minutes = now_local.hour * 60 + now_local.minute

    slots: list[dict[str, Any]] = []

    def _compute_status(done: bool, slot_min: int) -> str:
        if done:
            return "completed"
        if is_past_day:
            return "missed"
        if is_today:
            if now_minutes >= slot_min + 15:
                return "missed"
            if now_minutes >= slot_min - 5:
                return "due"
        return "upcoming"

    # 1. Meal & divided-take slots
    meal_enabled = bool(settings.get("enabled", True) and settings.get("meal_reminders_enabled", True))
    meal_mode = str(settings.get("meal_reminder_mode") or "alarm")
    for plan in effective_plans:
        plan_id_str = str(getattr(plan, "id", ""))
        plan_done = plan_id_str in completed_plan_ids
        plan_meals = [m for m in _as_list(getattr(plan, "meals", None)) if isinstance(m, dict)]
        for idx, item in enumerate(plan_meals):
            food_id = str(item.get("food_id") or "").strip()
            food_name = str(item.get("food_name") or item.get("name") or f"Meal {idx + 1}").strip()
            meal_type = str(item.get("meal_type") or "Meal").strip()
            time_str, slot_min = parse_hhmm(item.get("scheduled_time"), "12:00")
            kcal = int(round(float(item.get("calories") or item.get("kcal") or 0)))
            is_split = bool(item.get("is_split_take", False))
            part_idx = int(item.get("split_part_index") or 1)
            part_total = int(item.get("split_total_parts") or 1)
            done = (
                plan_done
                or (bool(food_id) and food_id.lower() in completed_food_set)
                or food_name.lower() in completed_food_set
            )
            title = f"{food_name} (Take {part_idx}/{part_total})" if is_split else food_name
            slots.append(
                {
                    "slot_id": f"meal:{food_id or food_name}",
                    "kind": "meal",
                    "time": time_str,
                    "title": title,
                    "subtitle": f"{meal_type} · {kcal} kcal",
                    "food_id": food_id or food_name,
                    "parent_food_id": str(item.get("parent_food_id") or food_id or food_name),
                    "calories": kcal,
                    "water_ml": None,
                    "cumulative_water_ml": None,
                    "is_split_take": is_split,
                    "split_part_index": part_idx,
                    "split_total_parts": part_total,
                    "reminder_mode": meal_mode,
                    "reminder_enabled": meal_enabled,
                    "status": _compute_status(done, slot_min),
                    "_sort_min": slot_min,
                    "_sort_kind": 0,
                }
            )

    # 2. Water intake slots paced to reach 100% of water_target_ml
    water_enabled = bool(settings.get("enabled", True) and settings.get("water_reminders_enabled", True))
    water_mode = str(settings.get("water_reminder_mode") or "notification")
    water_times = _build_water_slot_times(settings)
    safe_target = max(500, int(water_target_ml or 3000))
    # Divide water target evenly into clean 50ml-rounded portions that sum to exact water_target_ml
    num_slots = max(1, len(water_times))
    raw_per_slot = _distribute_int(safe_target, num_slots)
    cumulative = 0
    for idx, t_str in enumerate(water_times):
        _, slot_min = parse_hhmm(t_str, "09:00")
        amt = raw_per_slot[idx]
        cumulative += amt
        done = water_logged_ml >= cumulative
        slots.append(
            {
                "slot_id": f"water:{idx + 1}:{t_str}",
                "kind": "water",
                "time": t_str,
                "title": f"Water Intake {idx + 1}/{num_slots}",
                "subtitle": f"+{amt} ml · Goal {cumulative / 1000:.2f} / {safe_target / 1000:.1f} L",
                "food_id": None,
                "parent_food_id": None,
                "calories": None,
                "water_ml": amt,
                "cumulative_water_ml": cumulative,
                "is_split_take": False,
                "split_part_index": 1,
                "split_total_parts": 1,
                "reminder_mode": water_mode,
                "reminder_enabled": water_enabled,
                "status": _compute_status(done, slot_min),
                "_sort_min": slot_min,
                "_sort_kind": 1,
            }
        )

    slots.sort(key=lambda s: (s["_sort_min"], s["_sort_kind"], s["slot_id"]))
    for s in slots:
        s.pop("_sort_min", None)
        s.pop("_sort_kind", None)
    return slots


def evaluate_due_nutrition_reminders(
    *,
    member: Member,
    daily_schedule: list[dict[str, Any]],
    target_date: date,
) -> list[dict[str, Any]]:
    """Return newly due/missed incomplete reminder slots that haven't been logged for `target_date` yet."""
    extra = dict(_as_dict(getattr(member, "extra_data", None)))
    sent_map = dict(_as_dict(extra.get(REMINDER_SENT_LOG_KEY)))
    date_iso = target_date.isoformat()
    already_sent = {str(x) for x in _as_list(sent_map.get(date_iso))}

    newly_due: list[dict[str, Any]] = []
    for slot in daily_schedule:
        if not slot.get("reminder_enabled"):
            continue
        if slot.get("status") not in {"due", "missed"}:
            continue
        slot_id = str(slot.get("slot_id") or "")
        if not slot_id or slot_id in already_sent:
            continue
        already_sent.add(slot_id)
        newly_due.append(slot)

    if newly_due:
        sent_map[date_iso] = sorted(already_sent)[:80]
        if len(sent_map) > 14:
            for old_key in sorted(sent_map.keys())[:-14]:
                sent_map.pop(old_key, None)
        extra[REMINDER_SENT_LOG_KEY] = sent_map
        member.extra_data = extra

    return newly_due
