"""Public website inquiries for a single gym."""
import logging
import hashlib
import hmac
import secrets
from datetime import UTC, datetime, timedelta
from uuid import uuid4

from fastapi import HTTPException, status
from sqlalchemy import func, select
from sqlalchemy.exc import SQLAlchemyError

from app.models.member_inquiry import MemberInquiry
from app.models.plans import MembershipPlan
from app.models.user import User
from app.schemas.member_inquiry import PublicMemberInquiryCreate, PublicMemberInquiryCreated
from app.services import gym_website as website_service
from app.services.gym_access import require_public_gym_site_available
from app.services.platform_notifications import _save_alert
from app.core.config import get_settings

logger = logging.getLogger(__name__)

GOAL_LABELS = {
    "weight_loss": "Weight loss",
    "muscle_gain": "Muscle gain",
    "general_fitness": "General fitness",
    "strength_training": "Strength training",
    "endurance": "Endurance & cardio",
    "flexibility": "Flexibility & mobility",
    "sports_performance": "Sports performance",
    "rehabilitation": "Injury recovery",
    "other": "Other",
}
SUCCESS_MESSAGE = "Thanks! Your inquiry has been sent. The gym team will contact you soon."
DUPLICATE_WINDOW = timedelta(hours=24)


def visitor_ip_hash(gym_id, client_ip: str | None) -> str | None:
    """Keyed per-gym fingerprint for public price access; never persist raw IP."""
    if not client_ip:
        return None
    return hmac.new(
        get_settings().jwt_secret_key.encode("utf-8"),
        f"public-plan-access:{gym_id}:{client_ip.strip()}".encode("utf-8"),
        hashlib.sha256,
    ).hexdigest()


def create_price_access_token() -> str:
    """Create the opaque token kept only in the visitor's browser cookie."""
    return secrets.token_urlsafe(32)


def price_access_token_hash(gym_id, token: str | None) -> str | None:
    """Return a per-gym, non-reversible token fingerprint for database lookup."""
    if not token:
        return None
    return hmac.new(
        get_settings().jwt_secret_key.encode("utf-8"),
        f"public-price-access:{gym_id}:{token}".encode("utf-8"),
        hashlib.sha256,
    ).hexdigest()


def validate_plan(db, gym_id, plan_id):
    if plan_id is None:
        return
    found = db.scalar(select(MembershipPlan.id).where(
        MembershipPlan.id == plan_id, MembershipPlan.gym_id == gym_id, MembershipPlan.is_active.is_(True),
    ))
    if found is None:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="The selected membership plan is not available.")


def submit_public_inquiry(db, gym_id, payload: PublicMemberInquiryCreate, price_access_token: str | None = None) -> PublicMemberInquiryCreated:
    gym = require_public_gym_site_available(db, gym_id)

    # Bots fill hidden fields. Pretend success so they get no signal, but store nothing.
    if payload.company and payload.company.strip():
        return PublicMemberInquiryCreated(id=uuid4(), message=SUCCESS_MESSAGE)

    validate_plan(db, gym.id, payload.interested_plan_id)

    since = datetime.now(UTC) - DUPLICATE_WINDOW
    duplicate = db.scalar(select(MemberInquiry.id).where(
        MemberInquiry.gym_id == gym.id,
        MemberInquiry.is_active.is_(True),
        MemberInquiry.created_at >= since,
        func.regexp_replace(MemberInquiry.phone, "[^0-9]", "", "g") == payload.phone.lstrip("+"),
    ))
    if duplicate is not None:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="We already received an inquiry from this mobile number today. The gym team will contact you soon.",
        )

    item = MemberInquiry(
        gym_id=gym.id,
        full_name=payload.full_name,
        phone=payload.phone,
        email=str(payload.email).lower() if payload.email else None,
        primary_goal=payload.primary_goal,
        preferred_contact_time=payload.preferred_contact_time,
        interested_plan_id=payload.interested_plan_id,
        message=payload.message,
        source="website",
        price_access_token_hash=price_access_token_hash(gym.id, price_access_token),
        status="new",
    )
    db.add(item)
    db.flush()

    try:
        # A savepoint keeps the inquiry even if alert storage fails.
        with db.begin_nested():
            recipients = db.scalars(select(User.id).where(
                User.gym_id == gym.id, User.role == "gym_owner", User.is_active.is_(True),
            )).all()
            goal = GOAL_LABELS.get(payload.primary_goal, payload.primary_goal)
            for user_id in recipients:
                _save_alert(
                    db, user_id, f"member-inquiry:{item.id}", "New website inquiry",
                    f"{payload.full_name} ({payload.phone}) is interested in {goal.lower()}.",
                    "member_inquiry", "Inquiries", gym_id=gym.id, resource_id=item.id, important=True,
                )
    except SQLAlchemyError:
        logger.exception("Website inquiry alert could not be saved")

    db.commit()
    return PublicMemberInquiryCreated(id=item.id, message=SUCCESS_MESSAGE)
