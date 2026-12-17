from datetime import UTC, datetime

from fastapi import HTTPException
from sqlalchemy import select

from app.models.billing import Subscription
from app.models.enums import GymStatus, RoleName
from app.models.existing_member_claim import ExistingMemberClaim
from app.models.gym import Gym
from app.models.member import Member
from app.services.membership_expiry_notifications import (
    gym_local_today,
    resolve_member_membership_period,
)

PLAN_RESTRICTION_MEMBER_EXPIRED = "member_plan_expired"
PLAN_RESTRICTION_MEMBER_PENDING_APPROVAL = "member_pending_approval"
PLAN_RESTRICTION_GYM_EXPIRED = "gym_plan_expired"
PLAN_RESTRICTION_GYM_UNPAID = "gym_plan_unpaid"

_PENDING_MEMBER_STATUSES = frozenset({"pending_payment", "pending_approval", "pending"})


def _to_utc(value: datetime | str | None) -> datetime | None:
    if value is None:
        return None
    if isinstance(value, str):
        raw = value.strip()
        if not raw:
            return None
        try:
            value = datetime.fromisoformat(raw)
        except ValueError:
            return None
    if value.tzinfo is None:
        return value.replace(tzinfo=UTC)
    return value.astimezone(UTC)


def is_subscription_expired_snapshot(
    settings: dict | None,
    subscription_status: str | None,
    current_period_ends_at: datetime | str | None,
    now: datetime | None = None,
) -> tuple[bool, str | None]:
    """Return `(is_expired, suspension_reason)` for a gym's subscription and grace window."""
    current_time = _to_utc(now) if now is not None else datetime.now(UTC)
    gym_settings = settings or {}

    grace_end = _to_utc(gym_settings.get("payment_grace_ends_at"))
    if grace_end is not None:
        if grace_end > current_time:
            return False, None
        return True, "platform_unpaid"

    if subscription_status in {"expired", "cancelled"}:
        return True, "platform_expired"
    if subscription_status == "past_due":
        return True, "platform_unpaid"

    period_end = _to_utc(current_period_ends_at)
    if period_end is not None and period_end <= current_time:
        return True, "platform_expired"

    return False, None


def platform_expired(db, gym) -> bool:
    settings = getattr(gym, "settings", None) or {}
    grace_end = _to_utc(settings.get("payment_grace_ends_at"))
    if grace_end is not None:
        if grace_end > datetime.now(UTC):
            return False
        if getattr(gym, "is_active", False) and getattr(gym, "status", None) == GymStatus.ACTIVE.value:
            gym.status = GymStatus.SUSPENDED.value
            gym.settings = {**settings, "suspension_reason": "platform_unpaid"}
            db.commit()
        return True

    subscription = db.scalar(select(Subscription).where(Subscription.gym_id == gym.id))
    if subscription is None:
        return False

    expired, reason = is_subscription_expired_snapshot(
        settings=None,
        subscription_status=getattr(subscription, "status", None),
        current_period_ends_at=getattr(subscription, "current_period_ends_at", None),
    )
    if expired and getattr(gym, "is_active", False) and getattr(gym, "status", None) == GymStatus.ACTIVE.value:
        gym.status = GymStatus.SUSPENDED.value
        gym.settings = {**settings, "suspension_reason": reason or "platform_expired"}
        db.commit()
    return expired


def public_gym_unavailable_message(gym) -> str | None:
    """Return a clear public-facing error message when a gym live site is offline, else None."""
    if not getattr(gym, "is_active", False) or getattr(gym, "status", None) == GymStatus.DELETED.value:
        return (
            "This gym's live website is currently unavailable because the gym account has been deactivated. "
            "Please explore other active gyms on PulseFit."
        )
    if getattr(gym, "status", None) != GymStatus.ACTIVE.value:
        reason = (getattr(gym, "settings", None) or {}).get("suspension_reason")
        if reason == "platform_unpaid":
            return (
                "This gym's live website is temporarily offline because its PulseFit platform subscription payment is overdue. "
                "The gym owner must clear the balance with PulseFit to restore public access."
            )
        if reason == "platform_expired":
            return (
                "This gym's live website is temporarily offline because its PulseFit platform plan has expired. "
                "The gym owner must renew the subscription to bring this website back online."
            )
        return (
            "This gym's live website has been temporarily suspended by PulseFit administration. "
            "Please check back later or contact the gym directly."
        )
    return None


def require_public_gym_site_available(db, gym_id) -> Gym:
    """Block public gym live site & inquiry access when a gym is suspended, deactivated, or its plan expired."""
    gym = db.scalar(select(Gym).where(Gym.id == gym_id))
    if gym is None:
        raise HTTPException(404, "Gym was not found.")

    unavailable_message = public_gym_unavailable_message(gym)
    if unavailable_message is not None:
        raise HTTPException(403, unavailable_message)

    if platform_expired(db, gym):
        reason = (getattr(gym, "settings", None) or {}).get("suspension_reason")
        if reason == "platform_unpaid":
            raise HTTPException(
                403,
                "This gym's live website is temporarily offline because its PulseFit platform subscription payment is overdue. "
                "The gym owner must clear the balance with PulseFit to restore public access.",
            )
        raise HTTPException(
            403,
            "This gym's live website is temporarily offline because its PulseFit platform plan has expired. "
            "The gym owner must renew the subscription to bring this website back online.",
        )

    return gym


def _get_gym_for_user(db, gym_id):
    if db is None or gym_id is None:
        return None
    gym = None
    if hasattr(db, "get"):
        gym = db.get(Gym, gym_id)
    if gym is None and hasattr(db, "scalar"):
        gym = db.scalar(select(Gym).where(Gym.id == gym_id))
    if gym is not None and not hasattr(gym, "status"):
        return None
    return gym


def _get_member_for_user(db, user):
    if db is None or getattr(user, "id", None) is None or getattr(user, "gym_id", None) is None:
        return None
    if not hasattr(db, "scalar"):
        return None
    member = db.scalar(
        select(Member).where(
            Member.user_id == user.id,
            Member.gym_id == user.gym_id,
            Member.is_active.is_(True),
        )
    )
    if member is not None and not hasattr(member, "membership_ends_at"):
        return None
    return member


def _has_pending_member_claim(db, user) -> bool:
    if db is None or getattr(user, "id", None) is None or getattr(user, "gym_id", None) is None:
        return False
    if not hasattr(db, "scalar"):
        return False
    try:
        claim_id = db.scalar(
            select(ExistingMemberClaim.id).where(
                ExistingMemberClaim.user_id == user.id,
                ExistingMemberClaim.gym_id == user.gym_id,
                ExistingMemberClaim.is_active.is_(True),
                ExistingMemberClaim.status.in_(("pending_review", "clarification_requested", "rejected")),
            )
        )
        return claim_id is not None
    except Exception:
        return False


def is_member_pending_approval(db, user, member) -> bool:
    if member is not None:
        return str(getattr(member, "status", "")).strip().lower() in _PENDING_MEMBER_STATUSES
    return _has_pending_member_claim(db, user)


def get_member_plan_expiry_state(db, member, *, gym=None, now: datetime | None = None) -> tuple[bool, str | None]:
    """Return `(is_expired, expiry_date_iso)` for a gym member using gym local calendar day."""
    if member is None:
        return False, None
    if gym is None and db is not None:
        gym = _get_gym_for_user(db, getattr(member, "gym_id", None))
    _, _, _, expiry_date = resolve_member_membership_period(db, member)
    expiry_iso = expiry_date.isoformat() if expiry_date is not None else None
    today = gym_local_today(gym, now)
    if expiry_date is not None:
        return expiry_date < today, expiry_iso
    if str(getattr(member, "status", "")).lower() == "expired":
        return True, None
    return False, None


def get_gym_owner_plan_restriction(db, user) -> tuple[str | None, str | None]:
    """
    Return `(restriction_reason, expiry_iso)` when a gym owner's gym is restricted ONLY
    because its platform plan expired or payment is overdue. Returns `(None, None)` otherwise.
    """
    if getattr(user, "role", None) != RoleName.GYM_OWNER.value or getattr(user, "gym_id", None) is None:
        return None, None
    gym = _get_gym_for_user(db, user.gym_id)
    if gym is None or not getattr(gym, "is_active", False) or getattr(gym, "status", None) == GymStatus.DELETED.value:
        return None, None

    settings = getattr(gym, "settings", None) or {}
    suspension_reason = settings.get("suspension_reason")
    subscription = db.scalar(select(Subscription).where(Subscription.gym_id == gym.id)) if hasattr(db, "scalar") else None
    period_end = getattr(subscription, "current_period_ends_at", None) if subscription is not None else None
    expiry_iso = period_end.date().isoformat() if isinstance(period_end, datetime) else (
        str(period_end)[:10] if period_end else None
    )

    if getattr(gym, "status", None) == GymStatus.SUSPENDED.value:
        if suspension_reason == "platform_unpaid":
            return PLAN_RESTRICTION_GYM_UNPAID, expiry_iso
        if suspension_reason == "platform_expired":
            return PLAN_RESTRICTION_GYM_EXPIRED, expiry_iso
        # Manual admin suspension is never downgraded to a self-service plan expiry lock.
        return None, None

    if platform_expired(db, gym):
        updated_reason = (getattr(gym, "settings", None) or {}).get("suspension_reason")
        if updated_reason == "platform_unpaid":
            return PLAN_RESTRICTION_GYM_UNPAID, expiry_iso
        return PLAN_RESTRICTION_GYM_EXPIRED, expiry_iso

    return None, None


def get_user_plan_restriction(db, user) -> tuple[str | None, str | None]:
    """Return `(restriction_reason, plan_expiry_date_iso)` for the authenticated user."""
    if db is None or user is None:
        return None, None
    role = getattr(user, "role", None)
    if role == RoleName.SUPER_ADMIN.value or getattr(user, "gym_id", None) is None:
        return None, None
    if role == RoleName.GYM_OWNER.value:
        return get_gym_owner_plan_restriction(db, user)
    if role == RoleName.MEMBER.value:
        member = _get_member_for_user(db, user)
        if is_member_pending_approval(db, user, member):
            return PLAN_RESTRICTION_MEMBER_PENDING_APPROVAL, None
        if member is None:
            return None, None
        gym = _get_gym_for_user(db, user.gym_id)
        is_expired, expiry_iso = get_member_plan_expiry_state(db, member, gym=gym)
        if is_expired:
            return PLAN_RESTRICTION_MEMBER_EXPIRED, expiry_iso
        return None, expiry_iso
    return None, None


def require_active_member_membership(db, user) -> None:
    """Block operational member endpoints while the member's account is pending approval or expired."""
    if getattr(user, "role", None) != RoleName.MEMBER.value or getattr(user, "gym_id", None) is None:
        return
    member = _get_member_for_user(db, user)
    if is_member_pending_approval(db, user, member):
        raise HTTPException(
            status_code=403,
            detail=(
                "Your member account is awaiting payment verification and approval by your gym owner or reception. "
                "All other features will unlock automatically once your membership is activated."
            ),
            headers={"X-Plan-Restriction": PLAN_RESTRICTION_MEMBER_PENDING_APPROVAL},
        )
    if member is None:
        return
    gym = _get_gym_for_user(db, user.gym_id)
    is_expired, _ = get_member_plan_expiry_state(db, member, gym=gym)
    if is_expired:
        raise HTTPException(
            status_code=403,
            detail=(
                "Your gym membership plan has expired. Only the Membership Activation "
                "page is available until you renew or reactivate your plan."
            ),
            headers={"X-Plan-Restriction": PLAN_RESTRICTION_MEMBER_EXPIRED},
        )


def require_active_gym_or_expired_owner_plan(db, user) -> str | None:
    """
    Allow an expired/unpaid gym_owner through for auth & plan-activation routes ONLY.
    Manually suspended or deleted gyms and all non-owner staff are still strictly blocked.
    Returns the restriction reason if restricted, else None.
    """
    if getattr(user, "role", None) == RoleName.SUPER_ADMIN.value or getattr(user, "gym_id", None) is None:
        return None
    if getattr(user, "role", None) == RoleName.GYM_OWNER.value:
        restriction, _ = get_gym_owner_plan_restriction(db, user)
        if restriction is not None:
            return restriction
    require_active_gym(db, user)
    return None


def require_active_gym(db, user):
    if user.role == RoleName.SUPER_ADMIN.value or user.gym_id is None:
        return
    if hasattr(db, "get"):
        gym = db.get(Gym, user.gym_id)
    else:
        gym = db.scalar(select(Gym).where(Gym.id == user.gym_id))
    if gym and (getattr(gym, "settings", None) or {}).get("suspension_reason") == "platform_unpaid" and gym.status != "active":
        message = "Your gym is suspended because the platform membership payment is overdue. Please contact the developer, pay the platform fee and request activation." if user.role == "gym_owner" else "Your gym's platform access is suspended. Please contact your gym owner to restore access."
        raise HTTPException(403, message, headers={"X-Plan-Restriction": PLAN_RESTRICTION_GYM_UNPAID})
    if gym and platform_expired(db, gym):
        reason = (getattr(gym, "settings", None) or {}).get("suspension_reason")
        if reason == "platform_unpaid":
            message = "Your gym is suspended because the platform membership payment is overdue. Please contact the developer, pay the platform fee and request activation." if user.role == "gym_owner" else "Your gym's platform access is suspended. Please contact your gym owner to restore access."
            raise HTTPException(403, message, headers={"X-Plan-Restriction": PLAN_RESTRICTION_GYM_UNPAID})
        else:
            message = "Your Platform Membership Plan has expired. Please contact the developer to renew it." if user.role == "gym_owner" else "Your gym's platform membership has expired. Please contact your gym owner."
            raise HTTPException(403, message, headers={"X-Plan-Restriction": PLAN_RESTRICTION_GYM_EXPIRED})
    if gym is None or not gym.is_active or gym.status != "active":
        if gym and getattr(gym, "is_active", False) and (getattr(gym, "settings", None) or {}).get("suspension_reason") == "platform_expired":
            message = "Your Platform Membership Plan has expired. Please contact the developer to renew it." if user.role == "gym_owner" else "Your gym's platform membership has expired. Please contact your gym owner."
            raise HTTPException(403, message, headers={"X-Plan-Restriction": PLAN_RESTRICTION_GYM_EXPIRED})
        raise HTTPException(403, "Your gym has been suspended or deactivated by the platform administrators. Contact the application owner to restore access.")
