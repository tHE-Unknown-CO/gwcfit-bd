"""Daily membership plan expiry notifications for members (7 days remaining down to expiry day)."""
from __future__ import annotations

import logging
from datetime import UTC, date, datetime, timedelta
from typing import Any
from uuid import NAMESPACE_URL, UUID, uuid5
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from sqlalchemy import exists, or_, select, text
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.orm import Session

from app.models.billing import Payment
from app.models.gym import Gym
from app.models.member import Member
from app.models.notification import Notification, NotificationPreference
from app.models.plans import MembershipPlan
from app.models.user import User
from app.services.member_activity import get_member_health_settings

logger = logging.getLogger(__name__)

MEMBERSHIP_EXPIRY_WINDOW_DAYS = 7
MEMBERSHIP_EXPIRY_CATEGORY = "membership_expiry"
INACTIVE_MEMBER_STATUSES = frozenset({"cancelled", "canceled", "suspended", "inactive"})


def _as_dict(value: Any) -> dict[str, Any]:
    return value if isinstance(value, dict) else {}


def gym_local_today(gym: Gym | None = None, now: datetime | None = None) -> date:
    """Resolve current calendar date in the gym's timezone (falling back to UTC)."""
    current = now or datetime.now(UTC)
    if current.tzinfo is None:
        current = current.replace(tzinfo=UTC)
    tz_name = getattr(gym, "timezone", None) if gym is not None else None
    if isinstance(tz_name, str) and tz_name.strip():
        try:
            return current.astimezone(ZoneInfo(tz_name.strip())).date()
        except (ZoneInfoNotFoundError, ValueError, TypeError):
            pass
    return current.astimezone(UTC).date()


def days_remaining_inclusive(expiry_date: date | None, today: date) -> int:
    """Inclusive remaining days matching MemberMembershipRead (expiry day == 1, day after == 0)."""
    if expiry_date is None:
        return 0
    return max((expiry_date - today).days + 1, 0)


def paid_membership_period(payment: Payment, member: Member) -> tuple[date | None, date | None]:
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


def resolve_member_membership_period(
    db: Session | None,
    member: Member,
    payments: list[Payment] | None = None,
) -> tuple[MembershipPlan | None, str | None, date | None, date | None]:
    """
    Resolve effective (plan, plan_name, start_date, expiry_date) for a member.
    Prefers explicit member dates, falling back to latest confirmed paid payment.
    """
    plan = getattr(member, "membership_plan", None)
    if plan is not None and getattr(plan, "gym_id", None) != member.gym_id:
        plan = None

    if member.membership_ends_at is not None:
        plan_name = (
            plan.name
            if plan is not None
            else getattr(member, "membership_plan_name", None)
        )
        return plan, plan_name, member.membership_starts_at, member.membership_ends_at

    resolved_payments = payments
    if resolved_payments is None and db is not None and hasattr(db, "scalars"):
        resolved_payments = list(
            db.scalars(
                select(Payment)
                .where(
                    Payment.gym_id == member.gym_id,
                    Payment.member_id == member.id,
                    Payment.is_active.is_(True),
                    Payment.status == "paid",
                )
                .order_by(Payment.paid_at.desc().nullslast(), Payment.created_at.desc())
                .limit(10)
            ).all()
        )

    latest_paid = next(
        (
            payment
            for payment in (resolved_payments or [])
            if str(payment.status) == "paid" and payment.membership_plan_id
        ),
        None,
    )
    if latest_paid is not None:
        fallback_start, fallback_end = paid_membership_period(latest_paid, member)
        if fallback_end is not None:
            candidate = getattr(latest_paid, "membership_plan", None)
            if candidate is not None and getattr(candidate, "gym_id", None) == member.gym_id:
                plan = candidate
            elif plan is None and db is not None and hasattr(db, "get") and latest_paid.membership_plan_id:
                fetched = db.get(MembershipPlan, latest_paid.membership_plan_id)
                if fetched is not None and getattr(fetched, "gym_id", None) == member.gym_id:
                    plan = fetched
            plan_name = (
                plan.name
                if plan is not None
                else _as_dict(latest_paid.extra_data).get("plan_name")
                or getattr(latest_paid, "membership_plan_name", None)
                or getattr(member, "membership_plan_name", None)
            )
            return plan, plan_name, fallback_start, fallback_end

    plan_name = (
        plan.name
        if plan is not None
        else getattr(member, "membership_plan_name", None)
    )
    return plan, plan_name, member.membership_starts_at, member.membership_ends_at


def membership_expiry_notification_id(
    user_id: UUID,
    member_id: UUID,
    expiry_date: date,
    reminder_date: date,
) -> UUID:
    """Deterministic per-day UUID5 ensuring at most 1 expiry notification per calendar day."""
    key = f"membership-expiry:{member_id}:{expiry_date.isoformat()}:{reminder_date.isoformat()}"
    return uuid5(NAMESPACE_URL, f"pulsefit:notification:{user_id}:{key}")


def build_membership_expiry_copy(
    *,
    plan_name: str | None,
    expiry_date: date,
    days_remaining: int,
    gym_name: str | None = None,
) -> tuple[str, str]:
    """Build user-facing title and body for daily 7-day countdown reminders."""
    resolved_plan = (plan_name or "Membership Plan").strip()
    formatted_date = expiry_date.strftime("%b %d, %Y").replace(" 0", " ")
    gym_prefix = f" at {gym_name.strip()}" if isinstance(gym_name, str) and gym_name.strip() else ""

    if days_remaining <= 1:
        title = "Membership Expires Today"
        body = (
            f"Your {resolved_plan}{gym_prefix} expires today ({formatted_date}). "
            "Renew now to continue uninterrupted gym access."
        )
    else:
        day_word = "day" if days_remaining == 1 else "days"
        title = f"Membership Expiring in {days_remaining} Days"
        body = (
            f"Your {resolved_plan}{gym_prefix} expires in {days_remaining} {day_word} "
            f"on {formatted_date}. Renew now to avoid access interruption."
        )
    return title[:180], body[:1200]


def _member_allows_expiry_reminders(db: Session, member: Member) -> tuple[bool, bool]:
    """Return (in_app_enabled, push_enabled) respecting member health settings and NotificationPreference."""
    prefs = get_member_health_settings(_as_dict(member.extra_data)).notification_preferences
    if not prefs.membership_expiry:
        return False, False

    in_app_enabled = True
    push_enabled = True
    if hasattr(db, "scalars") and member.user_id is not None:
        rows = list(
            db.scalars(
                select(NotificationPreference).where(
                    NotificationPreference.user_id == member.user_id,
                    NotificationPreference.category == MEMBERSHIP_EXPIRY_CATEGORY,
                )
            ).all()
        )
        for pref in rows:
            if pref.channel == "in_app":
                in_app_enabled = bool(pref.enabled)
            elif pref.channel == "push":
                push_enabled = bool(pref.enabled)
    return in_app_enabled, push_enabled


def _notify_realtime_listener(db: Session, user_id: UUID) -> None:
    """Wake WebSocket / push workers in PostgreSQL (safely skipped on mock/non-PG sessions)."""
    bind = getattr(db, "bind", None)
    dialect_name = getattr(getattr(bind, "dialect", None), "name", None)
    if dialect_name != "postgresql":
        return
    try:
        db.execute(
            text("SELECT pg_notify('pulsefit_notifications', :user_id)"),
            {"user_id": str(user_id)},
        )
    except Exception:
        logger.debug("pg_notify skipped for membership expiry reminder", exc_info=False)


def sync_member_expiry_notification_for_member(
    db: Session,
    member: Member,
    *,
    gym: Gym | None = None,
    payments: list[Payment] | None = None,
    now: datetime | None = None,
    commit: bool = True,
) -> bool:
    """
    Create today's daily membership expiry reminder for a single member if within the
    1..7 day remaining window. Returns True when a new notification row was inserted.
    """
    if not getattr(member, "is_active", True):
        return False
    if getattr(member, "user_id", None) is None or getattr(member, "gym_id", None) is None:
        return False
    if str(getattr(member, "status", "active")).lower() in INACTIVE_MEMBER_STATUSES:
        return False
    if not hasattr(db, "execute"):
        return False

    if gym is None and hasattr(db, "get"):
        gym = db.get(Gym, member.gym_id)
    if gym is not None and not getattr(gym, "is_active", True):
        return False

    _, plan_name, _, expiry_date = resolve_member_membership_period(db, member, payments=payments)
    if expiry_date is None:
        return False

    today = gym_local_today(gym, now)
    days_left = days_remaining_inclusive(expiry_date, today)
    if days_left <= 0 or days_left > MEMBERSHIP_EXPIRY_WINDOW_DAYS:
        return False

    in_app_enabled, push_enabled = _member_allows_expiry_reminders(db, member)
    if not in_app_enabled:
        return False

    gym_name = getattr(gym, "name", None) or getattr(member, "gym_name", None)
    title, body = build_membership_expiry_copy(
        plan_name=plan_name,
        expiry_date=expiry_date,
        days_remaining=days_left,
        gym_name=gym_name,
    )
    notif_id = membership_expiry_notification_id(member.user_id, member.id, expiry_date, today)
    payload = {
        "type": MEMBERSHIP_EXPIRY_CATEGORY,
        "category": MEMBERSHIP_EXPIRY_CATEGORY,
        "route": "MemberMembership",
        "resource_id": str(member.id),
        "membership_plan_name": plan_name or "Membership Plan",
        "expiry_date": expiry_date.isoformat(),
        "days_remaining": days_left,
        "reminder_date": today.isoformat(),
        "important": True,
        "push_pending": push_enabled,
    }

    stmt = (
        insert(Notification)
        .values(
            id=notif_id,
            gym_id=member.gym_id,
            user_id=member.user_id,
            title=title,
            body=body,
            channel="in_app",
            payload=payload,
            is_active=True,
        )
        .on_conflict_do_nothing(index_elements=[Notification.id])
        .returning(Notification.id)
    )
    result = db.execute(stmt)
    inserted_id = result.scalar_one_or_none() if result is not None and hasattr(result, "scalar_one_or_none") else None
    inserted = inserted_id is not None

    if inserted:
        _notify_realtime_listener(db, member.user_id)
    if commit and hasattr(db, "commit"):
        db.commit()
    return inserted


def sync_all_member_expiry_notifications(
    db: Session,
    *,
    now: datetime | None = None,
    gym_id: UUID | None = None,
) -> int:
    """
    Scan active members across gyms (or one gym) and emit today's daily expiry
    notification for every member with 1..7 days remaining.
    """
    current = now or datetime.now(UTC)
    if current.tzinfo is None:
        current = current.replace(tzinfo=UTC)

    # Broad UTC date bounds (+/- 1 day for all global timezones) so DB index filters efficiently
    utc_today = current.astimezone(UTC).date()
    earliest_end = utc_today - timedelta(days=1)
    latest_end = utc_today + timedelta(days=MEMBERSHIP_EXPIRY_WINDOW_DAYS + 1)

    has_paid_payment = exists(
        select(1).where(
            Payment.member_id == Member.id,
            Payment.gym_id == Member.gym_id,
            Payment.is_active.is_(True),
            Payment.status == "paid",
        )
    )
    stmt = (
        select(Member, Gym)
        .join(Gym, Gym.id == Member.gym_id)
        .join(User, User.id == Member.user_id)
        .where(
            Member.is_active.is_(True),
            Member.user_id.is_not(None),
            or_(
                (Member.membership_ends_at >= earliest_end)
                & (Member.membership_ends_at <= latest_end),
                Member.membership_ends_at.is_(None) & has_paid_payment,
            ),
            Gym.is_active.is_(True),
            User.is_active.is_(True),
            User.gym_id == Member.gym_id,
        )
    )
    if gym_id is not None:
        stmt = stmt.where(Member.gym_id == gym_id)

    rows = list(db.execute(stmt).all())
    created_count = 0
    for member, gym in rows:
        if sync_member_expiry_notification_for_member(
            db,
            member,
            gym=gym,
            now=current,
            commit=False,
        ):
            created_count += 1

    if hasattr(db, "commit"):
        db.commit()
    return created_count
