from __future__ import annotations
from app.models.attendance import daily_visit_limit, checkout_ready, require_checkout_ready

from datetime import UTC, date, datetime, time, timedelta, timezone
from typing import Annotated, Any
from uuid import NAMESPACE_URL, UUID, uuid4, uuid5

from fastapi import APIRouter, Depends, HTTPException, Query, Request, Response, status
from sqlalchemy import func, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.database.session import get_db
from app.auth.jwt import create_token
from app.dependencies.permissions import require_member
from app.middleware.request_context import get_request_id
from app.models.attendance import Attendance, MAX_DAILY_VISITS
from app.models.billing import Payment
from app.models.enums import AttendanceSource, AttendanceVerificationMethod, QrTokenMode
from app.models.gym import Gym
from app.models.member import Member
from app.models.notification import Notification
from app.models.plans import DietPlan, WorkoutPlan, MembershipPlan
from app.models.trainer import Trainer
from app.models.trainer_feedback import TrainerFeedback
from app.models.gym_feedback import GymFeedback
from app.models.user import User
from app.schemas.member_dashboard import (
    ActivityGoalSettings,
    ActivityGoalSettingsUpdate,
    JsonDict,
    MemberActivitySync, MemberActivityDay, MemberActivityHistory,
    MemberAttendanceRecord,
    MemberAttendanceSummary,
    MemberAttendanceQrToken,
    MemberClassRead,
    MemberDashboardSummary,
    MemberGoalCreate,
    MemberGoalRead,
    MemberGoalUpdate,
    MemberHealthSettings,
    MemberHealthSettingsUpdate,
    DefaultMealCatalogRead,
    DailyScheduleSlotRead,
    DueRemindersCheckResponse,
    MemberGenerateMealPlanRequest,
    MemberMealComplete,
    MemberMealPlanCreate,
    MemberMealPlanRead,
    MemberNutritionDaySlot,
    MemberNutritionDaySummary,
    MemberNutritionLogUpdate,
    NutritionReminderSettingsRead,
    NutritionReminderSettingsUpdate,
    ReminderSoundUploadRequest,
    MemberAvailablePlan,
    MemberMembershipHistoryItem,
    MemberMembershipRead,
    MemberNotificationRead,
    MemberPaymentRead,
    MemberProfileRead,
    MemberProfileUpdate,
    MemberProgressLogCreate,
    MemberProgressLogRead,
    MemberRewardRead,
    MemberBadgeRead,
    MemberChallengeRead,
    MemberPerkRead,
    MemberGamificationSummary,
    RedeemPerkRequest,
    RedeemPerkResponse,
    MemberTrainerRead,
    DefaultWorkoutProgramSelect,
    MemberWorkoutComplete,
    MemberWorkoutRead,
    MemberWorkoutScheduleOverview,
    SupportTicketCreate,
    SupportTicketRead,
)
from app.schemas.trainer_feedback import MemberTrainerFeedbackRead, TrainerFeedbackUpsert
from app.schemas.gym_feedback import MemberGymFeedbackRead, GymFeedbackUpsert
from app.services.auth import _ensure_member_profile_for_user
from app.services.default_meals import (
    DEFAULT_WORKOUT_MEAL_PLANS,
    _is_trainer_assigned_diet_plan,
    build_weekly_nutrition_schedule,
    can_member_delete_diet_plan,
    default_meal_uuid,
    generate_workout_based_diet_plan,
    meal_completed_on_date,
    persist_daily_nutrition_update,
    remove_meal_completion_on_date,
    resolve_effective_meal_plans_for_date,
    serialize_default_meal_catalog,
    set_default_meal_plan_dismissed,
)
from app.services.nutrition_reminders import (
    delete_custom_alarm_sound,
    evaluate_due_nutrition_reminders,
    get_member_reminder_settings,
    read_custom_alarm_sound,
    save_member_reminder_settings,
    validate_and_store_custom_alarm_sound,
)
from app.services.default_workouts import (
    DEFAULT_WEEKLY_PROGRAMS,
    apply_member_gender_to_sessions,
    build_default_workout_plans,
    build_effective_member_workout_plans,
    build_weekly_schedule_overview,
    extract_scheduled_days_from_plan,
    find_default_workout_by_id,
)
from app.services.membership_expiry_notifications import (
    days_remaining_inclusive,
    gym_local_today,
    resolve_member_membership_period,
    sync_member_expiry_notification_for_member,
)
from app.services.nutrition_engine import apply_workout_completion_to_nutrition
from app.services.workout_metrics import (
    compute_monthly_workout_consistency,
    estimate_workout_duration_minutes,
    estimate_workout_energy_kcal,
    extract_day_workout_item,
    is_plan_scheduled_for_date,
    parse_completion_local_date,
    resolve_gym_tz,
)
from app.services.workout_warmups import build_workout_warmup

from app.services.member_activity import (
    activity_day,
    check_goal_achievement_notifications,
    clear_activity_history,
    compute_activity_aggregates,
    disconnect_activity_source,
    get_activity_goal_settings,
    get_member_health_settings,
    merge_activity,
    record_calorie_target,
    snapshot_today,
    update_activity_goal_settings,
    update_member_health_settings,
)

router = APIRouter(prefix="/member", tags=["member dashboard"])


def _now() -> datetime:
    return datetime.now(UTC)


def _today() -> date:
    return _now().date()


def _as_dict(value: Any) -> JsonDict:
    return value if isinstance(value, dict) else {}


def _as_list(value: Any) -> list[Any]:
    return value if isinstance(value, list) else []


def _coerce_uuid(value: Any) -> UUID | None:
    if isinstance(value, UUID):
        return value
    if isinstance(value, str):
        try:
            return UUID(value)
        except ValueError:
            return None
    return None


def _safe_float(value: Any) -> float | None:
    if value is None or value == "":
        return None
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def _calculate_bmi(height: Any, weight: Any) -> float | None:
    height_cm = _safe_float(height)
    weight_kg = _safe_float(weight)
    if not height_cm or not weight_kg:
        return None
    height_m = height_cm / 100
    if height_m <= 0:
        return None
    return round(weight_kg / (height_m * height_m), 1)


def _days_remaining(expiry_date: date | None) -> int:
    if expiry_date is None:
        return 0
    return max((expiry_date - _today()).days + 1, 0)


def _paid_membership_period(payment: Payment, member: Member) -> tuple[date | None, date | None]:
    """Read saved checkout dates, or derive legacy paid payment dates."""
    if str(payment.status) != "paid":
        return None, None
    extra = _as_dict(payment.extra_data)
    try:
        start = date.fromisoformat(extra["start_date"]) if extra.get("start_date") else None
        end = date.fromisoformat(extra["expiry_date"]) if extra.get("expiry_date") else None
    except (TypeError, ValueError):
        start = end = None
    if start and end:
        return start, end
    plan = getattr(payment, "membership_plan", None)
    if plan is None and payment.membership_plan_id == member.membership_plan_id:
        plan = getattr(member, "membership_plan", None)
    if plan is None or plan.gym_id != member.gym_id or not plan.duration_days:
        return None, None
    paid_at = payment.paid_at or getattr(payment, "created_at", None)
    if paid_at is None:
        return None, None
    start = paid_at.date()
    return start, start + timedelta(days=plan.duration_days - 1)


def _membership_status(member: Member) -> str:
    if member.membership_ends_at and member.membership_ends_at < _today():
        return "expired"
    return member.status


def _set_member_extra(member: Member, key: str, value: Any) -> None:
    member.extra_data = {**_as_dict(member.extra_data), key: value}


def _set_user_profile(user: User, key: str, value: Any) -> None:
    user.profile = {**_as_dict(user.profile), key: value}


def _member_base_statement(current_user: User):
    return select(Member).where(
        Member.user_id == current_user.id,
        Member.gym_id == current_user.gym_id,
        Member.is_active.is_(True),
    )


def _get_gym(db: Session, current_user: User) -> Gym:
    gym = db.scalar(select(Gym).where(Gym.id == current_user.gym_id, Gym.is_active.is_(True)))
    if gym is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Gym was not found.")
    return gym


def _get_current_member(db: Session, current_user: User, *, lock: bool = False) -> Member:
    statement = _member_base_statement(current_user)
    if lock:
        statement = statement.with_for_update().execution_options(populate_existing=True)
    member = db.scalar(statement)
    if member is not None:
        return member

    gym = _get_gym(db, current_user)
    member = _ensure_member_profile_for_user(db, current_user, gym)
    db.commit()
    db.refresh(member)
    return member


def _get_payments(db: Session, member: Member, limit: int = 200) -> list[Payment]:
    statement = (
        select(Payment)
        .where(
            Payment.gym_id == member.gym_id,
            Payment.member_id == member.id,
            Payment.is_active.is_(True),
        )
        .order_by(Payment.created_at.desc())
        .limit(limit)
    )
    return list(db.scalars(statement).all())


def _get_attendance_records(db: Session, member: Member, limit: int = 200) -> list[Attendance]:
    statement = (
        select(Attendance)
        .where(
            Attendance.gym_id == member.gym_id,
            Attendance.member_id == member.id,
            Attendance.is_active.is_(True),
        )
        .order_by(Attendance.check_in_at.desc())
        .limit(limit)
    )
    return list(db.scalars(statement).all())


def _get_workout_plans(db: Session, member: Member, limit: int = 100) -> list[WorkoutPlan]:
    statement = (
        select(WorkoutPlan)
        .where(
            WorkoutPlan.gym_id == member.gym_id,
            WorkoutPlan.member_id == member.id,
            WorkoutPlan.is_active.is_(True),
        )
        .order_by(WorkoutPlan.created_at.desc())
        .limit(limit)
    )
    return list(db.scalars(statement).all())


def _get_meal_plans(db: Session, member: Member, limit: int = 100) -> list[DietPlan]:
    statement = (
        select(DietPlan)
        .where(
            DietPlan.gym_id == member.gym_id,
            DietPlan.member_id == member.id,
            DietPlan.is_active.is_(True),
        )
        .order_by(DietPlan.created_at.desc())
        .limit(limit)
    )
    return list(db.scalars(statement).all())


def _today_window() -> tuple[datetime, datetime]:
    start = datetime.combine(_today(), time.min, tzinfo=UTC)
    return start, start + timedelta(days=1)


def _member_day_window(db: Session, member: Member) -> tuple[datetime, datetime]:
    gym = db.get(Gym, member.gym_id)
    if gym is not None:
        from app.services.attendance_verification import gym_day_window
        start, end, _, _ = gym_day_window(gym)
        return start, end
    return _today_window()


def _member_audit_ctx(request: Request):
    from app.services.attendance_verification import RequestAuditContext
    client_ip = getattr(request.state, "client_ip", None)
    if not client_ip and request.client is not None:
        client_ip = request.client.host
    return RequestAuditContext(
        request_id=get_request_id(request),
        client_ip=client_ip,
        user_agent=request.headers.get("user-agent"),
        idempotency_key=request.headers.get("idempotency-key"),
    )


def _attendance_today(db: Session, member: Member) -> Attendance | None:
    start, end = _member_day_window(db, member)
    statement = (
        select(Attendance)
        .where(
            Attendance.gym_id == member.gym_id,
            Attendance.member_id == member.id,
            Attendance.is_active.is_(True),
            Attendance.check_in_at >= start,
            Attendance.check_in_at < end,
        )
        .order_by(Attendance.check_in_at.desc())
    )
    return db.scalar(statement)


def _attendance_count_today(db: Session, member: Member) -> int:
    start, end = _member_day_window(db, member)
    return len(list(db.scalars(select(Attendance.id).where(
        Attendance.gym_id == member.gym_id,
        Attendance.member_id == member.id,
        Attendance.is_active.is_(True),
        Attendance.check_in_at >= start,
        Attendance.check_in_at < end,
    )).all()))


def _extract_today_item(items: list[dict[str, Any]]) -> dict[str, Any] | None:
    if not items:
        return None
    weekday = _now().strftime("%A").lower()
    today_iso = _today().isoformat()
    for item in items:
        item_day = str(item.get("day") or item.get("weekday") or "").lower()
        item_date = str(item.get("date") or "")
        if item_date == today_iso or item_day == weekday:
            return item
    return items[0]


def _completion_status(logs: list[Any], key: str, resource_id: UUID) -> str:
    for log in logs:
        if isinstance(log, dict) and str(log.get(key)) == str(resource_id):
            return str(log.get("status") or "completed")
    return "not_started"


def _profile_response(
    member: Member,
    *,
    workout_overview: dict[str, Any] | None = None,
) -> MemberProfileRead:
    extra = _as_dict(member.extra_data)
    height = _safe_float(extra.get("height"))
    weight = _safe_float(extra.get("weight"))
    return MemberProfileRead(
        member_uuid=member.id,
        member_name=member.member_name,
        member_code=member.member_code,
        email=member.email,
        phone=member.phone,
        gender=extra.get("gender"),
        date_of_birth=extra.get("date_of_birth"),
        address=extra.get("address"),
        emergency_contact=_as_dict(member.emergency_contact),
        height=height,
        weight=weight,
        bmi=_safe_float(extra.get("bmi")) or _calculate_bmi(height, weight),
        fitness_goal=extra.get("fitness_goal"),
        medical_conditions=extra.get("medical_conditions"),
        profile_photo=extra.get("profile_photo"),
        trainer_uuid=member.trainer_id,
        trainer_name=member.trainer_name,
        gym_uuid=member.gym_id,
        gym_name=member.gym_name,
        membership_plan_uuid=member.membership_plan_id,
        membership_plan_name=member.membership_plan_name,
        membership_status=_membership_status(member),
        workout_source=workout_overview.get("source") if workout_overview else None,
        active_workout_program_name=workout_overview.get("active_program_name") if workout_overview else None,
        today_workout_title=workout_overview.get("today_workout_title") if workout_overview else None,
        weekly_workout_repeat_rule=workout_overview.get("repeat_rule") if workout_overview else None,
    )


def _resolve_effective_workout_plans(
    trainer_plans: list[Any],
    member: Member,
    gym: Gym | None,
    *,
    db: Session | None = None,
    payments: list[Payment] | None = None,
) -> list[Any]:
    """Merge trainer-assigned plans with default workouts for any unassigned valid days."""
    gym_tz = resolve_gym_tz(gym)
    today = gym_local_today(gym) if gym is not None else _today()
    return build_effective_member_workout_plans(
        trainer_plans=trainer_plans,
        member=member,
        gym=gym,
        today=today,
        tz=gym_tz,
        db=db,
        payments=payments,
    )


def _safe_profile_workout_overview(db: Session, member: Member) -> dict[str, Any] | None:
    try:
        gym = (
            db.scalar(select(Gym).where(Gym.id == member.gym_id, Gym.is_active.is_(True)))
            if hasattr(db, "scalar")
            else None
        )
        trainer_plans = _get_workout_plans(db, member) if hasattr(db, "scalars") else []
        gym_tz = resolve_gym_tz(gym)
        today = gym_local_today(gym) if gym is not None else _today()
        return build_weekly_schedule_overview(
            member=member,
            gym=gym,
            trainer_plans=trainer_plans,
            today=today,
            tz=gym_tz,
            db=db,
        )
    except Exception:
        return None


def _payment_response(payment: Payment, member: Member) -> MemberPaymentRead:
    extra = _as_dict(payment.extra_data)
    status_value = str(payment.status)
    paid_amount = payment.amount_cents if status_value == "paid" else 0
    due_amount = payment.amount_cents if status_value in {"pending", "failed"} else 0
    return MemberPaymentRead(
        payment_uuid=payment.id,
        gym_uuid=payment.gym_id,
        gym_name=payment.gym_name,
        member_uuid=member.id,
        member_name=member.member_name,
        membership_plan_uuid=payment.membership_plan_id,
        membership_plan_name=payment.membership_plan_name,
        amount_cents=payment.amount_cents,
        paid_amount_cents=paid_amount,
        due_amount_cents=due_amount,
        currency=payment.currency,
        payment_method=payment.method,
        payment_date=payment.paid_at or payment.created_at,
        invoice_number=extra.get("invoice_number") or payment.provider_reference,
        receipt_url=extra.get("receipt_url"),
        status=status_value,
    )


def _attendance_response(record: Attendance, member: Member) -> MemberAttendanceRecord:
    return MemberAttendanceRecord(
        attendance_uuid=record.id,
        gym_uuid=record.gym_id,
        gym_name=record.gym_name,
        member_uuid=member.id,
        member_name=member.member_name,
        trainer_uuid=record.trainer_id,
        trainer_name=record.trainer_name,
        check_in_at=record.check_in_at,
        check_out_at=record.check_out_at,
        source=record.source,
        verification_method=record.verification_method,
        status="checked_out" if record.check_out_at else "checked_in",
        notes=record.notes,
    )


def _workout_response(
    plan: WorkoutPlan,
    member: Member,
    *,
    gym: Gym | None = None,
    all_plans: list[WorkoutPlan] | None = None,
) -> MemberWorkoutRead:
    extra = _as_dict(member.extra_data)
    raw_sessions = [item for item in _as_list(plan.sessions) if isinstance(item, dict)]
    sessions = apply_member_gender_to_sessions(raw_sessions, member)
    completions = _as_list(extra.get("workout_completions"))
    gym_tz = resolve_gym_tz(gym)
    today = gym_local_today(gym) if gym is not None else _today()

    completed_count = sum(
        1 for item in completions if isinstance(item, dict) and str(item.get("workout_plan_uuid")) == str(plan.id)
    )
    assigned_today = is_plan_scheduled_for_date(
        starts_at=plan.starts_at,
        ends_at=plan.ends_at,
        sessions=sessions,
        target_date=today,
    )
    today_item = extract_day_workout_item(sessions, today) if assigned_today else _extract_today_item(sessions)
    today_plan_completions = [
        item
        for item in completions
        if isinstance(item, dict)
        and str(item.get("workout_plan_uuid")) == str(plan.id)
        and str(item.get("status") or "completed").lower() == "completed"
        and parse_completion_local_date(item.get("completed_at"), gym_tz) == today
    ]
    completed_today = len(today_plan_completions) > 0
    status_value = "completed" if completed_today else "not_started"

    resolved_category = getattr(plan, "category", None) or (_as_dict(sessions[0]).get("category") if sessions else None)
    resolved_workout_type = getattr(plan, "workout_type", None) or (_as_dict(sessions[0]).get("workout_type") if sessions else None)
    warmup_payload = build_workout_warmup(
        member=member,
        workout_type=resolved_workout_type,
        category=resolved_category,
        title=plan.title,
        goal=plan.goal,
        today_workout=today_item,
        sessions=sessions,
    )
    warmup_duration = int(warmup_payload.get("duration_minutes") or 0) if assigned_today else 0

    member_weight_kg = _safe_float(extra.get("weight"))
    base_planned_duration = estimate_workout_duration_minutes(
        today_workout=today_item,
        sessions=sessions,
        is_assigned_today=assigned_today,
    )
    planned_duration = (base_planned_duration + warmup_duration) if assigned_today else 0
    planned_calories = (
        estimate_workout_energy_kcal(
            duration_minutes=planned_duration,
            today_workout=today_item,
            level=plan.level,
            goal=plan.goal,
            weight_kg=member_weight_kg,
        )
        if assigned_today
        else 0
    )

    if completed_today:
        fallback_done_duration = planned_duration if planned_duration > 0 else (
            estimate_workout_duration_minutes(
                today_workout=today_item,
                sessions=sessions,
                is_assigned_today=True,
            )
            + int(warmup_payload.get("duration_minutes") or 0)
        )
        fallback_done_calories = planned_calories if planned_calories > 0 else estimate_workout_energy_kcal(
            duration_minutes=fallback_done_duration,
            today_workout=today_item,
            level=plan.level,
            goal=plan.goal,
            weight_kg=member_weight_kg,
        )
        done_duration = sum(
            max(1, int(round(float(item["duration_minutes"]))))
            if item.get("duration_minutes") is not None and _safe_float(item.get("duration_minutes")) and float(item["duration_minutes"]) > 0
            else fallback_done_duration
            for item in today_plan_completions
        )
        done_calories = sum(
            max(1, int(round(float(item["calories_burned"]))))
            if item.get("calories_burned") is not None and _safe_float(item.get("calories_burned")) and float(item["calories_burned"]) > 0
            else fallback_done_calories
            for item in today_plan_completions
        )
    else:
        done_duration = 0
        done_calories = 0

    monthly = compute_monthly_workout_consistency(
        completions=completions,
        plans=all_plans if all_plans is not None else [plan],
        today=today,
        tz=gym_tz,
    )

    is_default_plan = bool(getattr(plan, "is_default_plan", False))
    workout_source = str(getattr(plan, "workout_source", "default" if is_default_plan else "trainer"))
    scheduled_days_raw = getattr(plan, "scheduled_days", None)
    scheduled_days = (
        [str(d) for d in scheduled_days_raw]
        if isinstance(scheduled_days_raw, list) and scheduled_days_raw
        else extract_scheduled_days_from_plan(plan)
    )
    weekly_frequency = int(getattr(plan, "weekly_frequency", len(scheduled_days) or 1) or 1)
    first_session_notes = _as_dict(sessions[0]).get("trainer_notes") if sessions else None
    trainer_notes = getattr(plan, "trainer_notes", None) or first_session_notes

    return MemberWorkoutRead(
        workout_plan_uuid=plan.id,
        workout_plan_name=plan.title,
        gym_uuid=plan.gym_id,
        gym_name=plan.gym_name,
        member_uuid=member.id,
        member_name=member.member_name,
        trainer_uuid=plan.trainer_id,
        trainer_name=plan.trainer_name,
        goal=plan.goal,
        level=plan.level,
        starts_at=plan.starts_at,
        ends_at=plan.ends_at,
        today_workout=today_item,
        weekly_plan=sessions,
        sessions=sessions,
        completion_status=status_value,
        completed_workouts=completed_count,
        missed_workouts=max(0, monthly.get("monthly_elapsed_target_days", monthly["monthly_target_days"]) - monthly["monthly_completed_days"]),
        weekly_consistency=monthly["monthly_consistency"],
        is_assigned_today=assigned_today,
        completed_today=completed_today,
        today_duration_minutes=planned_duration,
        today_completed_duration_minutes=done_duration,
        today_calories_kcal=planned_calories,
        today_completed_calories_kcal=done_calories,
        monthly_consistency=monthly["monthly_consistency"],
        monthly_completed_days=monthly["monthly_completed_days"],
        monthly_target_days=monthly["monthly_target_days"],
        monthly_month_label=monthly["monthly_month_label"],
        personal_records=[item for item in _as_list(extra.get("personal_records")) if isinstance(item, dict)],
        trainer_notes=trainer_notes,
        category=resolved_category,
        is_default_plan=is_default_plan,
        workout_source=workout_source,
        workout_type=resolved_workout_type,
        program_key=getattr(plan, "program_key", None),
        program_name=getattr(plan, "program_name", None),
        scheduled_days=scheduled_days,
        weekly_frequency=weekly_frequency,
        completed_this_week=int(getattr(plan, "completed_this_week", 0) or 0),
        cycle_completed_sessions=int(getattr(plan, "cycle_completed_sessions", 0) or 0),
        cycle_total_sessions=int(getattr(plan, "cycle_total_sessions", 0) or 0),
        cycle_completed_weeks=int(getattr(plan, "cycle_completed_weeks", 0) or 0),
        repeat_summary=getattr(plan, "repeat_summary", None),
        warmup=warmup_payload,
    )


def _meal_response(
    plan: Any,
    member: Member,
    *,
    day_state: dict[str, Any] | None = None,
    tz: Any = UTC,
) -> MemberMealPlanRead:
    extra = _as_dict(member.extra_data)
    meals = [item for item in _as_list(getattr(plan, "meals", None)) if isinstance(item, dict)]
    completions = _as_list(extra.get("meal_completions"))
    first_meal = _as_dict(meals[0] if meals else {})

    is_default = bool(getattr(plan, "is_default_plan", False))
    trainer_id = getattr(plan, "trainer_id", None)
    if is_default:
        source = "default"
    elif _is_trainer_assigned_diet_plan(plan, member):
        source = "trainer"
    else:
        source = "personal"

    target_dt = day_state["target_date"] if day_state is not None else None
    wctx = day_state["workout_ctx"] if day_state is not None else None
    if target_dt is not None:
        status_str = "completed" if meal_completed_on_date(completions, plan.id, target_dt, tz=tz) else "not_started"
    else:
        status_str = _completion_status(completions, "meal_plan_uuid", plan.id)

    notes = getattr(plan, "trainer_notes", None) or first_meal.get("trainer_notes")
    water_target = (
        getattr(plan, "water_target_ml", None)
        or (day_state["water_target_ml"] if day_state is not None else None)
        or first_meal.get("water_target_ml")
        or extra.get("water_target_ml")
    )

    return MemberMealPlanRead(
        meal_plan_uuid=plan.id,
        meal_plan_name=plan.title,
        gym_uuid=plan.gym_id,
        gym_name=getattr(plan, "gym_name", None),
        member_uuid=member.id,
        member_name=member.member_name,
        trainer_uuid=trainer_id,
        trainer_name=getattr(plan, "trainer_name", None),
        category=getattr(plan, "category", None) or "Dietary",
        calories_per_day=int(getattr(plan, "calories_per_day", 0) or 0),
        starts_at=getattr(plan, "starts_at", None),
        ends_at=getattr(plan, "ends_at", None),
        today_meal_plan=_extract_today_item(meals),
        meals=meals,
        water_target_ml=water_target,
        water_intake_ml=int(day_state["water_logged_ml"]) if day_state is not None else 0,
        trainer_notes=notes,
        completion_status=status_str,
        is_default_plan=is_default,
        meal_source=source,
        target_date=target_dt,
        day_name=day_state["day_name"] if day_state is not None else None,
        matched_workout_title=wctx.workout_title if wctx is not None else None,
        matched_workout_source=wctx.workout_source if wctx is not None else None,
        matched_workout_profile=wctx.workout_profile if wctx is not None else None,
        macro_split=day_state["macro_split"] if day_state is not None else getattr(plan, "macro_split_json", None),
        base_target_kcal=day_state["base_target_kcal"] if day_state is not None else None,
        active_burn_kcal=int(day_state["active_burn_kcal"]) if day_state is not None else 0,
        total_target_kcal=day_state["total_target_kcal"] if day_state is not None else None,
        food_logged_kcal=int(day_state["food_logged_kcal"]) if day_state is not None else 0,
        target_protein_g=day_state["target_protein_g"] if day_state is not None else None,
        target_carbs_g=day_state["target_carbs_g"] if day_state is not None else None,
        target_fat_g=day_state["target_fat_g"] if day_state is not None else None,
        macro_target_locked=bool(day_state["macro_target_locked"]) if day_state is not None else False,
    )


def _build_nutrition_day_summary(
    *,
    db: Session,
    member: Member,
    gym: Gym | None,
    target_date: date,
    today: date,
    tz: Any,
    db_diet_plans: list[DietPlan] | None = None,
    trainer_workouts: list[Any] | None = None,
) -> MemberNutritionDaySummary:
    diet_plans = db_diet_plans if db_diet_plans is not None else _get_meal_plans(db, member)
    workouts = trainer_workouts if trainer_workouts is not None else _get_workout_plans(db, member, limit=100)
    day_state = resolve_effective_meal_plans_for_date(
        db=db,
        member=member,
        gym=gym,
        db_diet_plans=diet_plans,
        trainer_workouts=workouts,
        target_date=target_date,
        tz=tz,
    )
    weekly = build_weekly_nutrition_schedule(
        db=db,
        member=member,
        gym=gym,
        db_diet_plans=diet_plans,
        trainer_workouts=workouts,
        anchor_date=target_date,
        today=today,
        tz=tz,
    )
    wctx = day_state["workout_ctx"]
    plans_read = [_meal_response(p, member, day_state=day_state, tz=tz) for p in day_state["effective_plans"]]
    return MemberNutritionDaySummary(
        date=day_state["target_date"],
        day_name=day_state["day_name"],
        date_label=day_state["date_label"],
        is_today=(day_state["target_date"] == today),
        meal_source=day_state["meal_source"],
        is_default_plan=day_state["is_default_plan"],
        assigned_trainer_name=day_state.get("assigned_trainer_name"),
        plan_source_label=day_state.get("plan_source_label"),
        plan_source_description=day_state.get("plan_source_description"),
        default_plan_dismissed=bool(day_state.get("default_plan_dismissed", False)),
        removed_default_foods=list(day_state.get("removed_default_foods") or []),
        completed_food_ids=list(day_state.get("completed_food_ids") or []),
        total_intakes=int(day_state.get("total_intakes") or 0),
        completed_intakes=int(day_state.get("completed_intakes") or 0),
        all_meals_completed=bool(day_state.get("all_meals_completed", False)),
        reminder_settings=NutritionReminderSettingsRead(**(day_state.get("reminder_settings") or {})),
        daily_schedule=[DailyScheduleSlotRead(**s) for s in (day_state.get("daily_schedule") or [])],
        matched_workout_key=wctx.workout_key,
        matched_workout_title=wctx.workout_title,
        matched_workout_source=wctx.workout_source,
        matched_workout_profile=wctx.workout_profile,
        matched_workout_uuid=wctx.workout_uuid,
        is_rest_day=wctx.is_rest_day,
        base_target_kcal=day_state["base_target_kcal"],
        active_burn_kcal=day_state["active_burn_kcal"],
        effective_burn_kcal=day_state["effective_burn_kcal"],
        total_target_kcal=day_state["total_target_kcal"],
        food_logged_kcal=day_state["food_logged_kcal"],
        remaining_kcal=day_state["remaining_kcal"],
        manual_calorie_offset=day_state["manual_calorie_offset"],
        macro_split=day_state["macro_split"],
        target_protein_g=day_state["target_protein_g"],
        target_carbs_g=day_state["target_carbs_g"],
        target_fat_g=day_state["target_fat_g"],
        logged_protein_g=day_state["logged_protein_g"],
        logged_carbs_g=day_state["logged_carbs_g"],
        logged_fat_g=day_state["logged_fat_g"],
        macro_target_locked=day_state["macro_target_locked"],
        water_logged_ml=day_state["water_logged_ml"],
        water_target_ml=day_state["water_target_ml"],
        workout_sessions_completed=day_state["workout_sessions_completed"],
        pre_workout_tip=day_state.get("pre_workout_tip"),
        post_workout_tip=day_state.get("post_workout_tip"),
        hydration_tip=day_state.get("hydration_tip"),
        plans=plans_read,
        weekly_schedule=[MemberNutritionDaySlot(**slot) for slot in weekly],
    )


def _progress_response(raw: dict[str, Any], height: Any = None) -> MemberProgressLogRead:
    logged_at = raw.get("logged_at")
    if not isinstance(logged_at, datetime):
        try:
            logged_at = datetime.fromisoformat(str(logged_at).replace("Z", "+00:00"))
        except (TypeError, ValueError):
            logged_at = _now()
    weight = _safe_float(raw.get("weight"))
    bmi = _safe_float(raw.get("bmi"))
    if bmi is None and weight is not None and height is not None:
        bmi = _calculate_bmi(height, weight)
    return MemberProgressLogRead(
        progress_uuid=_coerce_uuid(raw.get("progress_uuid")) or uuid4(),
        logged_at=logged_at,
        weight=weight,
        bmi=bmi,
        body_fat_percentage=_safe_float(raw.get("body_fat_percentage")),
        muscle_mass=_safe_float(raw.get("muscle_mass")),
        calories_burned=raw.get("calories_burned"),
        measurements=_as_dict(raw.get("measurements")),
        photo_url=raw.get("photo_url"),
        goal_progress_percentage=_safe_float(raw.get("goal_progress_percentage")),
        notes=raw.get("notes"),
    )


def _class_uuid(raw: dict[str, Any], gym_id: UUID) -> UUID:
    provided = raw.get("class_uuid") or raw.get("id")
    coerced = _coerce_uuid(provided)
    if coerced:
        return coerced
    key = f"{gym_id}:{raw.get('class_name') or raw.get('name')}:{raw.get('date')}:{raw.get('time')}"
    return uuid5(NAMESPACE_URL, key)


def _gym_classes(gym: Gym) -> list[dict[str, Any]]:
    settings = _as_dict(gym.settings)
    classes = settings.get("member_classes") or settings.get("classes")
    return [item for item in _as_list(classes) if isinstance(item, dict)]


def _member_bookings(member: Member) -> list[dict[str, Any]]:
    return [item for item in _as_list(_as_dict(member.extra_data).get("class_bookings")) if isinstance(item, dict)]


def _class_response(raw: dict[str, Any], gym: Gym, member: Member) -> MemberClassRead:
    class_id = _class_uuid(raw, gym.id)
    bookings = _member_bookings(member)
    own_booking = next(
        (item for item in bookings if str(item.get("class_uuid")) == str(class_id) and item.get("status") != "cancelled"),
        None,
    )
    capacity = int(raw.get("capacity") or 0)
    booked_count = int(raw.get("booked_count") or 0)
    if own_booking and own_booking.get("status") == "booked":
        booked_count = max(booked_count, 1)
    available = max(capacity - booked_count, 0) if capacity else 0
    trainer_id = _coerce_uuid(raw.get("trainer_uuid") or raw.get("trainer_id"))
    return MemberClassRead(
        class_uuid=class_id,
        class_name=str(raw.get("class_name") or raw.get("name") or "Class"),
        gym_uuid=gym.id,
        gym_name=gym.name,
        trainer_uuid=trainer_id,
        trainer_name=raw.get("trainer_name"),
        date=raw.get("date"),
        time=raw.get("time"),
        duration_minutes=raw.get("duration_minutes") or raw.get("duration"),
        capacity=capacity,
        available_seats=available,
        class_type=str(raw.get("class_type") or raw.get("type") or "Fitness"),
        booking_status=str(own_booking.get("status") if own_booking else "available"),
    )


def _notification_response(notification: Notification) -> MemberNotificationRead:
    payload = {k: v for k, v in _as_dict(notification.payload).items() if k not in {"push_deliveries", "push_pending", "push_check_at"}}
    return MemberNotificationRead(
        notification_uuid=notification.id,
        title=notification.title,
        body=notification.body,
        notification_type=str(payload.get("type") or payload.get("notification_type") or payload.get("category") or notification.channel),
        read_at=notification.read_at,
        created_at=notification.created_at,
        status="read" if notification.read_at else "unread",
        payload=payload,
    )


def _goal_response(raw: dict[str, Any]) -> MemberGoalRead:
    created_at = raw.get("created_at")
    completed_at = raw.get("completed_at")
    if not isinstance(created_at, datetime):
        try:
            created_at = datetime.fromisoformat(str(created_at).replace("Z", "+00:00"))
        except (TypeError, ValueError):
            created_at = _now()
    if completed_at and not isinstance(completed_at, datetime):
        try:
            completed_at = datetime.fromisoformat(str(completed_at).replace("Z", "+00:00"))
        except (TypeError, ValueError):
            completed_at = None
    return MemberGoalRead(
        goal_uuid=_coerce_uuid(raw.get("goal_uuid")) or uuid4(),
        goal_name=str(raw.get("goal_name") or "Fitness goal"),
        target_weight=_safe_float(raw.get("target_weight")),
        target_date=raw.get("target_date"),
        progress_percentage=_safe_float(raw.get("progress_percentage")) or 0,
        workout_goal=raw.get("workout_goal"),
        water_intake_goal=raw.get("water_intake_goal"),
        attendance_goal=raw.get("attendance_goal"),
        calories_goal=raw.get("calories_goal"),
        status=str(raw.get("status") or "active"),
        created_at=created_at,
        completed_at=completed_at,
    )


def _reward_response(raw: dict[str, Any]) -> MemberRewardRead:
    return MemberRewardRead(
        reward_uuid=_coerce_uuid(raw.get("reward_uuid") or raw.get("id")) or uuid4(),
        title=str(raw.get("title") or raw.get("name") or "Reward"),
        description=raw.get("description"),
        points=int(raw.get("points") or 0),
        badge=raw.get("badge"),
        status=str(raw.get("status") or "active"),
        challenge_type=raw.get("challenge_type"),
        privacy_safe_rank=raw.get("privacy_safe_rank"),
    )


@router.get("/dashboard", response_model=MemberDashboardSummary)
def get_member_dashboard(
    db: Session = Depends(get_db),
    current_user: User = Depends(require_member),
) -> MemberDashboardSummary:
    member = _get_current_member(db, current_user)
    gym = _get_gym(db, current_user)
    profile = _profile_response(member)
    payments = _get_payments(db, member)
    attendance = _attendance_today(db, member)
    trainer_workouts = _get_workout_plans(db, member, limit=100)
    workouts = _resolve_effective_workout_plans(trainer_workouts, member, gym, db=db, payments=payments)
    meals = _get_meal_plans(db, member, limit=100)
    gym_tz = resolve_gym_tz(gym)
    gym_today = gym_local_today(gym)
    today_nutrition_state = resolve_effective_meal_plans_for_date(
        db=db,
        member=member,
        gym=gym,
        db_diet_plans=meals,
        trainer_workouts=trainer_workouts,
        target_date=gym_today,
        tz=gym_tz,
    )
    today_effective_meal = today_nutrition_state["primary_plan"]
    classes = [_class_response(raw, gym, member) for raw in _gym_classes(gym)]
    upcoming_class = next((item for item in classes if item.booking_status in {"booked", "available"}), None)
    pending_payments = [payment for payment in payments if str(payment.status) in {"pending", "failed"}]
    progress_logs = _as_list(_as_dict(member.extra_data).get("progress_logs"))
    latest_progress = _as_dict(progress_logs[0]) if progress_logs else {}
    _, resolved_plan_name, current_start, current_end = resolve_member_membership_period(
        db, member, payments=payments
    )
    resolved_status = "expired" if current_end and current_end < gym_today else profile.membership_status
    try:
        sync_member_expiry_notification_for_member(db, member, gym=gym, payments=payments)
    except Exception:
        if hasattr(db, "rollback"):
            db.rollback()

    today_plan = next(
        (
            plan
            for plan in workouts
            if is_plan_scheduled_for_date(
                starts_at=plan.starts_at,
                ends_at=plan.ends_at,
                sessions=[item for item in _as_list(plan.sessions) if isinstance(item, dict)],
                target_date=gym_today,
            )
        ),
        workouts[0] if workouts else None,
    )

    return MemberDashboardSummary(
        member_uuid=member.id,
        member_name=member.member_name,
        gym_uuid=gym.id,
        gym_name=gym.name,
        profile_photo=profile.profile_photo,
        membership_plan_name=resolved_plan_name or profile.membership_plan_name,
        membership_status=resolved_status,
        membership_start_date=current_start,
        membership_expiry_date=current_end,
        days_remaining=days_remaining_inclusive(current_end, gym_today),
        assigned_trainer_name=member.trainer_name,
        today_attendance_status="checked_in" if attendance and not attendance.check_out_at else "not_checked_in",
        today_workout_plan=_workout_response(today_plan, member, gym=gym, all_plans=workouts) if today_plan else None,
        today_meal_plan=(
            _meal_response(today_effective_meal, member, day_state=today_nutrition_state, tz=gym_tz)
            if today_effective_meal is not None
            else None
        ),
        pending_payment_amount_cents=sum(payment.amount_cents for payment in pending_payments),
        pending_payment_currency=pending_payments[0].currency if pending_payments else "USD",
        upcoming_class=upcoming_class,
        fitness_goal_progress=_safe_float(latest_progress.get("goal_progress_percentage")) or 0,
        quick_actions=[
            "Scan QR / Check In",
            "Start Workout",
            "Log Weight",
            "Log Water",
            "Book Class",
            "View Membership",
            "Contact Trainer",
            "View Progress",
        ],
    )


@router.get("/profile", response_model=MemberProfileRead)
def get_member_profile(
    db: Session = Depends(get_db),
    current_user: User = Depends(require_member),
) -> MemberProfileRead:
    member = _get_current_member(db, current_user)
    overview = _safe_profile_workout_overview(db, member)
    return _profile_response(member, workout_overview=overview)


@router.patch("/profile", response_model=MemberProfileRead)
def update_member_profile(
    payload: MemberProfileUpdate,
    db: Session = Depends(get_db),
    current_user: User = Depends(require_member),
) -> MemberProfileRead:
    member = _get_current_member(db, current_user)
    values = payload.model_dump(exclude_unset=True)
    extra = _as_dict(member.extra_data)

    if "phone" in values:
        member.phone = values["phone"]
        current_user.phone = values["phone"]
    if "emergency_contact" in values:
        member.emergency_contact = _as_dict(values["emergency_contact"])
    for key in ("gender", "address", "height", "weight", "fitness_goal", "profile_photo"):
        if key in values:
            extra[key] = values[key]
            _set_user_profile(current_user, key, values[key])
    if "height" in values or "weight" in values:
        extra["bmi"] = _calculate_bmi(extra.get("height"), extra.get("weight"))

    member.extra_data = snapshot_today(extra, _now())
    member.updated_by = current_user.id
    current_user.updated_by = current_user.id
    db.commit()
    db.refresh(member)
    overview = _safe_profile_workout_overview(db, member)
    return _profile_response(member, workout_overview=overview)


@router.get("/membership", response_model=MemberMembershipRead)
def get_member_membership(
    db: Session = Depends(get_db),
    current_user: User = Depends(require_member),
) -> MemberMembershipRead:
    member = _get_current_member(db, current_user)
    payments = _get_payments(db, member)
    plan = member.membership_plan
    latest_paid = next((payment for payment in payments if str(payment.status) == "paid" and payment.membership_plan_id), None)
    fallback_start, fallback_end = _paid_membership_period(latest_paid, member) if latest_paid else (None, None)
    has_assigned_period = bool(member.membership_starts_at and member.membership_ends_at)
    current_start = member.membership_starts_at if has_assigned_period else fallback_start
    current_end = member.membership_ends_at if has_assigned_period else fallback_end
    if not has_assigned_period and latest_paid and fallback_start:
        candidate = getattr(latest_paid, "membership_plan", None)
        if candidate is not None and candidate.gym_id == member.gym_id:
            plan = candidate
    history = [
        MemberMembershipHistoryItem(
            membership_uuid=payment.id,
            membership_plan_uuid=payment.membership_plan_id,
            membership_plan_name=(payment.extra_data or {}).get("plan_name") or payment.membership_plan_name,
            start_date=_paid_membership_period(payment, member)[0],
            expiry_date=_paid_membership_period(payment, member)[1],
            status=str(payment.status),
            amount_cents=payment.amount_cents,
            currency=payment.currency,
            paid_at=payment.paid_at,
        )
        for payment in payments
    ]
    days_left = _days_remaining(current_end)
    return MemberMembershipRead(
        membership_uuid=member.id,
        member_uuid=member.id,
        member_name=member.member_name,
        gym_uuid=member.gym_id,
        gym_name=member.gym_name,
        membership_plan_uuid=plan.id if plan is not None else member.membership_plan_id,
        membership_plan_name=plan.name if plan is not None else member.membership_plan_name,
        plan_description=plan.description if plan is not None else None,
        plan_daily_visit_limit=getattr(plan, "daily_visit_limit", 4) if plan is not None else None,
        plan_price_cents=plan.price_cents if plan is not None and plan.gym_id == member.gym_id else 0,
        plan_currency=plan.currency if plan is not None and plan.gym_id == member.gym_id else "USD",
        plan_duration_days=plan.duration_days if plan is not None and plan.gym_id == member.gym_id else None,
        start_date=current_start,
        expiry_date=current_end,
        status="expired" if current_end and current_end < _today() else _membership_status(member),
        days_remaining=days_left,
        renewal_reminder="Renew soon" if 0 < days_left <= 7 else "No reminder",
        benefits=plan.features if plan is not None and plan.gym_id == member.gym_id else [],
        available_plans=[
            MemberAvailablePlan(plan_uuid=item.id, name=item.name,
                description=item.description, daily_visit_limit=getattr(item, "daily_visit_limit", 4), duration_days=item.duration_days,
                price_cents=item.price_cents, currency=item.currency, benefits=item.features or [])
            for item in db.scalars(select(MembershipPlan).where(
                MembershipPlan.gym_id == member.gym_id,
                MembershipPlan.is_active.is_(True),
            ).order_by(MembershipPlan.price_cents, MembershipPlan.name, MembershipPlan.id)).all()
        ],
        history=history,
    )


@router.get("/payments", response_model=list[MemberPaymentRead])
def get_member_payments(
    db: Session = Depends(get_db),
    current_user: User = Depends(require_member),
) -> list[MemberPaymentRead]:
    member = _get_current_member(db, current_user)
    return [_payment_response(payment, member) for payment in _get_payments(db, member)]


@router.get("/payments/{payment_id}/receipt")
def get_member_receipt(payment_id: UUID, db: Session = Depends(get_db),
    current_user: User = Depends(require_member)):
    member = _get_current_member(db, current_user)
    payment = db.scalar(select(Payment).where(Payment.id == payment_id,
        Payment.member_id == member.id, Payment.gym_id == member.gym_id, Payment.is_active.is_(True)))
    if payment is None:
        raise HTTPException(404, "Payment not found")
    if str(payment.status) != "paid":
        raise HTTPException(409, "A receipt is available only after payment is confirmed by your gym.")
    extra = _as_dict(payment.extra_data)
    gym = db.scalar(select(Gym).where(Gym.id == member.gym_id))
    return {
        "receipt_number": "RCP-" + str(payment.id).upper(),
        "payment_uuid": str(payment.id), "gym_name": gym.name if gym else member.gym_name or "Gym",
        "gym_address": gym.address if gym else None, "gym_phone": gym.phone if gym else None,
        "member_name": member.member_name, "member_code": member.member_code,
        "plan_name": extra.get("plan_name") or payment.membership_plan_name or "Membership payment",
        "amount_cents": payment.amount_cents, "currency": payment.currency,
        "paid_at": payment.paid_at or payment.created_at, "payment_method": payment.method,
        "transaction_reference": payment.provider_reference,
        "start_date": extra.get("start_date"), "expiry_date": extra.get("expiry_date"),
    }


@router.get("/attendance", response_model=MemberAttendanceSummary)
def get_member_attendance(
    db: Session = Depends(get_db),
    current_user: User = Depends(require_member),
) -> MemberAttendanceSummary:
    member = _get_current_member(db, current_user)
    records = _get_attendance_records(db, member)
    today_record = _attendance_today(db, member)
    today_visits = _attendance_count_today(db, member)
    current_date = _today()
    monthly_count = sum(
        1
        for record in records
        if record.check_in_at.month == current_date.month and record.check_in_at.year == current_date.year
    )
    elapsed_days = current_date.day
    percentage = round((monthly_count / elapsed_days) * 100, 1) if elapsed_days else 0
    return MemberAttendanceSummary(
        today_status="checked_in" if today_record and not today_record.check_out_at else "not_checked_in",
        today_visit_count=today_visits,
        daily_visit_limit=daily_visit_limit(db, member),
        can_check_in=(today_record is None or today_record.check_out_at is not None) and today_visits < daily_visit_limit(db, member),
        can_check_out=today_record is not None and today_record.check_out_at is None and checkout_ready(today_record),
        monthly_attendance_count=monthly_count,
        attendance_percentage=min(percentage, 100.0),
        missed_days=max(elapsed_days - monthly_count, 0),
        history=[_attendance_response(record, member) for record in records],
    )


@router.post("/attendance/qr-token", response_model=MemberAttendanceQrToken)
def create_member_attendance_qr_token(
    request: Request,
    action: str = Query(pattern="^(check_in|check_out)$"),
    db: Session = Depends(get_db),
    current_user: User = Depends(require_member),
) -> MemberAttendanceQrToken:
    from app.services.attendance_verification import issue_opaque_qr_token

    member = _get_current_member(db, current_user)
    today_record = _attendance_today(db, member)
    today_visits = _attendance_count_today(db, member)
    if action == "check_in" and today_record is not None and today_record.check_out_at is None:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail="Member is already checked in.")
    if action == "check_in" and today_visits >= daily_visit_limit(db, member):
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail="Your membership plan daily visit limit has been reached.")
    if action == "check_out" and (today_record is None or today_record.check_out_at is not None):
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail="No active check-in was found.")

    if action == "check_out":
        require_checkout_ready(today_record)
    raw_token, _, ttl = issue_opaque_qr_token(
        db,
        gym_id=member.gym_id,
        actor=current_user,
        mode=QrTokenMode.MEMBER_PASS,
        action_hint=action,
        audit_ctx=_member_audit_ctx(request),
    )
    return MemberAttendanceQrToken(token=raw_token, action=action, expires_in_seconds=ttl)


@router.post("/attendance/check-in", response_model=MemberAttendanceRecord, status_code=201)
def check_in_member(
    request: Request,
    db: Session = Depends(get_db),
    current_user: User = Depends(require_member),
) -> MemberAttendanceRecord:
    from app.services.attendance_verification import (
        get_active_gym_or_raise,
        get_gym_attendance_policy,
        record_legacy_verified_attendance,
    )

    member = db.scalar(
        select(Member)
        .where(Member.user_id == current_user.id, Member.gym_id == current_user.gym_id, Member.is_active.is_(True))
        .with_for_update()
    )
    if member is None:
        member = _get_current_member(db, current_user)
    gym = get_active_gym_or_raise(db, member.gym_id)
    policy = get_gym_attendance_policy(gym)
    if not policy.allow_member_self_checkin:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Self check-in is disabled by gym policy. Use NFC tap or dynamic QR at the desk.",
            headers={"X-Attendance-Error-Code": "POLICY_DISABLED"},
        )
    existing = _attendance_today(db, member)
    if existing and existing.check_out_at is None:
        return _attendance_response(existing, member)

    attendance, _ = record_legacy_verified_attendance(
        db,
        gym=gym,
        member=member,
        actor=current_user,
        action_hint="check_in",
        source=AttendanceSource.MANUAL,
        verification_method=AttendanceVerificationMethod.MEMBER_SELF,
        notes="Member self check-in",
        extra_payload={"actor": "member_dashboard"},
        audit_ctx=_member_audit_ctx(request),
    )
    return _attendance_response(attendance, member)


@router.post("/attendance/check-out", response_model=MemberAttendanceRecord)
def check_out_member(
    request: Request,
    db: Session = Depends(get_db),
    current_user: User = Depends(require_member),
) -> MemberAttendanceRecord:
    from app.services.attendance_verification import (
        get_active_gym_or_raise,
        get_gym_attendance_policy,
        record_legacy_verified_attendance,
    )

    member = db.scalar(
        select(Member)
        .where(Member.user_id == current_user.id, Member.gym_id == current_user.gym_id, Member.is_active.is_(True))
        .with_for_update()
    )
    if member is None:
        member = _get_current_member(db, current_user)
    gym = get_active_gym_or_raise(db, member.gym_id)
    policy = get_gym_attendance_policy(gym)
    if not policy.allow_member_self_checkin:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Self check-out is disabled by gym policy. Use NFC tap or dynamic QR at the desk.",
            headers={"X-Attendance-Error-Code": "POLICY_DISABLED"},
        )
    existing = _attendance_today(db, member)
    if existing is None or existing.check_out_at is not None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="No active check-in was found.")

    attendance, _ = record_legacy_verified_attendance(
        db,
        gym=gym,
        member=member,
        actor=current_user,
        action_hint="check_out",
        source=AttendanceSource.MANUAL,
        verification_method=AttendanceVerificationMethod.MEMBER_SELF,
        notes="Member self check-out",
        extra_payload={"actor": "member_dashboard"},
        audit_ctx=_member_audit_ctx(request),
    )
    return _attendance_response(attendance, member)


@router.get("/workouts", response_model=list[MemberWorkoutRead])
def get_member_workouts(
    db: Session = Depends(get_db),
    current_user: User = Depends(require_member),
) -> list[MemberWorkoutRead]:
    member = _get_current_member(db, current_user)
    gym = db.scalar(select(Gym).where(Gym.id == member.gym_id, Gym.is_active.is_(True)))
    trainer_plans = _get_workout_plans(db, member)
    plans = _resolve_effective_workout_plans(trainer_plans, member, gym, db=db)
    return [_workout_response(plan, member, gym=gym, all_plans=plans) for plan in plans]


@router.get("/workouts/schedule", response_model=MemberWorkoutScheduleOverview)
def get_member_workout_schedule(
    week_offset: Annotated[int, Query(ge=0, le=52)] = 0,
    horizon_days: Annotated[int, Query(ge=7, le=366)] = 60,
    db: Session = Depends(get_db),
    current_user: User = Depends(require_member),
) -> MemberWorkoutScheduleOverview:
    member = _get_current_member(db, current_user)
    gym = db.scalar(select(Gym).where(Gym.id == member.gym_id, Gym.is_active.is_(True)))
    trainer_plans = _get_workout_plans(db, member)
    gym_tz = resolve_gym_tz(gym)
    today = gym_local_today(gym) if gym is not None else _today()
    overview = build_weekly_schedule_overview(
        member=member,
        gym=gym,
        trainer_plans=trainer_plans,
        today=today,
        tz=gym_tz,
        db=db,
        week_offset=week_offset,
        horizon_days=horizon_days,
    )
    return MemberWorkoutScheduleOverview(**overview)


@router.put("/workouts/default-program", response_model=MemberWorkoutScheduleOverview)
def select_default_workout_program(
    payload: DefaultWorkoutProgramSelect,
    db: Session = Depends(get_db),
    current_user: User = Depends(require_member),
) -> MemberWorkoutScheduleOverview:
    member = _get_current_member(db, current_user, lock=True)
    gym = db.scalar(select(Gym).where(Gym.id == member.gym_id, Gym.is_active.is_(True)))
    extra = dict(_as_dict(member.extra_data))
    if payload.program_key is None:
        extra.pop("default_workout_program", None)
    else:
        if payload.program_key not in DEFAULT_WEEKLY_PROGRAMS:
            raise HTTPException(
                status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
                detail="Unsupported default workout program.",
            )
        extra["default_workout_program"] = payload.program_key
    member.extra_data = extra
    member.updated_by = current_user.id
    db.commit()
    db.refresh(member)

    trainer_plans = _get_workout_plans(db, member)
    gym_tz = resolve_gym_tz(gym)
    today = gym_local_today(gym) if gym is not None else _today()
    overview = build_weekly_schedule_overview(
        member=member,
        gym=gym,
        trainer_plans=trainer_plans,
        today=today,
        tz=gym_tz,
        db=db,
    )
    return MemberWorkoutScheduleOverview(**overview)


@router.post("/workouts/{plan_id}/complete", response_model=MemberWorkoutRead)
def complete_member_workout(
    plan_id: UUID,
    payload: MemberWorkoutComplete | None = None,
    db: Session = Depends(get_db),
    current_user: User = Depends(require_member),
) -> MemberWorkoutRead:
    member = _get_current_member(db, current_user)
    gym = db.scalar(select(Gym).where(Gym.id == member.gym_id, Gym.is_active.is_(True)))
    gym_tz = resolve_gym_tz(gym)
    today = gym_local_today(gym) if gym is not None else _today()

    plan: Any = db.scalar(
        select(WorkoutPlan).where(
            WorkoutPlan.id == plan_id,
            WorkoutPlan.gym_id == member.gym_id,
            WorkoutPlan.member_id == member.id,
            WorkoutPlan.is_active.is_(True),
        )
    )
    is_default_completion = False
    trainer_plans = _get_workout_plans(db, member)
    if plan is None:
        # Allow completing any active default fallback workout (for valid days not covered by trainer)
        plan, _ = find_default_workout_by_id(
            plan_id=plan_id,
            member=member,
            gym=gym,
            today=today,
            tz=gym_tz,
            trainer_plans=trainer_plans,
            db=db,
        )
        is_default_completion = plan is not None
    if plan is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Workout plan was not found.")

    extra = _as_dict(member.extra_data)
    completions = _as_list(extra.get("workout_completions"))
    sessions = [item for item in _as_list(plan.sessions) if isinstance(item, dict)]
    today_item = extract_day_workout_item(sessions, today) or _extract_today_item(sessions)
    planned_duration = estimate_workout_duration_minutes(
        today_workout=today_item,
        sessions=sessions,
        is_assigned_today=True,
    )
    recorded_duration = (
        int(payload.duration_minutes)
        if payload is not None and payload.duration_minutes is not None and payload.duration_minutes > 0
        else planned_duration
    )
    recorded_calories = (
        int(payload.calories_burned)
        if payload is not None and payload.calories_burned is not None and payload.calories_burned > 0
        else estimate_workout_energy_kcal(
            duration_minutes=recorded_duration,
            today_workout=today_item,
            level=plan.level,
            goal=plan.goal,
            weight_kg=_safe_float(extra.get("weight")),
        )
    )
    completion_record: dict[str, Any] = {
        "workout_plan_uuid": str(plan.id),
        "workout_plan_name": plan.title,
        "completed_at": _now().isoformat(),
        "status": "completed",
        "duration_minutes": recorded_duration,
        "calories_burned": recorded_calories,
        "notes": payload.notes if payload else None,
        "exercises": payload.exercises if payload else [],
    }
    if is_default_completion:
        completion_record["is_default"] = True
        completion_record["workout_type"] = getattr(plan, "workout_type", None)
        completion_record["program_key"] = getattr(plan, "program_key", None)

    completions.insert(0, completion_record)
    extra = dict(_as_dict(member.extra_data))
    extra["workout_completions"] = completions[:200]
    member.extra_data = snapshot_today(extra, _now())
    member.updated_by = current_user.id
    apply_workout_completion_to_nutrition(
        db,
        member,
        calories_burned=recorded_calories,
        gym=gym,
        completed_at=_now(),
        actor_id=current_user.id,
        commit=False,
    )
    db.commit()
    db.refresh(member)

    if is_default_completion:
        refreshed_plan, refreshed_plans = find_default_workout_by_id(
            plan_id=plan_id,
            member=member,
            gym=gym,
            today=today,
            tz=gym_tz,
            trainer_plans=trainer_plans,
            db=db,
        )
        return _workout_response(refreshed_plan or plan, member, gym=gym, all_plans=refreshed_plans)

    refreshed_effective = _resolve_effective_workout_plans(trainer_plans, member, gym, db=db)
    return _workout_response(plan, member, gym=gym, all_plans=refreshed_effective)


@router.get("/meals", response_model=list[MemberMealPlanRead])
def get_member_meals(
    target_date: date | None = Query(default=None),
    db: Session = Depends(get_db),
    current_user: User = Depends(require_member),
) -> list[MemberMealPlanRead]:
    member = _get_current_member(db, current_user)
    gym = db.scalar(select(Gym).where(Gym.id == member.gym_id, Gym.is_active.is_(True)))
    gym_tz = resolve_gym_tz(gym)
    today = gym_local_today(gym) if gym is not None else _today()
    resolved_date = target_date or today
    day_state = resolve_effective_meal_plans_for_date(
        db=db,
        member=member,
        gym=gym,
        db_diet_plans=_get_meal_plans(db, member),
        trainer_workouts=_get_workout_plans(db, member, limit=100),
        target_date=resolved_date,
        tz=gym_tz,
    )
    return [_meal_response(plan, member, day_state=day_state, tz=gym_tz) for plan in day_state["effective_plans"]]


@router.get("/nutrition/day", response_model=MemberNutritionDaySummary)
def get_member_nutrition_day(
    target_date: date | None = Query(default=None),
    db: Session = Depends(get_db),
    current_user: User = Depends(require_member),
) -> MemberNutritionDaySummary:
    member = _get_current_member(db, current_user)
    gym = db.scalar(select(Gym).where(Gym.id == member.gym_id, Gym.is_active.is_(True)))
    gym_tz = resolve_gym_tz(gym)
    today = gym_local_today(gym) if gym is not None else _today()
    resolved_date = target_date or today
    return _build_nutrition_day_summary(
        db=db,
        member=member,
        gym=gym,
        target_date=resolved_date,
        today=today,
        tz=gym_tz,
    )


@router.post("/nutrition/log", response_model=MemberNutritionDaySummary)
def log_member_nutrition(
    payload: MemberNutritionLogUpdate,
    db: Session = Depends(get_db),
    current_user: User = Depends(require_member),
) -> MemberNutritionDaySummary:
    member = _get_current_member(db, current_user, lock=True)
    gym = db.scalar(select(Gym).where(Gym.id == member.gym_id, Gym.is_active.is_(True)))
    gym_tz = resolve_gym_tz(gym)
    today = gym_local_today(gym) if gym is not None else _today()
    resolved_date = payload.target_date or today
    diet_plans = _get_meal_plans(db, member)
    trainer_workouts = _get_workout_plans(db, member, limit=100)

    persist_daily_nutrition_update(
        db=db,
        member=member,
        gym=gym,
        db_diet_plans=diet_plans,
        trainer_workouts=trainer_workouts,
        target_date=resolved_date,
        tz=gym_tz,
        actor_id=current_user.id,
        water_delta_ml=payload.water_delta_ml,
        water_logged_ml=payload.water_logged_ml,
        calories_delta_kcal=payload.calories_delta_kcal,
        food_logged_kcal=payload.food_logged_kcal,
        protein_delta_g=payload.protein_delta_g,
        carbs_delta_g=payload.carbs_delta_g,
        fat_delta_g=payload.fat_delta_g,
        remove_food_id=payload.remove_food_id,
        restore_foods=payload.restore_foods,
        toggle_completed_food_id=payload.toggle_completed_food_id,
        food_completed=payload.food_completed,
        delete_completed_food_id=payload.delete_completed_food_id,
        split_food=payload.split_food.model_dump() if payload.split_food is not None else None,
        unsplit_food_id=payload.unsplit_food_id,
    )
    db.commit()
    db.refresh(member)
    return _build_nutrition_day_summary(
        db=db,
        member=member,
        gym=gym,
        target_date=resolved_date,
        today=today,
        tz=gym_tz,
        db_diet_plans=diet_plans,
        trainer_workouts=trainer_workouts,
    )


@router.get("/nutrition/default-catalog", response_model=DefaultMealCatalogRead)
def get_member_default_meal_catalog(
    target_date: date | None = Query(default=None),
    db: Session = Depends(get_db),
    current_user: User = Depends(require_member),
) -> DefaultMealCatalogRead:
    member = _get_current_member(db, current_user)
    gym = db.scalar(select(Gym).where(Gym.id == member.gym_id, Gym.is_active.is_(True)))
    today = gym_local_today(gym) if gym is not None else _today()
    return DefaultMealCatalogRead(
        **serialize_default_meal_catalog(
            member=member,
            gym=gym,
            target_date=target_date or today,
        )
    )


@router.post("/nutrition/generate-from-workout", response_model=MemberMealPlanRead, status_code=status.HTTP_201_CREATED)
def generate_member_meal_plan_from_workout(
    payload: MemberGenerateMealPlanRequest,
    db: Session = Depends(get_db),
    current_user: User = Depends(require_member),
) -> MemberMealPlanRead:
    member = _get_current_member(db, current_user)
    if payload.workout_key and payload.workout_key.strip().lower() not in DEFAULT_WORKOUT_MEAL_PLANS:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail="Unsupported workout_key for default meal plan generation.",
        )
    gym = db.scalar(select(Gym).where(Gym.id == member.gym_id, Gym.is_active.is_(True)))
    gym_tz = resolve_gym_tz(gym)
    today = gym_local_today(gym) if gym is not None else _today()
    resolved_date = payload.target_date or today
    trainer_workouts = _get_workout_plans(db, member, limit=100)

    plan = generate_workout_based_diet_plan(
        db=db,
        member=member,
        gym=gym,
        trainer_workouts=trainer_workouts,
        workout_key=payload.workout_key,
        target_date=resolved_date,
        actor_id=current_user.id,
        as_personal_plan=True,
        custom_title=payload.title,
        calories_override=payload.calories_per_day,
        commit=True,
    )
    day_state = resolve_effective_meal_plans_for_date(
        db=db,
        member=member,
        gym=gym,
        db_diet_plans=_get_meal_plans(db, member),
        trainer_workouts=trainer_workouts,
        target_date=resolved_date,
        tz=gym_tz,
    )
    return _meal_response(plan, member, day_state=day_state, tz=gym_tz)


@router.post("/meals", response_model=MemberMealPlanRead, status_code=status.HTTP_201_CREATED)
def create_member_meal_plan(
    payload: MemberMealPlanCreate,
    db: Session = Depends(get_db),
    current_user: User = Depends(require_member),
) -> MemberMealPlanRead:
    member = _get_current_member(db, current_user)
    plan = DietPlan(
        gym_id=member.gym_id,
        member_id=member.id,
        trainer_id=None,
        title=payload.title.strip(),
        category="Custom",
        calories_per_day=payload.calories_per_day,
        meals=payload.meals,
        created_by=current_user.id,
        updated_by=current_user.id,
    )
    db.add(plan)
    db.commit()
    db.refresh(plan)
    gym = db.scalar(select(Gym).where(Gym.id == member.gym_id, Gym.is_active.is_(True)))
    gym_tz = resolve_gym_tz(gym)
    today = gym_local_today(gym) if gym is not None else _today()
    day_state = resolve_effective_meal_plans_for_date(
        db=db,
        member=member,
        gym=gym,
        db_diet_plans=_get_meal_plans(db, member),
        trainer_workouts=_get_workout_plans(db, member, limit=100),
        target_date=today,
        tz=gym_tz,
    )
    return _meal_response(plan, member, day_state=day_state, tz=gym_tz)


@router.post("/meals/{plan_id}/complete", response_model=MemberMealPlanRead)
def complete_member_meal(
    plan_id: UUID,
    payload: MemberMealComplete | None = None,
    db: Session = Depends(get_db),
    current_user: User = Depends(require_member),
) -> MemberMealPlanRead:
    member = _get_current_member(db, current_user, lock=True)
    gym = db.scalar(select(Gym).where(Gym.id == member.gym_id, Gym.is_active.is_(True)))
    gym_tz = resolve_gym_tz(gym)
    today = gym_local_today(gym) if gym is not None else _today()
    resolved_date = (payload.target_date if payload and payload.target_date else None) or today

    plan: Any = db.scalar(
        select(DietPlan).where(
            DietPlan.id == plan_id,
            DietPlan.gym_id == member.gym_id,
            DietPlan.member_id == member.id,
            DietPlan.is_active.is_(True),
        )
    )
    diet_plans = _get_meal_plans(db, member)
    trainer_workouts = _get_workout_plans(db, member, limit=100)
    day_state = resolve_effective_meal_plans_for_date(
        db=db,
        member=member,
        gym=gym,
        db_diet_plans=diet_plans,
        trainer_workouts=trainer_workouts,
        target_date=resolved_date,
        tz=gym_tz,
    )
    if plan is None:
        # Also allow completing today's / target_date's PulseFit default workout-matched meal plan
        plan = next((item for item in day_state["effective_plans"] if item.id == plan_id), None)
    if plan is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Meal plan was not found.")

    extra = _as_dict(member.extra_data)
    completions = _as_list(extra.get("meal_completions"))
    already_completed = meal_completed_on_date(completions, plan.id, resolved_date, tz=gym_tz)
    if not already_completed:
        completions.insert(
            0,
            {
                "meal_plan_uuid": str(plan.id),
                "meal_plan_name": plan.title,
                "completed_at": _now().isoformat(),
                "completed_date": resolved_date.isoformat(),
                "status": "completed",
                "is_default_plan": bool(getattr(plan, "is_default_plan", False)),
                "notes": payload.notes if payload else None,
                "water_ml": payload.water_ml if payload else None,
                "extra_meal": payload.extra_meal if payload else None,
            },
        )
        _set_member_extra(member, "meal_completions", completions[:200])

    # Sync water_ml (if supplied) and completed meal calories/macros into DailyMemberLog + extra_data
    refreshed_state = persist_daily_nutrition_update(
        db=db,
        member=member,
        gym=gym,
        db_diet_plans=diet_plans,
        trainer_workouts=trainer_workouts,
        target_date=resolved_date,
        tz=gym_tz,
        actor_id=current_user.id,
        water_logged_ml=payload.water_ml if (payload is not None and payload.water_ml is not None) else None,
    )
    member.updated_by = current_user.id
    db.commit()
    db.refresh(member)
    return _meal_response(plan, member, day_state=refreshed_state, tz=gym_tz)


@router.delete("/meals/{plan_id}", response_model=MemberNutritionDaySummary)
def delete_member_meal_plan(
    plan_id: UUID,
    target_date: date | None = Query(default=None),
    db: Session = Depends(get_db),
    current_user: User = Depends(require_member),
) -> MemberNutritionDaySummary:
    """Allow a member to delete their personal meal plan or remove/dismiss the PulseFit default meal plan for a date."""
    member = _get_current_member(db, current_user, lock=True)
    gym = db.scalar(select(Gym).where(Gym.id == member.gym_id, Gym.is_active.is_(True)))
    gym_tz = resolve_gym_tz(gym)
    today = gym_local_today(gym) if gym is not None else _today()
    resolved_date = target_date or today

    plan = db.scalar(
        select(DietPlan).where(
            DietPlan.id == plan_id,
            DietPlan.gym_id == member.gym_id,
            DietPlan.member_id == member.id,
            DietPlan.is_active.is_(True),
        )
    )
    if plan is not None:
        if not can_member_delete_diet_plan(plan, member):
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="Trainer-assigned meal plans cannot be deleted by members.",
            )
        plan.is_active = False
        plan.updated_by = current_user.id
        db.commit()
    elif plan_id == default_meal_uuid(member.id, resolved_date):
        set_default_meal_plan_dismissed(
            member,
            resolved_date,
            dismissed=True,
            actor_id=current_user.id,
        )
        db.commit()
        db.refresh(member)
    else:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Meal plan was not found.",
        )

    return _build_nutrition_day_summary(
        db=db,
        member=member,
        gym=gym,
        target_date=resolved_date,
        today=today,
        tz=gym_tz,
    )


@router.delete("/meals/{plan_id}/completed", response_model=MemberNutritionDaySummary)
def delete_completed_member_meal(
    plan_id: UUID,
    target_date: date | None = Query(default=None),
    db: Session = Depends(get_db),
    current_user: User = Depends(require_member),
) -> MemberNutritionDaySummary:
    """Delete a completed meal plan from `target_date`'s Completed Meals list and recalculate daily kcal."""
    member = _get_current_member(db, current_user, lock=True)
    gym = db.scalar(select(Gym).where(Gym.id == member.gym_id, Gym.is_active.is_(True)))
    gym_tz = resolve_gym_tz(gym)
    today = gym_local_today(gym) if gym is not None else _today()
    resolved_date = target_date or today

    extra = _as_dict(member.extra_data)
    completions = _as_list(extra.get("meal_completions"))
    filtered = remove_meal_completion_on_date(completions, plan_id, resolved_date, tz=gym_tz)
    _set_member_extra(member, "meal_completions", filtered[:200])

    plan = db.scalar(
        select(DietPlan).where(
            DietPlan.id == plan_id,
            DietPlan.gym_id == member.gym_id,
            DietPlan.member_id == member.id,
            DietPlan.is_active.is_(True),
        )
    )
    if plan is not None and can_member_delete_diet_plan(plan, member):
        plan.is_active = False
        plan.updated_by = current_user.id
    elif plan_id == default_meal_uuid(member.id, resolved_date):
        set_default_meal_plan_dismissed(
            member,
            resolved_date,
            dismissed=True,
            actor_id=current_user.id,
        )

    diet_plans = _get_meal_plans(db, member)
    trainer_workouts = _get_workout_plans(db, member, limit=100)
    persist_daily_nutrition_update(
        db=db,
        member=member,
        gym=gym,
        db_diet_plans=diet_plans,
        trainer_workouts=trainer_workouts,
        target_date=resolved_date,
        tz=gym_tz,
        actor_id=current_user.id,
    )
    member.updated_by = current_user.id
    db.commit()
    db.refresh(member)
    return _build_nutrition_day_summary(
        db=db,
        member=member,
        gym=gym,
        target_date=resolved_date,
        today=today,
        tz=gym_tz,
        db_diet_plans=diet_plans,
        trainer_workouts=trainer_workouts,
    )


@router.post("/meals/default/restore", response_model=MemberNutritionDaySummary)
def restore_member_default_meal_plan(
    target_date: date | None = Query(default=None),
    db: Session = Depends(get_db),
    current_user: User = Depends(require_member),
) -> MemberNutritionDaySummary:
    """Restore a previously dismissed PulseFit default meal plan (and its food items) for `target_date`."""
    member = _get_current_member(db, current_user, lock=True)
    gym = db.scalar(select(Gym).where(Gym.id == member.gym_id, Gym.is_active.is_(True)))
    gym_tz = resolve_gym_tz(gym)
    today = gym_local_today(gym) if gym is not None else _today()
    resolved_date = target_date or today

    set_default_meal_plan_dismissed(
        member,
        resolved_date,
        dismissed=False,
        actor_id=current_user.id,
    )
    db.commit()
    db.refresh(member)
    return _build_nutrition_day_summary(
        db=db,
        member=member,
        gym=gym,
        target_date=resolved_date,
        today=today,
        tz=gym_tz,
    )


@router.get("/nutrition/reminder-settings", response_model=NutritionReminderSettingsRead)
def get_member_nutrition_reminder_settings(
    db: Session = Depends(get_db),
    current_user: User = Depends(require_member),
) -> NutritionReminderSettingsRead:
    member = _get_current_member(db, current_user)
    return NutritionReminderSettingsRead(**get_member_reminder_settings(member))


@router.put("/nutrition/reminder-settings", response_model=NutritionReminderSettingsRead)
def update_member_nutrition_reminder_settings(
    payload: NutritionReminderSettingsUpdate,
    db: Session = Depends(get_db),
    current_user: User = Depends(require_member),
) -> NutritionReminderSettingsRead:
    member = _get_current_member(db, current_user, lock=True)
    updated = save_member_reminder_settings(
        member,
        payload.model_dump(exclude_unset=True),
        actor_id=current_user.id,
    )
    db.commit()
    db.refresh(member)
    return NutritionReminderSettingsRead(**updated)


@router.post("/nutrition/reminder-sound", response_model=NutritionReminderSettingsRead)
def upload_member_nutrition_reminder_sound(
    payload: ReminderSoundUploadRequest,
    db: Session = Depends(get_db),
    current_user: User = Depends(require_member),
) -> NutritionReminderSettingsRead:
    member = _get_current_member(db, current_user, lock=True)
    try:
        updated = validate_and_store_custom_alarm_sound(
            member,
            filename=payload.filename,
            content_base64=payload.content_base64,
            mime_type=payload.mime_type,
            actor_id=current_user.id,
        )
    except ValueError as exc:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc)) from exc
    db.commit()
    db.refresh(member)
    return NutritionReminderSettingsRead(**updated)


@router.get("/nutrition/reminder-sound/{sound_id}")
def get_member_nutrition_reminder_sound(
    sound_id: str,
    db: Session = Depends(get_db),
    current_user: User = Depends(require_member),
) -> Response:
    member = _get_current_member(db, current_user)
    loaded = read_custom_alarm_sound(member, sound_id)
    if loaded is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Alarm sound was not found.")
    audio_bytes, mime_type, filename = loaded
    return Response(
        content=audio_bytes,
        media_type=mime_type,
        headers={
            "Content-Disposition": f'inline; filename="{filename}"',
            "Cache-Control": "private, max-age=3600",
        },
    )


@router.delete("/nutrition/reminder-sound", response_model=NutritionReminderSettingsRead)
def remove_member_nutrition_reminder_sound(
    db: Session = Depends(get_db),
    current_user: User = Depends(require_member),
) -> NutritionReminderSettingsRead:
    member = _get_current_member(db, current_user, lock=True)
    updated = delete_custom_alarm_sound(member, actor_id=current_user.id)
    db.commit()
    db.refresh(member)
    return NutritionReminderSettingsRead(**updated)


@router.post("/nutrition/reminders/check-due", response_model=DueRemindersCheckResponse)
def check_due_member_nutrition_reminders(
    target_date: date | None = Query(default=None),
    db: Session = Depends(get_db),
    current_user: User = Depends(require_member),
) -> DueRemindersCheckResponse:
    """Evaluate due/missed incomplete meal & water reminders and record deduplicated bell notifications."""
    member = _get_current_member(db, current_user, lock=True)
    gym = db.scalar(select(Gym).where(Gym.id == member.gym_id, Gym.is_active.is_(True)))
    gym_tz = resolve_gym_tz(gym)
    today = gym_local_today(gym) if gym is not None else _today()
    resolved_date = target_date or today
    diet_plans = _get_meal_plans(db, member)
    trainer_workouts = _get_workout_plans(db, member, limit=100)
    day_state = resolve_effective_meal_plans_for_date(
        db=db,
        member=member,
        gym=gym,
        db_diet_plans=diet_plans,
        trainer_workouts=trainer_workouts,
        target_date=resolved_date,
        tz=gym_tz,
    )
    due_slots = evaluate_due_nutrition_reminders(
        member=member,
        daily_schedule=list(day_state.get("daily_schedule") or []),
        target_date=resolved_date,
    )
    created_count = 0
    if due_slots:
        for slot in due_slots:
            kind_label = "Meal" if slot["kind"] == "meal" else "Water"
            mode_label = "Alarm" if slot["reminder_mode"] == "alarm" else "Reminder"
            notif = Notification(
                gym_id=member.gym_id,
                user_id=current_user.id,
                title=f"{kind_label} {mode_label} ({slot['time']})",
                body=f"{slot['title']} — {slot['subtitle']} is still pending today.",
                channel="in_app",
                payload={
                    "type": "nutrition_reminder",
                    "category": "nutrition_reminder",
                    "route": "MemberMealPlan",
                    "slot_id": slot["slot_id"],
                    "kind": slot["kind"],
                    "reminder_mode": slot["reminder_mode"],
                    "date": resolved_date.isoformat(),
                },
                created_by=current_user.id,
                updated_by=current_user.id,
            )
            db.add(notif)
            created_count += 1
        member.updated_by = current_user.id
        db.commit()
        db.refresh(member)

    return DueRemindersCheckResponse(
        date=resolved_date,
        due_reminders=[DailyScheduleSlotRead(**s) for s in due_slots],
        notifications_created=created_count,
    )


@router.get("/progress", response_model=list[MemberProgressLogRead])
def get_member_progress(
    db: Session = Depends(get_db),
    current_user: User = Depends(require_member),
) -> list[MemberProgressLogRead]:
    member = _get_current_member(db, current_user)
    extra = _as_dict(member.extra_data)
    height = extra.get("height")
    logs = [item for item in _as_list(extra.get("progress_logs")) if isinstance(item, dict)]
    return [_progress_response(item, height=height) for item in logs]


@router.post("/progress", response_model=MemberProgressLogRead, status_code=201)
def create_member_progress_log(
    payload: MemberProgressLogCreate,
    db: Session = Depends(get_db),
    current_user: User = Depends(require_member),
) -> MemberProgressLogRead:
    member = _get_current_member(db, current_user, lock=True)
    extra = _as_dict(member.extra_data)
    logs = [item for item in _as_list(extra.get("progress_logs")) if isinstance(item, dict)]
    data = payload.model_dump()
    measurements = _as_dict(data.get("measurements"))
    if measurements.get("height_cm") is not None and not extra.get("height"):
        extra["height"] = _safe_float(measurements.get("height_cm"))
    if data.get("weight") is not None and data.get("bmi") is None:
        data["bmi"] = _calculate_bmi(extra.get("height"), data["weight"])
    raw = {
        "progress_uuid": str(uuid4()),
        "logged_at": _now().isoformat(),
        **data,
    }
    logs.insert(0, raw)
    extra["progress_logs"] = logs[:300]
    if data.get("weight") is not None:
        extra["weight"] = data["weight"]
    if data.get("bmi") is not None:
        extra["bmi"] = data["bmi"]
    member.extra_data = snapshot_today(extra, _now())
    member.updated_by = current_user.id
    db.commit()
    db.refresh(member)
    return _progress_response(raw, height=extra.get("height"))


@router.delete("/progress/{progress_id}")
def delete_member_progress_log(
    progress_id: UUID,
    db: Session = Depends(get_db),
    current_user: User = Depends(require_member),
) -> dict[str, bool]:
    member = _get_current_member(db, current_user, lock=True)
    extra = _as_dict(member.extra_data)
    logs = [item for item in _as_list(extra.get("progress_logs")) if isinstance(item, dict)]
    filtered = [l for l in logs if _coerce_uuid(l.get("progress_uuid")) != progress_id]
    if len(filtered) != len(logs):
        extra["progress_logs"] = filtered
        latest_weight_log = next((l for l in filtered if _safe_float(l.get("weight")) is not None), None)
        if latest_weight_log is not None:
            extra["weight"] = _safe_float(latest_weight_log.get("weight"))
            extra["bmi"] = _safe_float(latest_weight_log.get("bmi")) or _calculate_bmi(
                extra.get("height"), extra["weight"]
            )
        member.extra_data = snapshot_today(extra, _now())
        member.updated_by = current_user.id
        db.commit()
    return {"success": True}


@router.get("/trainer", response_model=MemberTrainerRead | None)
def get_member_trainer(
    db: Session = Depends(get_db),
    current_user: User = Depends(require_member),
) -> MemberTrainerRead | None:
    member = _get_current_member(db, current_user)
    if member.trainer_id is None:
        return None
    trainer = db.scalar(
        select(Trainer).where(
            Trainer.id == member.trainer_id,
            Trainer.gym_id == member.gym_id,
            Trainer.is_active.is_(True),
        )
    )
    if trainer is None:
        return None
    trainer_extra = _as_dict(trainer.extra_data)
    workouts = _get_workout_plans(db, member)
    meals = _get_meal_plans(db, member)

    # Dynamic Stats Calculation:
    # 1. Total Reviews & Average Rating calculated from actual member reviews in trainer_feedback
    feedback_stats = db.execute(
        select(
            func.count(TrainerFeedback.id),
            func.coalesce(func.avg(TrainerFeedback.rating), 0.0),
        ).where(
            TrainerFeedback.gym_id == member.gym_id,
            TrainerFeedback.trainer_id == trainer.id,
            TrainerFeedback.is_active.is_(True),
        )
    ).first()
    total_reviews = int(feedback_stats[0]) if feedback_stats else 0
    average_rating = round(float(feedback_stats[1]), 1) if feedback_stats else 0.0

    # 2. Active Clients: Count of active member assignments linked to this trainer_id
    active_clients = db.scalar(
        select(func.count(Member.id)).where(
            Member.gym_id == member.gym_id,
            Member.trainer_id == trainer.id,
            Member.is_active.is_(True),
            func.lower(Member.status) == "active",
        )
    ) or 0

    # Designation / Role
    role = (
        trainer_extra.get("role")
        or trainer_extra.get("designation")
        or (trainer.specialties[0] if trainer.specialties else "Head Strength Coach")
    )

    # Qualifications & Experience tags: clean and deduplicate to eliminate repeated subtext
    raw_quals = trainer_extra.get("qualifications")
    if not isinstance(raw_quals, list):
        raw_quals = trainer.specialties[1:] if len(trainer.specialties) > 1 else trainer.specialties

    clean_qualifications: list[str] = []
    seen_quals: set[str] = set()
    for item in raw_quals:
        if not isinstance(item, str):
            continue
        subparts = [p.strip() for p in item.replace("•", "|").split("|") if p.strip()]
        for sub in subparts:
            low = sub.lower()
            if low not in seen_quals and low != (role or "").lower():
                seen_quals.add(low)
                clean_qualifications.append(sub)

    if not clean_qualifications:
        clean_qualifications = ["Certified Master Personal Trainer", "6+ Yrs Experience"]

    # Working Hours & Weekly Schedule (Mon–Sun)
    raw_schedule = [item for item in _as_list(trainer_extra.get("schedule")) if isinstance(item, dict)]
    default_schedule = [
        {"day": "Mon", "hours": "06:00 - 20:00", "active": True, "slot": "Morning & Evening"},
        {"day": "Tue", "hours": "06:00 - 20:00", "active": True, "slot": "Morning & Evening"},
        {"day": "Wed", "hours": "06:00 - 20:00", "active": True, "slot": "Morning & Evening"},
        {"day": "Thu", "hours": "06:00 - 20:00", "active": True, "slot": "Morning & Evening"},
        {"day": "Fri", "hours": "06:00 - 20:00", "active": True, "slot": "Morning & Evening"},
        {"day": "Sat", "hours": "07:00 - 18:00", "active": True, "slot": "Half Day"},
        {"day": "Sun", "hours": "Off Duty", "active": False, "slot": "Rest Day"},
    ]
    weekly_schedule = raw_schedule if raw_schedule else default_schedule

    # Live dynamic availability & next session slot
    day_indices = ["Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun"]
    today_day_str = day_indices[_now().weekday()]
    today_schedule = next((s for s in weekly_schedule if str(s.get("day", "")).lower().startswith(today_day_str.lower())), None)
    is_on_duty_today = bool(today_schedule.get("active")) if today_schedule else True

    availability_status = trainer_extra.get("availability_status")
    if not availability_status:
        availability_status = "On Duty Today • Available" if is_on_duty_today else "Off Duty Today • Unavailable"

    next_available_slot = trainer_extra.get("next_available_slot")
    if not next_available_slot:
        if is_on_duty_today:
            next_available_slot = "Next Available Slot: Today at 04:30 PM (Gym Floor)"
        else:
            next_available_slot = "Next Available Slot: Tomorrow at 09:00 AM (Gym Floor)"

    return MemberTrainerRead(
        trainer_uuid=trainer.id,
        trainer_name=trainer.full_name,
        role=role,
        qualifications=clean_qualifications,
        trainer_photo=trainer_extra.get("photo") or trainer_extra.get("profile_photo"),
        email=trainer.email,
        phone=trainer.phone,
        specialization=trainer.specialties or [role, *clean_qualifications],
        schedule=weekly_schedule,
        assigned_workout_plans=[plan.title for plan in workouts],
        assigned_meal_plans=[plan.title for plan in meals if _is_trainer_assigned_diet_plan(plan, member)],
        trainer_notes=trainer_extra.get("notes") or trainer.bio,
        average_rating=average_rating,
        total_reviews=total_reviews,
        active_clients=active_clients,
        availability_status=availability_status,
        next_available_slot=next_available_slot,
    )


def _feedback_response(record: TrainerFeedback) -> MemberTrainerFeedbackRead:
    return MemberTrainerFeedbackRead(
        id=record.id, trainer_id=record.trainer_id, review_month=record.review_month,
        rating=record.rating, feedback_option=record.feedback_option, feedback_text=record.feedback_text,
        owner_reply=record.owner_reply, replied_at=record.replied_at,
        created_at=record.created_at, updated_at=record.updated_at,
    )


@router.get("/trainer/feedback", response_model=MemberTrainerFeedbackRead | None)
def get_member_trainer_feedback(
    db: Session = Depends(get_db), current_user: User = Depends(require_member),
) -> MemberTrainerFeedbackRead | None:
    member = _get_current_member(db, current_user)
    if member.trainer_id is None:
        return None
    month = _today().replace(day=1)
    record = db.scalar(select(TrainerFeedback).where(
        TrainerFeedback.gym_id == member.gym_id, TrainerFeedback.member_id == member.id,
        TrainerFeedback.trainer_id == member.trainer_id, TrainerFeedback.review_month == month,
        TrainerFeedback.is_active.is_(True),
    ))
    return _feedback_response(record) if record else None


@router.put("/trainer/feedback", response_model=MemberTrainerFeedbackRead)
def upsert_member_trainer_feedback(
    payload: TrainerFeedbackUpsert,
    db: Session = Depends(get_db), current_user: User = Depends(require_member),
) -> MemberTrainerFeedbackRead:
    member = _get_current_member(db, current_user, lock=True)
    if member.trainer_id is None:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="You do not have an assigned trainer.")
    trainer = db.scalar(select(Trainer.id).where(
        Trainer.id == member.trainer_id, Trainer.gym_id == member.gym_id, Trainer.is_active.is_(True),
    ))
    if trainer is None:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Your assigned trainer is unavailable.")
    month = _today().replace(day=1)
    record = db.scalar(select(TrainerFeedback).where(
        TrainerFeedback.gym_id == member.gym_id, TrainerFeedback.member_id == member.id,
        TrainerFeedback.trainer_id == member.trainer_id, TrainerFeedback.review_month == month,
    ).with_for_update())
    values = payload.model_dump()
    if record is None:
        record = TrainerFeedback(gym_id=member.gym_id, member_id=member.id, trainer_id=member.trainer_id,
                                 review_month=month, created_by=current_user.id, updated_by=current_user.id, **values)
        db.add(record)
    else:
        for key, value in values.items():
            setattr(record, key, value)
        record.updated_by = current_user.id
    try:
        db.commit()
    except IntegrityError as exc:
        db.rollback()
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail="A review already exists for this trainer this month.") from exc
    db.refresh(record)
    return _feedback_response(record)


def _gym_feedback_response(record: GymFeedback) -> MemberGymFeedbackRead:
    return MemberGymFeedbackRead(
        id=record.id, review_month=record.review_month, rating=record.rating,
        feedback_text=record.feedback_text, owner_reply=record.owner_reply, replied_at=record.replied_at,
        created_at=record.created_at, updated_at=record.updated_at,
    )


@router.get("/gym/feedback", response_model=MemberGymFeedbackRead | None)
def get_member_gym_feedback(
    db: Session = Depends(get_db), current_user: User = Depends(require_member),
) -> MemberGymFeedbackRead | None:
    member = _get_current_member(db, current_user)
    month = _today().replace(day=1)
    record = db.scalar(select(GymFeedback).where(
        GymFeedback.gym_id == member.gym_id, GymFeedback.member_id == member.id,
        GymFeedback.review_month == month, GymFeedback.is_active.is_(True),
    ))
    return _gym_feedback_response(record) if record else None


@router.put("/gym/feedback", response_model=MemberGymFeedbackRead)
def upsert_member_gym_feedback(
    payload: GymFeedbackUpsert, db: Session = Depends(get_db), current_user: User = Depends(require_member),
) -> MemberGymFeedbackRead:
    member = _get_current_member(db, current_user, lock=True)
    month = _today().replace(day=1)
    record = db.scalar(select(GymFeedback).where(
        GymFeedback.gym_id == member.gym_id, GymFeedback.member_id == member.id,
        GymFeedback.review_month == month,
    ))
    if record is None:
        record = GymFeedback(gym_id=member.gym_id, member_id=member.id, review_month=month,
                             rating=payload.rating, feedback_text=payload.feedback_text, created_by=current_user.id)
        db.add(record)
    else:
        record.rating = payload.rating
        record.feedback_text = payload.feedback_text
        record.updated_by = current_user.id
    try:
        db.commit()
    except IntegrityError as exc:
        db.rollback()
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail="A gym review already exists for this month.") from exc
    db.refresh(record)
    return _gym_feedback_response(record)


@router.get("/classes", response_model=list[MemberClassRead])
def get_member_classes(
    db: Session = Depends(get_db),
    current_user: User = Depends(require_member),
) -> list[MemberClassRead]:
    member = _get_current_member(db, current_user)
    gym = _get_gym(db, current_user)
    return [_class_response(raw, gym, member) for raw in _gym_classes(gym)]


@router.post("/classes/{class_id}/book", response_model=MemberClassRead)
def book_member_class(
    class_id: UUID,
    db: Session = Depends(get_db),
    current_user: User = Depends(require_member),
) -> MemberClassRead:
    member = _get_current_member(db, current_user)
    gym = _get_gym(db, current_user)
    class_raw = next((raw for raw in _gym_classes(gym) if _class_uuid(raw, gym.id) == class_id), None)
    if class_raw is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Class was not found.")
    current = _class_response(class_raw, gym, member)
    if current.booking_status in {"booked", "waiting_list"}:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail="Class is already booked.")
    booking_status = "booked" if current.available_seats > 0 else "waiting_list"
    bookings = [item for item in _member_bookings(member) if str(item.get("class_uuid")) != str(class_id)]
    bookings.insert(
        0,
        {
            "class_uuid": str(class_id),
            "class_name": current.class_name,
            "status": booking_status,
            "booked_at": _now().isoformat(),
        },
    )
    _set_member_extra(member, "class_bookings", bookings[:100])
    member.updated_by = current_user.id
    db.commit()
    db.refresh(member)
    return _class_response(class_raw, gym, member)


@router.post("/classes/{class_id}/cancel", response_model=MemberClassRead)
def cancel_member_class(
    class_id: UUID,
    db: Session = Depends(get_db),
    current_user: User = Depends(require_member),
) -> MemberClassRead:
    member = _get_current_member(db, current_user)
    gym = _get_gym(db, current_user)
    class_raw = next((raw for raw in _gym_classes(gym) if _class_uuid(raw, gym.id) == class_id), None)
    if class_raw is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Class was not found.")
    bookings = _member_bookings(member)
    found = False
    for booking in bookings:
        if str(booking.get("class_uuid")) == str(class_id) and booking.get("status") != "cancelled":
            booking["status"] = "cancelled"
            booking["cancelled_at"] = _now().isoformat()
            found = True
    if not found:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Class booking was not found.")
    _set_member_extra(member, "class_bookings", bookings[:100])
    member.updated_by = current_user.id
    db.commit()
    db.refresh(member)
    return _class_response(class_raw, gym, member)


def _sync_member_notifications(db: Session, current_user: User) -> None:
    if getattr(current_user, "gym_id", None) is None or not hasattr(db, "scalars"):
        return
    try:
        member = db.scalar(_member_base_statement(current_user))
        if member is None:
            return
        gym = db.scalar(select(Gym).where(Gym.id == current_user.gym_id))
        gym_name = getattr(gym, "name", None) or getattr(member, "gym_name", None) or "Your Gym"
        existing_ids = set(
            db.scalars(
                select(Notification.id).where(
                    Notification.user_id == current_user.id,
                    Notification.gym_id == current_user.gym_id,
                )
            ).all()
        )
        events: list[tuple[str, str, str, str, datetime | None]] = []
        for p in db.scalars(
            select(Payment)
            .where(Payment.gym_id == member.gym_id, Payment.member_id == member.id, Payment.is_active.is_(True))
            .order_by(Payment.created_at.desc())
            .limit(10)
        ).all():
            plan_label = getattr(p, "membership_plan_name", None) or _as_dict(p.extra_data).get("plan_name") or "Membership Plan"
            amt = f"₹{p.amount_cents // 100:,}" if p.currency == "INR" else f"{p.currency} {p.amount_cents / 100:.2f}"
            rcp = f"RCP-{str(p.id).replace('-', '')[:8].upper()}"
            if str(p.status) == "paid":
                events.append((
                    f"payment:{p.id}:paid",
                    "Payment Confirmed",
                    f"Your payment of {amt} for the {plan_label} was successfully received via {p.method}. Receipt {rcp} generated.",
                    "payment",
                    p.paid_at or p.created_at,
                ))
            elif str(p.status) == "pending":
                events.append((
                    f"payment:{p.id}:pending",
                    "Payment Verification Pending",
                    f"Your payment of {amt} for the {plan_label} has been submitted and is awaiting gym verification.",
                    "payment",
                    p.created_at,
                ))
        for w in db.scalars(
            select(WorkoutPlan)
            .where(WorkoutPlan.gym_id == member.gym_id, WorkoutPlan.member_id == member.id, WorkoutPlan.is_active.is_(True))
            .order_by(WorkoutPlan.created_at.desc())
            .limit(10)
        ).all():
            trainer_label = getattr(w, "trainer_name", None) or "Your trainer"
            level_label = f" - {w.level} level" if getattr(w, "level", None) else ""
            events.append((
                f"workout:{w.id}",
                f"{w.title} Schedule",
                f"{trainer_label} scheduled your {w.title}{level_label} routine for today at 5:00 PM. Tap to preview setup.",
                "workout",
                w.created_at,
            ))
        for d in db.scalars(
            select(DietPlan)
            .where(DietPlan.gym_id == member.gym_id, DietPlan.member_id == member.id, DietPlan.is_active.is_(True))
            .order_by(DietPlan.created_at.desc())
            .limit(5)
        ).all():
            events.append((
                f"diet:{d.id}",
                f"Meal Plan Updated: {d.title}",
                f"Your nutrition plan ({d.calories_per_day or 2000} kcal/day) is active and ready to track.",
                "workout",
                d.created_at,
            ))
        events.append((
            f"announcement:schedule:{member.gym_id}",
            "Gym Schedule Announcement",
            f"{gym_name} added new weekend HIIT and Yoga Recovery classes. Slots are open for reservation.",
            "announcement",
            _now() - timedelta(days=2),
        ))
        added = False
        for key, title, body, ntype, created_at in events:
            nid = uuid5(NAMESPACE_URL, f"pulsefit:member-notification:{current_user.id}:{key}")
            if nid in existing_ids:
                continue
            existing_ids.add(nid)
            notif = Notification(
                id=nid,
                gym_id=current_user.gym_id,
                user_id=current_user.id,
                title=title,
                body=body,
                channel="in_app",
                payload={"type": ntype, "category": ntype},
                created_by=current_user.id,
                updated_by=current_user.id,
            )
            if created_at is not None:
                notif.created_at = created_at
            db.add(notif)
            added = True
        if added:
            db.commit()
        sync_member_expiry_notification_for_member(db, member, gym=gym, commit=True)
    except Exception:
        if hasattr(db, "rollback"):
            db.rollback()


@router.get("/notifications", response_model=list[MemberNotificationRead])
def get_member_notifications(
    unread_only: bool = Query(default=False),
    db: Session = Depends(get_db),
    current_user: User = Depends(require_member),
) -> list[MemberNotificationRead]:
    _sync_member_notifications(db, current_user)
    statement = select(Notification).where(
        Notification.gym_id == current_user.gym_id,
        Notification.user_id == current_user.id,
        Notification.is_active.is_(True),
    )
    if unread_only:
        statement = statement.where(Notification.read_at.is_(None))
    statement = statement.order_by(Notification.created_at.desc()).limit(100)
    return [_notification_response(item) for item in db.scalars(statement).all()]


@router.patch("/notifications/read-all", response_model=list[MemberNotificationRead])
@router.post("/notifications/read-all", response_model=list[MemberNotificationRead])
def mark_all_member_notifications_read(
    db: Session = Depends(get_db),
    current_user: User = Depends(require_member),
) -> list[MemberNotificationRead]:
    _sync_member_notifications(db, current_user)
    now = _now()
    items = db.scalars(
        select(Notification).where(
            Notification.gym_id == current_user.gym_id,
            Notification.user_id == current_user.id,
            Notification.is_active.is_(True),
        ).order_by(Notification.created_at.desc())
    ).all()
    for item in items:
        if item.read_at is None:
            item.read_at = now
            item.payload = {**_as_dict(item.payload), "push_pending": False}
            item.updated_by = current_user.id
    db.commit()
    return [_notification_response(item) for item in items]


@router.post("/notifications/clear-all")
@router.delete("/notifications")
def clear_all_member_notifications(
    db: Session = Depends(get_db),
    current_user: User = Depends(require_member),
) -> dict[str, Any]:
    _sync_member_notifications(db, current_user)
    now = _now()
    items = db.scalars(
        select(Notification).where(
            Notification.gym_id == current_user.gym_id,
            Notification.user_id == current_user.id,
            Notification.is_active.is_(True),
        )
    ).all()
    for item in items:
        item.is_active = False
        item.read_at = item.read_at or now
        item.payload = {**_as_dict(item.payload), "push_pending": False}
        item.updated_by = current_user.id
    db.commit()
    return {"status": "cleared", "cleared_count": len(items)}


@router.post("/notifications/delete-selected")
def delete_selected_member_notifications(
    payload: dict[str, Any],
    db: Session = Depends(get_db),
    current_user: User = Depends(require_member),
) -> dict[str, Any]:
    from app.schemas.notifications import NotificationBulkDeleteRequest

    parsed = NotificationBulkDeleteRequest.model_validate(payload)
    unique_ids = list(dict.fromkeys(parsed.notification_ids))
    now = _now()
    items = db.scalars(
        select(Notification).where(
            Notification.id.in_(unique_ids),
            Notification.gym_id == current_user.gym_id,
            Notification.user_id == current_user.id,
            Notification.is_active.is_(True),
        )
    ).all()
    deleted_ids: list[str] = []
    for item in items:
        item.is_active = False
        item.read_at = item.read_at or now
        item.payload = {**_as_dict(item.payload), "push_pending": False}
        item.updated_by = current_user.id
        deleted_ids.append(str(item.id))
    db.commit()
    return {
        "status": "deleted",
        "deleted_count": len(deleted_ids),
        "deleted_ids": deleted_ids,
    }


@router.delete("/notifications/{notification_id}")
def dismiss_member_notification(
    notification_id: UUID,
    db: Session = Depends(get_db),
    current_user: User = Depends(require_member),
) -> dict[str, Any]:
    notification = db.scalar(
        select(Notification).where(
            Notification.id == notification_id,
            Notification.gym_id == current_user.gym_id,
            Notification.user_id == current_user.id,
            Notification.is_active.is_(True),
        )
    )
    if notification is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Notification was not found.")
    notification.is_active = False
    notification.read_at = notification.read_at or _now()
    notification.payload = {**_as_dict(notification.payload), "push_pending": False}
    notification.updated_by = current_user.id
    db.commit()
    return {"status": "dismissed", "notification_uuid": str(notification_id)}


@router.patch("/notifications/{notification_id}/read", response_model=MemberNotificationRead)
def mark_member_notification_read(
    notification_id: UUID,
    db: Session = Depends(get_db),
    current_user: User = Depends(require_member),
) -> MemberNotificationRead:
    notification = db.scalar(
        select(Notification).where(
            Notification.id == notification_id,
            Notification.gym_id == current_user.gym_id,
            Notification.user_id == current_user.id,
            Notification.is_active.is_(True),
        )
    )
    if notification is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Notification was not found.")
    notification.read_at = notification.read_at or _now()
    notification.payload = {**_as_dict(notification.payload), "push_pending": False}
    notification.updated_by = current_user.id
    db.commit()
    db.refresh(notification)
    return _notification_response(notification)


@router.get("/goals", response_model=list[MemberGoalRead])
def get_member_goals(
    db: Session = Depends(get_db),
    current_user: User = Depends(require_member),
) -> list[MemberGoalRead]:
    member = _get_current_member(db, current_user)
    goals = [item for item in _as_list(_as_dict(member.extra_data).get("fitness_goals")) if isinstance(item, dict)]
    return [_goal_response(item) for item in goals]


@router.post("/goals", response_model=MemberGoalRead, status_code=201)
def create_member_goal(
    payload: MemberGoalCreate,
    db: Session = Depends(get_db),
    current_user: User = Depends(require_member),
) -> MemberGoalRead:
    member = _get_current_member(db, current_user, lock=True)
    goals = [item for item in _as_list(_as_dict(member.extra_data).get("fitness_goals")) if isinstance(item, dict)]
    raw = {
        "goal_uuid": str(uuid4()),
        "status": "active",
        "created_at": _now().isoformat(),
        **payload.model_dump(),
    }
    goals.insert(0, raw)
    _set_member_extra(member, "fitness_goals", goals[:100])
    member.extra_data = snapshot_today(record_calorie_target(_as_dict(member.extra_data), _now()), _now())
    member.updated_by = current_user.id
    db.commit()
    db.refresh(member)
    return _goal_response(raw)


@router.patch("/goals/{goal_id}", response_model=MemberGoalRead)
def update_member_goal(
    goal_id: UUID,
    payload: MemberGoalUpdate,
    db: Session = Depends(get_db),
    current_user: User = Depends(require_member),
) -> MemberGoalRead:
    member = _get_current_member(db, current_user, lock=True)
    goals = [item for item in _as_list(_as_dict(member.extra_data).get("fitness_goals")) if isinstance(item, dict)]
    updated: dict[str, Any] | None = None
    values = payload.model_dump(exclude_unset=True)
    for goal in goals:
        if str(goal.get("goal_uuid")) == str(goal_id):
            goal.update(values)
            if values.get("status") == "completed" and not goal.get("completed_at"):
                goal["completed_at"] = _now().isoformat()
            updated = goal
            break
    if updated is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Goal was not found.")
    _set_member_extra(member, "fitness_goals", goals[:100])
    member.extra_data = snapshot_today(record_calorie_target(_as_dict(member.extra_data), _now()), _now())
    member.updated_by = current_user.id
    db.commit()
    db.refresh(member)
    return _goal_response(updated)


@router.get("/rewards", response_model=list[MemberRewardRead])
def get_member_rewards(
    db: Session = Depends(get_db),
    current_user: User = Depends(require_member),
) -> list[MemberRewardRead]:
    member = _get_current_member(db, current_user)
    gym = _get_gym(db, current_user)
    member_rewards = [item for item in _as_list(_as_dict(member.extra_data).get("rewards")) if isinstance(item, dict)]
    gym_rewards = [item for item in _as_list(_as_dict(gym.settings).get("rewards")) if isinstance(item, dict)]
    rewards = member_rewards + gym_rewards
    if not rewards:
        rewards = [
            {"title": "30-day attendance challenge", "description": "Complete consistent check-ins.", "points": 0, "status": "available", "challenge_type": "attendance"},
            {"title": "Strength challenge", "description": "Log workout milestones.", "points": 0, "status": "available", "challenge_type": "strength"},
        ]
    return [_reward_response(item) for item in rewards]


@router.get("/gamification", response_model=MemberGamificationSummary)
def get_member_gamification(
    db: Session = Depends(get_db),
    current_user: User = Depends(require_member),
) -> MemberGamificationSummary:
    member = _get_current_member(db, current_user)
    gym = _get_gym(db, current_user)
    gym_name = gym.name or "ZD Fitness"

    attendance_records = _get_attendance_records(db, member)
    unique_dates = sorted(
        list({rec.check_in_at.strftime("%Y-%m-%d") for rec in attendance_records if rec.check_in_at}),
        reverse=True,
    )
    total_attendance_days = len(unique_dates)

    streak_days = 0
    if unique_dates:
        streak_days = 1
        for i in range(len(unique_dates) - 1):
            d1 = date.fromisoformat(unique_dates[i])
            d2 = date.fromisoformat(unique_dates[i + 1])
            if (d1 - d2).days == 1:
                streak_days += 1
            else:
                break

    workout_plans = _get_workout_plans(db, member)
    completed_workouts = 0
    for wp in workout_plans:
        extra = _as_dict(getattr(wp, "extra_data", None))
        count = int(extra.get("completed_workouts") or 0)
        status_count = 1 if getattr(wp, "completion_status", None) == "completed" else 0
        completed_workouts += max(count, status_count)
    logged_workout_completions = sum(
        1
        for item in _as_list(_as_dict(member.extra_data).get("workout_completions"))
        if isinstance(item, dict) and str(item.get("status") or "completed").lower() == "completed"
    )
    completed_workouts = max(completed_workouts, logged_workout_completions)

    activity_days = [item for item in _as_list(_as_dict(member.extra_data).get("activity_history")) if isinstance(item, dict)]
    total_calories = sum(int(item.get("calories_completed") or 0) for item in activity_days)

    early_morning_sessions = sum(1 for rec in attendance_records if rec.check_in_at and rec.check_in_at.hour < 8)

    meal_plans = _get_meal_plans(db, member)
    completed_meal_plans = sum(1 for mp in meal_plans if mp.completion_status == "completed")

    badges = [
        MemberBadgeRead(
            id="badge-1",
            title="30-Day Star",
            category="Attendance",
            is_locked=total_attendance_days < 30,
            theme_color="#EAB308",
            icon_name="star",
            description="Checked in consistently for 30 consecutive days at the gym.",
        ),
        MemberBadgeRead(
            id="badge-2",
            title="Iron Lifter",
            category="Strength",
            is_locked=completed_workouts < 12,
            theme_color="#A855F7",
            icon_name="barbell",
            description="Completed 12 heavy hypertrophy & strength lifting routines.",
        ),
        MemberBadgeRead(
            id="badge-3",
            title="Cardio Master",
            category="Calories",
            is_locked=total_calories < 10000,
            theme_color="#FA114F",
            icon_name="flame",
            description="Burned over 10,000 active calories across high intensity sessions.",
        ),
        MemberBadgeRead(
            id="badge-4",
            title="Early Bird",
            category="Time (06:00 AM)",
            is_locked=early_morning_sessions < 10,
            theme_color="#10B981",
            icon_name="sunny",
            description="Logged 10 early morning workouts before 08:00 AM.",
        ),
        MemberBadgeRead(
            id="badge-5",
            title="Hydration Hero",
            category="Wellness (3.0L)",
            is_locked=completed_meal_plans < 14,
            theme_color="#0284C7",
            icon_name="water",
            description="Consistently logged daily recovery and hydration goals for 2 weeks.",
        ),
        MemberBadgeRead(
            id="badge-6",
            title="Perfect Month",
            category="Elite Consistency",
            is_locked=(total_attendance_days < 25 or completed_workouts < 12),
            theme_color="#F59E0B",
            icon_name="trophy",
            description="Closed all daily rings and attended all scheduled classes this month.",
        ),
    ]

    unlocked_count = sum(1 for b in badges if not b.is_locked)

    att_done = total_attendance_days >= 30
    att_tag = "COMPLETED" if att_done else ("IN_PROGRESS" if total_attendance_days > 0 else "AVAILABLE")

    str_done = completed_workouts >= 12
    str_tag = "COMPLETED" if str_done else ("IN_PROGRESS" if completed_workouts > 0 else "AVAILABLE")

    trainer = db.scalar(select(Trainer).where(Trainer.id == member.trainer_id)) if member.trainer_id else None
    coach_name = f"Coach {trainer.first_name}" if trainer else "Coach Rohit"

    challenges = [
        MemberChallengeRead(
            id="ch-attendance",
            title="30-day attendance challenge",
            badge_tag=att_tag,
            description=f"Complete consistent check-ins at {gym_name}.",
            progress_label="Days Logged",
            current_progress=min(total_attendance_days, 30),
            total_progress=30,
            unit="Days",
            reward_points=300,
            icon_name="calendar-outline",
            theme_color="#F59E0B",
        ),
        MemberChallengeRead(
            id="ch-strength",
            title="Strength challenge",
            badge_tag=str_tag,
            description=f"Log strength milestones with {coach_name}.",
            progress_label="Workouts Completed",
            current_progress=min(completed_workouts, 12),
            total_progress=12,
            unit="Workouts",
            reward_points=250,
            icon_name="barbell-outline",
            theme_color="#A855F7",
        ),
        MemberChallengeRead(
            id="ch-milestone",
            title="Milestone challenge",
            badge_tag="AVAILABLE",
            description="Log personal best workout milestones.",
            progress_label="Milestones",
            current_progress=0,
            total_progress=1,
            unit="Milestones",
            reward_points=100,
            icon_name="trophy-outline",
            theme_color="#06B6D4",
        ),
    ]

    gamification_data = _as_dict(_as_dict(member.extra_data).get("gamification"))
    bonus_points = int(gamification_data.get("points") or 0)
    challenge_points = sum(c.reward_points for c in challenges if c.badge_tag == "COMPLETED")
    redemptions = [r for r in _as_list(_as_dict(member.extra_data).get("perk_redemptions")) if isinstance(r, dict)]
    spent_points = sum(int(r.get("cost_pts") or 0) for r in redemptions)
    total_points = max(0, bonus_points + challenge_points - spent_points)

    perks = [
        MemberPerkRead(
            id="perk-shake",
            title="Free Post-Workout Whey Shake",
            description=f"Redeemable at {gym_name} juice bar",
            cost_pts=150,
            is_available=True,
        ),
        MemberPerkRead(
            id="perk-bottle",
            title="PulseFit Stainless Shaker Bottle",
            description="Official gym merchandise",
            cost_pts=250,
            is_available=True,
        ),
        MemberPerkRead(
            id="perk-session",
            title=f"1-on-1 PT Session with {coach_name.replace('Coach ', '')}",
            description="60-minute personal coaching",
            cost_pts=500,
            is_available=True,
        ),
    ]

    pass_status = "Active Pass" if member.status == "active" else "Inactive Pass"

    return MemberGamificationSummary(
        points=total_points,
        streak_days=streak_days,
        pass_status=pass_status,
        unlocked_count=unlocked_count,
        total_badges_count=len(badges),
        badges=badges,
        challenges=challenges,
        perks=perks,
    )


@router.post("/perks/redeem", response_model=RedeemPerkResponse)
@router.post("/rewards/redeem", response_model=RedeemPerkResponse)
def redeem_member_perk(
    payload: RedeemPerkRequest,
    db: Session = Depends(get_db),
    current_user: User = Depends(require_member),
) -> RedeemPerkResponse:
    member = _get_current_member(db, current_user)
    gym = _get_gym(db, current_user)
    gym_name = gym.name or "ZD Fitness"
    trainer = db.scalar(select(Trainer).where(Trainer.id == member.trainer_id)) if member.trainer_id else None
    coach_name = f"Coach {trainer.first_name}" if trainer else "Coach Rohit"

    perks_catalog = {
        "perk-shake": {"title": "Free Post-Workout Whey Shake", "cost_pts": 150},
        "perk-bottle": {"title": "PulseFit Stainless Shaker Bottle", "cost_pts": 250},
        "perk-session": {"title": f"1-on-1 PT Session with {coach_name.replace('Coach ', '')}", "cost_pts": 500},
    }

    perk = perks_catalog.get(payload.perk_id)
    if not perk:
        raise HTTPException(status_code=404, detail="Perk not found in rewards catalogue.")

    attendance_records = _get_attendance_records(db, member)
    unique_dates = {rec.check_in_at.strftime("%Y-%m-%d") for rec in attendance_records if rec.check_in_at}
    att_done = len(unique_dates) >= 30

    workout_plans = _get_workout_plans(db, member)
    completed_workouts = 0
    for wp in workout_plans:
        extra = _as_dict(getattr(wp, "extra_data", None))
        count = int(extra.get("completed_workouts") or 0)
        status_count = 1 if getattr(wp, "completion_status", None) == "completed" else 0
        completed_workouts += max(count, status_count)
    logged_workout_completions = sum(
        1
        for item in _as_list(_as_dict(member.extra_data).get("workout_completions"))
        if isinstance(item, dict) and str(item.get("status") or "completed").lower() == "completed"
    )
    completed_workouts = max(completed_workouts, logged_workout_completions)
    str_done = completed_workouts >= 12

    gamification_data = _as_dict(_as_dict(member.extra_data).get("gamification"))
    bonus_points = int(gamification_data.get("points") or 0)
    challenge_points = (300 if att_done else 0) + (250 if str_done else 0)
    redemptions = [r for r in _as_list(_as_dict(member.extra_data).get("perk_redemptions")) if isinstance(r, dict)]
    spent_points = sum(int(r.get("cost_pts") or 0) for r in redemptions)
    available_points = max(0, bonus_points + challenge_points - spent_points)

    if available_points < perk["cost_pts"]:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=f"Insufficient points ({available_points} PTS available, {perk['cost_pts']} PTS required).",
        )

    redemption_record = {
        "redemption_id": str(uuid4()),
        "perk_id": payload.perk_id,
        "title": perk["title"],
        "cost_pts": perk["cost_pts"],
        "redeemed_at": _now().isoformat(),
        "status": "active",
    }
    redemptions.insert(0, redemption_record)
    _set_member_extra(member, "perk_redemptions", redemptions[:100])
    member.updated_by = current_user.id
    db.commit()
    db.refresh(member)

    return RedeemPerkResponse(
        success=True,
        message=f"Successfully redeemed {perk['title']}!",
        remaining_points=available_points - perk["cost_pts"],
        redemption_id=redemption_record["redemption_id"],
    )


@router.post("/support-tickets", response_model=SupportTicketRead, status_code=201)
@router.post("/support-ticket", response_model=SupportTicketRead, status_code=201, deprecated=True)
def create_member_support_ticket(
    payload: SupportTicketCreate,
    db: Session = Depends(get_db),
    current_user: User = Depends(require_member),
) -> SupportTicketRead:
    member = _get_current_member(db, current_user)
    gym = _get_gym(db, current_user)
    tickets = [item for item in _as_list(_as_dict(member.extra_data).get("support_tickets")) if isinstance(item, dict)]
    raw = {
        "ticket_uuid": str(uuid4()),
        "gym_uuid": str(gym.id),
        "gym_name": gym.name,
        "member_uuid": str(member.id),
        "member_name": member.member_name,
        "status": "open",
        "created_at": _now().isoformat(),
        **payload.model_dump(),
    }
    tickets.insert(0, raw)
    _set_member_extra(member, "support_tickets", tickets[:100])
    member.updated_by = current_user.id
    db.commit()
    db.refresh(member)
    return SupportTicketRead(
        ticket_uuid=UUID(raw["ticket_uuid"]),
        gym_uuid=gym.id,
        gym_name=gym.name,
        member_uuid=member.id,
        member_name=member.member_name,
        category=raw["category"],
        subject=raw["subject"],
        message=raw["message"],
        status=raw["status"],
        created_at=datetime.fromisoformat(raw["created_at"]),
    )


@router.get("/activity", response_model=MemberActivityHistory)
def get_member_activity(
    utc_offset_minutes: int = Query(default=0, ge=-720, le=840),
    limit: int = Query(default=30, ge=1, le=100),
    offset: int = Query(default=0, ge=0),
    db: Session = Depends(get_db),
    current_user: User = Depends(require_member),
) -> MemberActivityHistory:
    member = _get_current_member(db, current_user)
    extra = _as_dict(member.extra_data)
    today = _now().astimezone(timezone(timedelta(minutes=utc_offset_minutes))).date()
    days = set(_as_dict(extra.get("daily_activity")).keys())
    days.add(today.isoformat())
    ordered = sorted(days, reverse=True)
    weekly, monthly, streaks = compute_activity_aggregates(extra, utc_offset_minutes, today)
    return MemberActivityHistory(
        today=activity_day(extra, today, utc_offset_minutes, today),
        items=[activity_day(extra, date.fromisoformat(key), utc_offset_minutes, today) for key in ordered[offset:offset + limit]],
        total=len(ordered),
        goals=get_activity_goal_settings(extra),
        weekly_summary=weekly,
        monthly_summary=monthly,
        streaks=streaks,
    )


@router.put("/activity", response_model=MemberActivityDay)
def sync_member_activity(
    payload: MemberActivitySync,
    db: Session = Depends(get_db),
    current_user: User = Depends(require_member),
) -> MemberActivityDay:
    member = _get_current_member(db, current_user)
    # Refresh under a row lock so simultaneous devices do not overwrite a day.
    member = db.scalar(_member_base_statement(current_user).with_for_update().execution_options(populate_existing=True))
    if member is None:
        raise HTTPException(status_code=404, detail="Member was not found.")
    now = _now()
    today = now.astimezone(timezone(timedelta(minutes=payload.utc_offset_minutes))).date()
    if payload.activity_date > today:
        raise HTTPException(status_code=422, detail="Future activity cannot be recorded.")
    updated_extra, result = merge_activity(_as_dict(member.extra_data), payload, now)
    if payload.activity_date == today:
        updated_extra, achieved = check_goal_achievement_notifications(updated_extra, result)
        for category, title, body in achieved:
            db.add(
                Notification(
                    gym_id=member.gym_id,
                    user_id=current_user.id,
                    title=title,
                    body=body,
                    channel="in_app",
                    payload={
                        "category": category,
                        "activity_date": today.isoformat(),
                        "route": "MemberHome",
                    },
                    created_by=current_user.id,
                    updated_by=current_user.id,
                )
            )
    member.extra_data = updated_extra
    member.updated_by = current_user.id
    db.commit()
    return result


@router.get("/activity/goals", response_model=ActivityGoalSettings)
def get_member_activity_goals(
    db: Session = Depends(get_db),
    current_user: User = Depends(require_member),
) -> ActivityGoalSettings:
    member = _get_current_member(db, current_user)
    return get_activity_goal_settings(_as_dict(member.extra_data))


@router.put("/activity/goals", response_model=ActivityGoalSettings)
def update_member_activity_goals(
    payload: ActivityGoalSettingsUpdate,
    db: Session = Depends(get_db),
    current_user: User = Depends(require_member),
) -> ActivityGoalSettings:
    member = _get_current_member(db, current_user, lock=True)
    updated_extra, goals = update_activity_goal_settings(_as_dict(member.extra_data), payload, _now())
    member.extra_data = updated_extra
    member.updated_by = current_user.id
    db.commit()
    return goals


@router.get("/health-settings", response_model=MemberHealthSettings)
def get_health_settings(
    db: Session = Depends(get_db),
    current_user: User = Depends(require_member),
) -> MemberHealthSettings:
    member = _get_current_member(db, current_user)
    return get_member_health_settings(_as_dict(member.extra_data))


@router.put("/health-settings", response_model=MemberHealthSettings)
def put_health_settings(
    payload: MemberHealthSettingsUpdate,
    db: Session = Depends(get_db),
    current_user: User = Depends(require_member),
) -> MemberHealthSettings:
    member = _get_current_member(db, current_user, lock=True)
    updated_extra, settings = update_member_health_settings(_as_dict(member.extra_data), payload, _now())
    member.extra_data = updated_extra
    member.updated_by = current_user.id
    db.commit()
    return settings


@router.delete("/activity/sources/{source_id}", response_model=MemberHealthSettings)
def delete_activity_source(
    source_id: str,
    db: Session = Depends(get_db),
    current_user: User = Depends(require_member),
) -> MemberHealthSettings:
    if source_id not in {"health_kit", "health_connect", "device_pedometer", "gps_location"}:
        raise HTTPException(status_code=422, detail="Unsupported fitness data source.")
    member = _get_current_member(db, current_user, lock=True)
    updated_extra, settings = disconnect_activity_source(_as_dict(member.extra_data), source_id, _now())
    member.extra_data = updated_extra
    member.updated_by = current_user.id
    db.commit()
    return settings


@router.delete("/activity/history")
def delete_member_activity_history(
    db: Session = Depends(get_db),
    current_user: User = Depends(require_member),
) -> dict[str, Any]:
    member = _get_current_member(db, current_user, lock=True)
    updated_extra, deleted_days = clear_activity_history(_as_dict(member.extra_data))
    member.extra_data = updated_extra
    member.updated_by = current_user.id
    db.commit()
    return {"status": "deleted", "deleted_days": deleted_days}
