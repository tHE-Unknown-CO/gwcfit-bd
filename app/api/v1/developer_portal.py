import logging
import secrets
from datetime import UTC, datetime, timedelta
from uuid import UUID, uuid4

from fastapi import APIRouter, Depends, HTTPException, Query, Request, status
from fastapi.responses import PlainTextResponse
from sqlalchemy import func, or_, select
from sqlalchemy.exc import IntegrityError, SQLAlchemyError
from sqlalchemy.orm import Session

from app.database.session import get_db
from app.dependencies.permissions import require_permission, require_super_admin
from app.middleware.runtime_metrics import collect_full_telemetry, render_prometheus_metrics
from app.models.audit import AuditLog
from app.models.billing import Payment, Subscription
from app.models.enums import GymStatus, PermissionCode, RoleName
from app.models.existing_member_claim import ExistingMemberClaim
from app.models.gym import Gym
from app.models.gym_feedback import GymFeedback
from app.models.gym_inquiry import GymInquiry
from app.models.invitation import Invitation
from app.models.login_event import LoginEvent
from app.models.member import Member
from app.models.member_inquiry import MemberInquiry
from app.models.notification import Notification
from app.models.platform_plan import PlatformPlan
from app.models.platform_setting import PlatformSetting
from app.models.trainer import Trainer
from app.models.trainer_feedback import TrainerFeedback
from app.models.user import User
from app.schemas.developer_portal import (
    AuditLogRead,
    DeletionRequestRead,
    DeletionRequestReviewPayload,
    DeveloperGymRead,
    GymHealthSummaryRead,
    GymInquiryCreate,
    GymInquiryRead,
    GymInquiryUpdate,
    GymInvoiceCreate,
    GymInvoiceUpdate,
    GymSubscriptionRead,
    GymSubscriptionUpdate,
    LoginEventRead,
    PlatformReviewRead,
    PlatformSettingsPayload,
    PlatformSettingsRead,
    ReviewModerationPayload,
    SuperAdminSupportTicketRead,
    SupportTicketAdminUpdate,
)
from app.schemas.gym import GymInvoiceRead
from app.schemas.invitation import InvitationCreateRequest, InvitationCreated
from app.services import invitations as invitation_service
from app.services.captcha import verify_turnstile_token
from app.services.gym_access import is_subscription_expired_snapshot
from app.services.platform_notifications import enqueue_gym_enquiry_notifications

router = APIRouter(tags=["developer-portal"])
logger = logging.getLogger(__name__)


def _inquiry_read(
    db: Session,
    inquiry: GymInquiry,
    plan_names: dict[UUID, str] | None = None,
) -> GymInquiryRead:
    plan_name = plan_names.get(inquiry.interested_plan_id) if plan_names and inquiry.interested_plan_id else None
    if plan_name is None and inquiry.interested_plan_id and plan_names is None:
        plan_name = db.scalar(select(PlatformPlan.name).where(PlatformPlan.id == inquiry.interested_plan_id))
    return GymInquiryRead(
        id=inquiry.id, full_name=inquiry.full_name, email=inquiry.email, phone=inquiry.phone,
        gym_name=inquiry.gym_name,
        active_members_range=inquiry.active_members_range, interested_plan_id=inquiry.interested_plan_id,
        interested_plan_name=plan_name, status=inquiry.status, invitation_id=inquiry.invitation_id,
        gym_id=inquiry.gym_id, notes=inquiry.notes, source=inquiry.source,
        created_at=inquiry.created_at, updated_at=inquiry.updated_at,
    )


def _audit(db: Session, actor: User, action: str, resource_type: str, resource_id: UUID, details: dict) -> None:
    serialized_details = {key: str(value) if isinstance(value, UUID) else value for key, value in details.items()}
    db.add(AuditLog(
        gym_id=details.get("gym_id"), actor_user_id=actor.id, action=action,
        resource_type=resource_type, resource_id=resource_id, extra_data=serialized_details,
        created_by=actor.id, updated_by=actor.id,
    ))


def _synthetic_gym_inquiry_read(payload: GymInquiryCreate, email: str) -> GymInquiryRead:
    now = datetime.now(UTC)
    return GymInquiryRead(
        id=uuid4(),
        full_name=payload.full_name,
        email=email,
        phone=payload.phone,
        gym_name=payload.gym_name,
        active_members_range=payload.active_members_range,
        interested_plan_id=payload.interested_plan_id,
        interested_plan_name=None,
        status="new",
        invitation_id=None,
        gym_id=None,
        notes=None,
        source=payload.source,
        created_at=now,
        updated_at=now,
    )


@router.post("/gym-inquiries", response_model=GymInquiryRead, status_code=201)
def create_gym_inquiry(
    payload: GymInquiryCreate,
    db: Session = Depends(get_db),
    request: Request = None,
) -> GymInquiryRead:
    email = str(payload.email).lower()
    if payload.company and payload.company.strip():
        return _synthetic_gym_inquiry_read(payload, email)

    remote_ip = (
        getattr(request.state, "client_ip", None)
        or (request.client.host if request and request.client else None)
    ) if request is not None else None
    verify_turnstile_token(payload.captcha_token, remote_ip)

    phone_digits = payload.phone.lstrip("+")
    duplicate_inquiry = db.scalar(select(GymInquiry.id).where(or_(
        func.lower(GymInquiry.email) == email,
        func.regexp_replace(GymInquiry.phone, "[^0-9]", "", "g") == phone_digits,
    )))
    duplicate_user = db.scalar(select(User.id).where(or_(
        func.lower(User.email) == email,
        func.regexp_replace(User.phone, "[^0-9]", "", "g") == phone_digits,
    )))
    duplicate_gym = db.scalar(select(Gym.id).where(or_(
        func.lower(Gym.email) == email,
        func.regexp_replace(Gym.phone, "[^0-9]", "", "g") == phone_digits,
    )))
    if duplicate_inquiry or duplicate_user or duplicate_gym:
        # Return a neutral synthetic response without saving so public callers cannot enumerate existing accounts.
        return _synthetic_gym_inquiry_read(payload, email)
    if payload.interested_plan_id:
        plan = db.scalar(select(PlatformPlan).where(
            PlatformPlan.id == payload.interested_plan_id, PlatformPlan.is_active.is_(True)
        ))
        if plan is None:
            raise HTTPException(status_code=400, detail="The selected plan is not available.")
    inquiry = GymInquiry(
        full_name=payload.full_name, email=email, phone=payload.phone, gym_name=payload.gym_name,
        active_members_range=payload.active_members_range, interested_plan_id=payload.interested_plan_id,
        source=payload.source,
    )
    db.add(inquiry)
    try:
        db.flush()
        try:
            # A savepoint preserves a valid enquiry if notification storage is
            # unavailable. The periodic/history sync can recreate its alerts.
            with db.begin_nested():
                enqueue_gym_enquiry_notifications(db, inquiry)
        except SQLAlchemyError:
            logger.exception("Enquiry alert could not be queued; background sync will retry")
        db.commit()
    except IntegrityError as exc:
        db.rollback()
        constraint = getattr(getattr(exc.orig, "diag", None), "constraint_name", None)
        if getattr(exc.orig, "sqlstate", None) == "23505" and constraint in {
            "ix_gym_inquiries_email", "ix_gym_inquiries_phone",
        }:
            return _synthetic_gym_inquiry_read(payload, email)
        logger.exception("Gym enquiry could not be saved")
        raise HTTPException(status_code=503, detail="We could not save your enquiry right now. Please try again shortly.") from None
    db.refresh(inquiry)
    return _inquiry_read(db, inquiry)


@router.get("/developer/inquiries", response_model=list[GymInquiryRead])
def list_gym_inquiries(
    skip: int = Query(default=0, ge=0),
    limit: int = Query(default=100, ge=1, le=500),
    db: Session = Depends(get_db),
    _: User = Depends(require_super_admin),
) -> list[GymInquiryRead]:
    inquiries = list(
        db.scalars(
            select(GymInquiry)
            .order_by(GymInquiry.created_at.desc())
            .offset(skip)
            .limit(limit)
        ).all()
    )
    plan_ids = {inquiry.interested_plan_id for inquiry in inquiries if inquiry.interested_plan_id}
    plan_names = dict(
        db.execute(select(PlatformPlan.id, PlatformPlan.name).where(PlatformPlan.id.in_(plan_ids))).all()
    ) if plan_ids else {}
    return [_inquiry_read(db, inquiry, plan_names) for inquiry in inquiries]


@router.get("/developer/login-events", response_model=list[LoginEventRead])
def list_login_events(
    limit: int = Query(default=100, ge=1, le=500),
    db: Session = Depends(get_db),
    _: User = Depends(require_super_admin),
) -> list[LoginEvent]:
    statement = select(LoginEvent).order_by(LoginEvent.created_at.desc()).limit(min(max(limit, 1), 500))
    return list(db.scalars(statement).all())


@router.get("/developer/audit-logs", response_model=list[AuditLogRead])
def list_audit_logs(
    limit: int = Query(default=100, ge=1, le=500),
    action: str | None = Query(default=None, max_length=120),
    db: Session = Depends(get_db),
    _: User = Depends(require_super_admin),
) -> list[AuditLogRead]:
    statement = select(AuditLog).order_by(AuditLog.created_at.desc())
    if action and action.strip():
        statement = statement.where(AuditLog.action.ilike(f"%{action.strip()}%"))
    logs = list(db.scalars(statement.limit(min(max(limit, 1), 500))).all())
    actor_ids = {log.actor_user_id for log in logs if log.actor_user_id}
    gym_ids = {log.gym_id for log in logs if log.gym_id}
    actors = {
        user.id: user
        for user in db.scalars(select(User).where(User.id.in_(actor_ids))).all()
    } if actor_ids else {}
    gyms = {
        gym.id: gym.name
        for gym in db.scalars(select(Gym).where(Gym.id.in_(gym_ids))).all()
    } if gym_ids else {}
    return [
        AuditLogRead(
            id=log.id,
            gym_id=log.gym_id,
            gym_name=gyms.get(log.gym_id) if log.gym_id else None,
            actor_user_id=log.actor_user_id,
            actor_email=actors[log.actor_user_id].email if log.actor_user_id in actors else None,
            actor_name=actors[log.actor_user_id].full_name if log.actor_user_id in actors else None,
            action=log.action,
            resource_type=log.resource_type,
            resource_id=log.resource_id,
            extra_data=log.extra_data or {},
            created_at=log.created_at,
        )
        for log in logs
    ]


@router.patch("/developer/inquiries/{inquiry_id}", response_model=GymInquiryRead)
def update_gym_inquiry(
    inquiry_id: UUID, payload: GymInquiryUpdate, db: Session = Depends(get_db),
    actor: User = Depends(require_super_admin),
) -> GymInquiryRead:
    inquiry = db.scalar(select(GymInquiry).where(GymInquiry.id == inquiry_id).with_for_update())
    if inquiry is None:
        raise HTTPException(status_code=404, detail="Gym inquiry was not found.")
    changes = payload.model_dump(exclude_unset=True)
    if "interested_plan_id" in changes and changes["interested_plan_id"]:
        if db.scalar(select(PlatformPlan.id).where(PlatformPlan.id == changes["interested_plan_id"])) is None:
            raise HTTPException(status_code=400, detail="Platform plan was not found.")
    for field, value in changes.items():
        setattr(inquiry, field, value)
    inquiry.updated_by = actor.id
    _audit(db, actor, "gym_inquiry.updated", "gym_inquiry", inquiry.id, {"changed_fields": sorted(changes)})
    db.commit()
    db.refresh(inquiry)
    return _inquiry_read(db, inquiry)


@router.post("/developer/inquiries/{inquiry_id}/invite", response_model=InvitationCreated, status_code=201)
def invite_gym_owner_from_inquiry(
    inquiry_id: UUID, db: Session = Depends(get_db), actor: User = Depends(require_super_admin)
) -> InvitationCreated:
    inquiry = db.scalar(select(GymInquiry).where(GymInquiry.id == inquiry_id).with_for_update())
    if inquiry is None:
        raise HTTPException(status_code=404, detail="Gym inquiry was not found.")
    if inquiry.status == "converted":
        raise HTTPException(status_code=409, detail="This inquiry has already converted to a gym.")
    if inquiry.invitation_id:
        previous = db.scalar(select(Invitation).where(Invitation.id == inquiry.invitation_id))
        if previous is not None and previous.status == "active":
            invitation_service.revoke_invitation(db, actor, previous.id)
    created = invitation_service.create_invitation(
        db, actor, InvitationCreateRequest(role=RoleName.GYM_OWNER, email=inquiry.email, expires_in_hours=168)
    )
    inquiry.invitation_id = created.id
    inquiry.status = "invited"
    inquiry.updated_by = actor.id
    db.commit()
    return created


def _subscription_read(subscription: Subscription, plan: PlatformPlan | None) -> GymSubscriptionRead:
    return GymSubscriptionRead(
        id=subscription.id, platform_plan_id=subscription.platform_plan_id,
        plan_name=subscription.plan_name, status=subscription.status,
        amount_cents=subscription.amount_cents, currency=plan.currency if plan else "INR",
        trial_started_at=subscription.trial_started_at,
        current_period_ends_at=subscription.current_period_ends_at,
    )


def _gym_read(
    gym: Gym,
    *,
    owner: User | None,
    subscription: Subscription | None,
    plan: PlatformPlan | None,
    user_count: int,
    member_count: int,
    trainer_count: int,
) -> DeveloperGymRead:
    return DeveloperGymRead(
        id=gym.id, name=gym.name, code=gym.code, status=gym.status, email=gym.email,
        phone=gym.phone, address=gym.address, timezone=gym.timezone, settings=gym.settings,
        is_active=gym.is_active, created_at=gym.created_at,
        owner_name=owner.full_name if owner else None, owner_email=owner.email if owner else None,
        user_count=user_count, member_count=member_count, trainer_count=trainer_count,
        subscription=_subscription_read(subscription, plan) if subscription else None,
    )


def _group_counts(db: Session, model, gym_ids: list[UUID]) -> dict[UUID, int]:
    if not gym_ids:
        return {}
    rows = db.execute(
        select(model.gym_id, func.count()).where(model.gym_id.in_(gym_ids)).group_by(model.gym_id)
    ).all()
    return {gym_id: int(count) for gym_id, count in rows}


def _gym_reads(db: Session, gyms: list[Gym]) -> list[DeveloperGymRead]:
    gym_ids = [gym.id for gym in gyms]
    if not gym_ids:
        return []

    owner_rows = list(db.scalars(
        select(User).where(
            User.gym_id.in_(gym_ids),
            User.role == RoleName.GYM_OWNER.value,
            User.is_active.is_(True),
        ).order_by(User.created_at.asc())
    ).all())
    owners: dict[UUID, User] = {}
    for owner in owner_rows:
        owners.setdefault(owner.gym_id, owner)

    subscriptions = {
        item.gym_id: item
        for item in db.scalars(select(Subscription).where(Subscription.gym_id.in_(gym_ids))).all()
    }
    synced_expired = False
    for gym in gyms:
        if not gym.is_active or gym.status != GymStatus.ACTIVE.value:
            continue
        sub = subscriptions.get(gym.id)
        is_expired, reason = is_subscription_expired_snapshot(
            gym.settings,
            sub.status if sub else None,
            sub.current_period_ends_at if sub else None,
        )
        if is_expired:
            gym.status = GymStatus.SUSPENDED.value
            gym.settings = {**(gym.settings or {}), "suspension_reason": reason or "platform_expired"}
            synced_expired = True
    if synced_expired and hasattr(db, "commit"):
        db.commit()
    plan_ids = {item.platform_plan_id for item in subscriptions.values() if item.platform_plan_id}
    plans = {
        item.id: item
        for item in db.scalars(select(PlatformPlan).where(PlatformPlan.id.in_(plan_ids))).all()
    } if plan_ids else {}
    user_counts = _group_counts(db, User, gym_ids)
    member_counts = _group_counts(db, Member, gym_ids)
    trainer_counts = _group_counts(db, Trainer, gym_ids)

    return [
        _gym_read(
            gym,
            owner=owners.get(gym.id),
            subscription=subscriptions.get(gym.id),
            plan=plans.get(subscriptions[gym.id].platform_plan_id) if gym.id in subscriptions else None,
            user_count=user_counts.get(gym.id, 0),
            member_count=member_counts.get(gym.id, 0),
            trainer_count=trainer_counts.get(gym.id, 0),
        )
        for gym in gyms
    ]


@router.get("/developer/gyms", response_model=list[DeveloperGymRead])
def list_developer_gyms(
    skip: int = Query(default=0, ge=0),
    limit: int = Query(default=100, ge=1, le=500),
    db: Session = Depends(get_db),
    _: User = Depends(require_super_admin),
) -> list[DeveloperGymRead]:
    gyms = list(
        db.scalars(select(Gym).order_by(Gym.created_at.desc()).offset(skip).limit(limit)).all()
    )
    return _gym_reads(db, gyms)


@router.get("/developer/free-trials", response_model=list[DeveloperGymRead])
def list_free_trial_gyms(
    skip: int = Query(default=0, ge=0),
    limit: int = Query(default=100, ge=1, le=500),
    db: Session = Depends(get_db),
    _: User = Depends(require_super_admin),
) -> list[DeveloperGymRead]:
    gyms = list(db.scalars(
        select(Gym).join(Subscription, Subscription.gym_id == Gym.id)
        .where(Subscription.status == "trialing").order_by(Subscription.current_period_ends_at.asc())
        .offset(skip).limit(limit)
    ).all())
    return _gym_reads(db, gyms)


@router.patch("/developer/gyms/{gym_id}/subscription", response_model=GymSubscriptionRead)
@router.put(
    "/developer/gyms/{gym_id}/subscription",
    response_model=GymSubscriptionRead,
    deprecated=True,
)
def set_gym_subscription(
    gym_id: UUID, payload: GymSubscriptionUpdate, db: Session = Depends(get_db),
    actor: User = Depends(require_super_admin),
) -> GymSubscriptionRead:
    gym = db.scalar(select(Gym).where(Gym.id == gym_id))
    if gym is None:
        raise HTTPException(status_code=404, detail="Gym was not found.")
    plan = db.scalar(select(PlatformPlan).where(PlatformPlan.id == payload.platform_plan_id))
    if plan is None:
        raise HTTPException(status_code=404, detail="Platform plan was not found.")
    subscription = db.scalar(select(Subscription).where(Subscription.gym_id == gym.id).with_for_update())
    now = datetime.now(UTC)
    if subscription is None:
        subscription = Subscription(gym_id=gym.id, created_by=actor.id)
        db.add(subscription)
    subscription.platform_plan_id = plan.id
    subscription.plan_name = plan.name
    subscription.status = payload.status
    subscription.amount_cents = plan.price_cents or 0
    subscription.updated_by = actor.id
    if payload.status == "trialing":
        subscription.trial_started_at = now
        subscription.current_period_ends_at = now + timedelta(days=plan.trial_days)
    elif payload.status == "active":
        period_end = subscription.current_period_ends_at
        if period_end is not None and period_end.tzinfo is None:
            period_end = period_end.replace(tzinfo=UTC)
        if period_end is None or period_end <= now:
            billing_days = 365 if getattr(plan, "billing_period", "month") == "year" else 30
            subscription.current_period_ends_at = now + timedelta(days=billing_days)

    if payload.status in {"expired", "cancelled", "past_due"}:
        reason = "platform_unpaid" if payload.status == "past_due" else "platform_expired"
        if gym.is_active and gym.status == GymStatus.ACTIVE.value:
            gym.status = GymStatus.SUSPENDED.value
        cleaned = {
            k: v
            for k, v in (gym.settings or {}).items()
            if not k.startswith("payment_grace_")
        }
        gym.settings = {**cleaned, "suspension_reason": reason}
        gym.updated_by = actor.id
    elif payload.status in {"active", "trialing"} and gym.is_active and gym.status == GymStatus.SUSPENDED.value:
        current_reason = (gym.settings or {}).get("suspension_reason")
        if current_reason in {"platform_expired", "platform_unpaid"}:
            gym.status = GymStatus.ACTIVE.value
            gym.settings = {
                k: v
                for k, v in (gym.settings or {}).items()
                if k not in {"suspension_reason", "platform_renewal_request"} and not k.startswith("payment_grace_")
            }
            gym.updated_by = actor.id
    db.flush()
    _audit(db, actor, "gym_subscription.updated", "subscription", subscription.id, {
        "gym_id": gym.id, "plan": plan.slug, "status": payload.status,
    })
    db.commit()
    db.refresh(subscription)
    return _subscription_read(subscription, plan)


def _parse_dt(value: object, fallback: datetime | None = None) -> datetime | None:
    if isinstance(value, datetime):
        return value
    if isinstance(value, str) and value.strip():
        try:
            return datetime.fromisoformat(value)
        except ValueError:
            return fallback
    return fallback


def _notify_gym_owners(
    db: Session,
    gym: Gym,
    actor: User,
    *,
    title: str,
    body: str,
    category: str,
    route: str | None = None,
    resource_id: str | None = None,
    important: bool = False,
) -> None:
    owners = list(
        db.scalars(
            select(User).where(
                User.gym_id == gym.id,
                User.role == RoleName.GYM_OWNER.value,
                User.is_active.is_(True),
            )
        ).all()
    )
    for owner in owners:
        db.add(
            Notification(
                gym_id=gym.id,
                user_id=owner.id,
                title=title[:180],
                body=body[:1200],
                channel="in_app",
                payload={
                    "category": category,
                    "route": route,
                    "resource_id": resource_id,
                    "important": important,
                    "push_pending": True,
                },
                created_by=actor.id,
                updated_by=actor.id,
            )
        )


def _owner_map_for_gyms(db: Session, gym_ids: list[UUID]) -> dict[UUID, User]:
    if not gym_ids:
        return {}
    rows = list(
        db.scalars(
            select(User)
            .where(
                User.gym_id.in_(gym_ids),
                User.role == RoleName.GYM_OWNER.value,
                User.is_active.is_(True),
            )
            .order_by(User.created_at.asc())
        ).all()
    )
    owners: dict[UUID, User] = {}
    for owner in rows:
        owners.setdefault(owner.gym_id, owner)
    return owners


@router.get("/developer/gyms/{gym_id}/health", response_model=GymHealthSummaryRead)
def get_gym_health_summary(
    gym_id: UUID,
    db: Session = Depends(get_db),
    _: User = Depends(require_super_admin),
) -> GymHealthSummaryRead:
    gym = db.scalar(select(Gym).where(Gym.id == gym_id))
    if gym is None:
        raise HTTPException(status_code=404, detail="Gym was not found.")
    settings = gym.settings or {}
    qr_cfg = settings.get("membership_payment_qr") if isinstance(settings.get("membership_payment_qr"), dict) else {}

    pending_qr_reviews = int(
        db.scalar(
            select(func.count(Payment.id)).where(
                Payment.gym_id == gym_id,
                Payment.is_active.is_(True),
                Payment.method == "manual_qr",
                Payment.status == "pending",
            )
        )
        or 0
    )
    pending_member_claims = int(
        db.scalar(
            select(func.count(ExistingMemberClaim.id)).where(
                ExistingMemberClaim.gym_id == gym_id,
                ExistingMemberClaim.status.in_(["pending_review", "clarification_requested"]),
            )
        )
        or 0
    )
    open_member_inquiries = int(
        db.scalar(
            select(func.count(MemberInquiry.id)).where(
                MemberInquiry.gym_id == gym_id,
                MemberInquiry.is_active.is_(True),
                MemberInquiry.status == "new",
            )
        )
        or 0
    )
    raw_gym_tickets = settings.get("support_tickets", [])
    open_gym_tickets = sum(
        1
        for item in (raw_gym_tickets if isinstance(raw_gym_tickets, list) else [])
        if isinstance(item, dict) and str(item.get("status", "")).lower() not in {"resolved", "closed"}
    )

    members = list(
        db.scalars(select(Member).where(Member.gym_id == gym_id, Member.is_active.is_(True))).all()
    )
    open_member_tickets = 0
    for member in members:
        extra = member.extra_data if isinstance(member.extra_data, dict) else {}
        tickets = extra.get("support_tickets", [])
        if isinstance(tickets, list):
            open_member_tickets += sum(
                1
                for t in tickets
                if isinstance(t, dict) and str(t.get("status", "open")).lower() not in {"resolved", "closed"}
            )

    feedback_rows = list(
        db.scalars(
            select(GymFeedback).where(GymFeedback.gym_id == gym_id, GymFeedback.is_active.is_(True))
        ).all()
    )
    avg_rating = round(sum(row.rating for row in feedback_rows) / len(feedback_rows), 1) if feedback_rows else 0.0

    deletion_req = settings.get("deletion_request") if isinstance(settings.get("deletion_request"), dict) else None
    return GymHealthSummaryRead(
        gym_id=gym.id,
        verified=bool(settings.get("verified", False)),
        trial_available=bool(settings.get("trial_available", False)),
        qr_payments_enabled=bool(qr_cfg.get("enabled", False)),
        qr_payee_name=qr_cfg.get("payee_name") or None,
        pending_qr_reviews=pending_qr_reviews,
        pending_member_claims=pending_member_claims,
        open_member_inquiries=open_member_inquiries,
        open_gym_support_tickets=open_gym_tickets,
        open_member_support_tickets=open_member_tickets,
        average_rating=avg_rating,
        total_reviews=len(feedback_rows),
        deletion_request=deletion_req,
    )


@router.get("/developer/support-tickets", response_model=list[SuperAdminSupportTicketRead])
def list_platform_support_tickets(
    status_filter: str | None = Query(default=None, alias="status"),
    gym_id: UUID | None = Query(default=None),
    db: Session = Depends(get_db),
    _: User = Depends(require_super_admin),
) -> list[SuperAdminSupportTicketRead]:
    statement = select(Gym).order_by(Gym.created_at.desc())
    if gym_id is not None:
        statement = statement.where(Gym.id == gym_id)
    gyms = list(db.scalars(statement).all())
    owners = _owner_map_for_gyms(db, [gym.id for gym in gyms])

    results: list[SuperAdminSupportTicketRead] = []
    for gym in gyms:
        raw_tickets = (gym.settings or {}).get("support_tickets", [])
        if not isinstance(raw_tickets, list):
            continue
        owner = owners.get(gym.id)
        for item in raw_tickets:
            if not isinstance(item, dict) or not item.get("id"):
                continue
            ticket_status = str(item.get("status", "Pending"))
            if status_filter and status_filter.lower() != "all" and ticket_status.lower() != status_filter.lower():
                continue
            results.append(
                SuperAdminSupportTicketRead(
                    id=str(item["id"]),
                    gym_id=gym.id,
                    gym_name=gym.name,
                    owner_email=owner.email if owner else gym.email,
                    category=str(item.get("category", "General")),
                    summary=str(item.get("summary", "")),
                    description=str(item.get("description", "")),
                    status=ticket_status,
                    admin_reply=item.get("admin_reply"),
                    replied_at=_parse_dt(item.get("replied_at")),
                    created_at=_parse_dt(item.get("created_at"), gym.created_at) or datetime.now(UTC),
                )
            )
    results.sort(key=lambda row: row.created_at, reverse=True)
    return results


@router.patch("/developer/gyms/{gym_id}/support-tickets/{ticket_id}", response_model=SuperAdminSupportTicketRead)
def update_gym_support_ticket(
    gym_id: UUID,
    ticket_id: str,
    payload: SupportTicketAdminUpdate,
    db: Session = Depends(get_db),
    actor: User = Depends(require_super_admin),
) -> SuperAdminSupportTicketRead:
    gym = db.scalar(select(Gym).where(Gym.id == gym_id).with_for_update())
    if gym is None:
        raise HTTPException(status_code=404, detail="Gym was not found.")
    settings = dict(gym.settings or {})
    tickets = [dict(t) for t in settings.get("support_tickets", []) if isinstance(t, dict)]
    target = next((t for t in tickets if str(t.get("id")) == ticket_id), None)
    if target is None:
        raise HTTPException(status_code=404, detail="Support ticket was not found.")

    now = datetime.now(UTC)
    if payload.status is not None:
        target["status"] = payload.status
    if payload.admin_reply is not None:
        target["admin_reply"] = payload.admin_reply.strip()
        target["replied_at"] = now.isoformat()
        target["replied_by"] = str(actor.id)

    settings["support_tickets"] = tickets
    gym.settings = settings
    gym.updated_by = actor.id
    _audit(
        db,
        actor,
        "gym.support_ticket_updated",
        "support_ticket",
        gym.id,
        {"gym_id": gym.id, "ticket_id": ticket_id, "status": target.get("status")},
    )
    _notify_gym_owners(
        db,
        gym,
        actor,
        title=f"Support ticket {ticket_id} updated",
        body=(
            f"Status: {target.get('status')}."
            + (f" Reply: {target['admin_reply']}" if target.get("admin_reply") else "")
        ),
        category="support",
        route="Settings",
        resource_id=ticket_id,
    )
    db.commit()
    db.refresh(gym)
    owners = _owner_map_for_gyms(db, [gym.id])
    owner = owners.get(gym.id)
    return SuperAdminSupportTicketRead(
        id=str(target["id"]),
        gym_id=gym.id,
        gym_name=gym.name,
        owner_email=owner.email if owner else gym.email,
        category=str(target.get("category", "General")),
        summary=str(target.get("summary", "")),
        description=str(target.get("description", "")),
        status=str(target.get("status", "Pending")),
        admin_reply=target.get("admin_reply"),
        replied_at=_parse_dt(target.get("replied_at")),
        created_at=_parse_dt(target.get("created_at"), gym.created_at) or now,
    )


@router.get("/developer/deletion-requests", response_model=list[DeletionRequestRead])
def list_deletion_requests(
    status_filter: str | None = Query(default=None, alias="status"),
    db: Session = Depends(get_db),
    _: User = Depends(require_super_admin),
) -> list[DeletionRequestRead]:
    gyms = list(db.scalars(select(Gym).order_by(Gym.updated_at.desc())).all())
    owners = _owner_map_for_gyms(db, [gym.id for gym in gyms])
    results: list[DeletionRequestRead] = []
    for gym in gyms:
        req = (gym.settings or {}).get("deletion_request")
        if not isinstance(req, dict):
            continue
        req_status = str(req.get("status", "pending_compliance_review"))
        if status_filter and status_filter.lower() != "all" and req_status.lower() != status_filter.lower():
            continue
        owner = owners.get(gym.id)
        results.append(
            DeletionRequestRead(
                gym_id=gym.id,
                gym_name=gym.name,
                gym_code=gym.code,
                gym_status=gym.status,
                owner_name=owner.full_name if owner else None,
                owner_email=owner.email if owner else gym.email,
                reason=str(req.get("reason", "")),
                status=req_status,
                requested_at=_parse_dt(req.get("requested_at")),
                reviewed_at=_parse_dt(req.get("reviewed_at")),
                review_note=req.get("review_note"),
            )
        )
    results.sort(key=lambda row: row.requested_at or datetime.min.replace(tzinfo=UTC), reverse=True)
    return results


@router.post("/developer/gyms/{gym_id}/deletion-request/review", response_model=DeletionRequestRead)
def review_deletion_request(
    gym_id: UUID,
    payload: DeletionRequestReviewPayload,
    db: Session = Depends(get_db),
    actor: User = Depends(require_super_admin),
) -> DeletionRequestRead:
    gym = db.scalar(select(Gym).where(Gym.id == gym_id).with_for_update())
    if gym is None:
        raise HTTPException(status_code=404, detail="Gym was not found.")
    settings = dict(gym.settings or {})
    req = settings.get("deletion_request")
    if not isinstance(req, dict):
        raise HTTPException(status_code=404, detail="No deletion request found for this gym.")

    now = datetime.now(UTC)
    updated_req = dict(req)
    updated_req["reviewed_at"] = now.isoformat()
    updated_req["reviewed_by"] = str(actor.id)
    updated_req["review_note"] = payload.review_note.strip() or None

    if payload.decision == "approve":
        updated_req["status"] = "approved"
        gym.status = GymStatus.DELETED.value
        gym.is_active = False
        audit_action = "gym.deletion_approved"
    else:
        updated_req["status"] = "rejected"
        audit_action = "gym.deletion_rejected"
        _notify_gym_owners(
            db,
            gym,
            actor,
            title="Gym deletion request reviewed",
            body=(
                "Your workspace deletion request was declined by PulseFit compliance."
                + (f" Note: {updated_req['review_note']}" if updated_req.get("review_note") else "")
            ),
            category="deletion",
            route="Settings",
            resource_id=str(gym.id),
            important=True,
        )

    settings["deletion_request"] = updated_req
    gym.settings = settings
    gym.updated_by = actor.id
    _audit(
        db,
        actor,
        audit_action,
        "gym",
        gym.id,
        {"gym_id": gym.id, "decision": payload.decision, "review_note": updated_req["review_note"]},
    )
    db.commit()
    db.refresh(gym)
    owners = _owner_map_for_gyms(db, [gym.id])
    owner = owners.get(gym.id)
    return DeletionRequestRead(
        gym_id=gym.id,
        gym_name=gym.name,
        gym_code=gym.code,
        gym_status=gym.status,
        owner_name=owner.full_name if owner else None,
        owner_email=owner.email if owner else gym.email,
        reason=str(updated_req.get("reason", "")),
        status=str(updated_req["status"]),
        requested_at=_parse_dt(updated_req.get("requested_at")),
        reviewed_at=now,
        review_note=updated_req.get("review_note"),
    )


@router.get("/developer/gyms/{gym_id}/invoices", response_model=list[GymInvoiceRead])
def list_gym_invoices(
    gym_id: UUID,
    db: Session = Depends(get_db),
    _: User = Depends(require_super_admin),
) -> list[GymInvoiceRead]:
    gym = db.scalar(select(Gym).where(Gym.id == gym_id))
    if gym is None:
        raise HTTPException(status_code=404, detail="Gym was not found.")
    raw_invoices = (gym.settings or {}).get("software_invoices", [])
    if not isinstance(raw_invoices, list):
        return []
    return [GymInvoiceRead(**inv) for inv in raw_invoices if isinstance(inv, dict)]


@router.post("/developer/gyms/{gym_id}/invoices", response_model=GymInvoiceRead, status_code=201)
def create_gym_invoice(
    gym_id: UUID,
    payload: GymInvoiceCreate,
    db: Session = Depends(get_db),
    actor: User = Depends(require_super_admin),
) -> GymInvoiceRead:
    gym = db.scalar(select(Gym).where(Gym.id == gym_id).with_for_update())
    if gym is None:
        raise HTTPException(status_code=404, detail="Gym was not found.")
    now = datetime.now(UTC)
    invoice_number = f"INV-PF-{now.strftime('%Y%m')}-{secrets.token_hex(2).upper()}"
    invoice_dict = {
        "invoice_number": invoice_number,
        "period": payload.period.strip(),
        "issued_at": now.isoformat(),
        "amount_cents": payload.amount_cents,
        "currency": payload.currency,
        "status": payload.status,
        "due_date": payload.due_date.strip() if payload.due_date else None,
        "paid_at": now.isoformat() if payload.status == "paid" else None,
        "notes": payload.notes.strip() if payload.notes else None,
        "pdf_url": payload.pdf_url.strip() if payload.pdf_url else None,
    }
    settings = dict(gym.settings or {})
    invoices = [dict(item) for item in settings.get("software_invoices", []) if isinstance(item, dict)]
    invoices.insert(0, invoice_dict)
    settings["software_invoices"] = invoices
    gym.settings = settings
    gym.updated_by = actor.id
    _audit(
        db,
        actor,
        "gym_invoice.created",
        "invoice",
        gym.id,
        {"gym_id": gym.id, "invoice_number": invoice_number, "amount_cents": payload.amount_cents, "status": payload.status},
    )
    _notify_gym_owners(
        db,
        gym,
        actor,
        title=f"New PulseFit SaaS invoice {invoice_number}",
        body=f"Invoice for {payload.period.strip()} ({payload.currency} {payload.amount_cents / 100:.2f}) — status: {payload.status}.",
        category="subscription",
        route="Settings",
        resource_id=invoice_number,
    )
    db.commit()
    return GymInvoiceRead(**invoice_dict)


@router.patch("/developer/gyms/{gym_id}/invoices/{invoice_number}", response_model=GymInvoiceRead)
def update_gym_invoice(
    gym_id: UUID,
    invoice_number: str,
    payload: GymInvoiceUpdate,
    db: Session = Depends(get_db),
    actor: User = Depends(require_super_admin),
) -> GymInvoiceRead:
    gym = db.scalar(select(Gym).where(Gym.id == gym_id).with_for_update())
    if gym is None:
        raise HTTPException(status_code=404, detail="Gym was not found.")
    settings = dict(gym.settings or {})
    invoices = [dict(item) for item in settings.get("software_invoices", []) if isinstance(item, dict)]
    target = next((inv for inv in invoices if str(inv.get("invoice_number")) == invoice_number), None)
    if target is None:
        raise HTTPException(status_code=404, detail="Invoice was not found.")

    now = datetime.now(UTC)
    if payload.status is not None:
        target["status"] = payload.status
        if payload.status == "paid" and not target.get("paid_at"):
            target["paid_at"] = now.isoformat()
        elif payload.status != "paid":
            target["paid_at"] = None
    if payload.notes is not None:
        target["notes"] = payload.notes.strip() or None
    if payload.pdf_url is not None:
        target["pdf_url"] = payload.pdf_url.strip() or None

    settings["software_invoices"] = invoices
    gym.settings = settings
    gym.updated_by = actor.id
    _audit(
        db,
        actor,
        "gym_invoice.updated",
        "invoice",
        gym.id,
        {"gym_id": gym.id, "invoice_number": invoice_number, "status": target.get("status")},
    )
    db.commit()
    return GymInvoiceRead(**target)


@router.get("/developer/reviews", response_model=list[PlatformReviewRead])
def list_platform_reviews(
    gym_id: UUID | None = Query(default=None),
    review_type: str | None = Query(default=None),
    max_rating: int | None = Query(default=None, ge=1, le=5),
    status_filter: str = Query(default="all", alias="status"),
    limit: int = Query(default=200, ge=1, le=500),
    db: Session = Depends(get_db),
    _: User = Depends(require_super_admin),
) -> list[PlatformReviewRead]:
    gym_rows: list[GymFeedback] = []
    trainer_rows: list[TrainerFeedback] = []

    if review_type in (None, "", "all", "gym"):
        stmt = select(GymFeedback).order_by(GymFeedback.created_at.desc())
        if gym_id is not None:
            stmt = stmt.where(GymFeedback.gym_id == gym_id)
        if max_rating is not None:
            stmt = stmt.where(GymFeedback.rating <= max_rating)
        if status_filter == "active":
            stmt = stmt.where(GymFeedback.is_active.is_(True))
        elif status_filter == "hidden":
            stmt = stmt.where(GymFeedback.is_active.is_(False))
        gym_rows = list(db.scalars(stmt.limit(limit)).all())

    if review_type in (None, "", "all", "trainer"):
        stmt = select(TrainerFeedback).order_by(TrainerFeedback.created_at.desc())
        if gym_id is not None:
            stmt = stmt.where(TrainerFeedback.gym_id == gym_id)
        if max_rating is not None:
            stmt = stmt.where(TrainerFeedback.rating <= max_rating)
        if status_filter == "active":
            stmt = stmt.where(TrainerFeedback.is_active.is_(True))
        elif status_filter == "hidden":
            stmt = stmt.where(TrainerFeedback.is_active.is_(False))
        trainer_rows = list(db.scalars(stmt.limit(limit)).all())

    gym_ids = {r.gym_id for r in gym_rows} | {r.gym_id for r in trainer_rows}
    member_ids = {r.member_id for r in gym_rows} | {r.member_id for r in trainer_rows}
    trainer_ids = {r.trainer_id for r in trainer_rows}

    gyms_map = (
        {g.id: g.name for g in db.scalars(select(Gym).where(Gym.id.in_(gym_ids))).all()} if gym_ids else {}
    )
    members_map = (
        {m.id: m.member_name for m in db.scalars(select(Member).where(Member.id.in_(member_ids))).all()}
        if member_ids
        else {}
    )
    trainers_map = (
        {t.id: t.full_name for t in db.scalars(select(Trainer).where(Trainer.id.in_(trainer_ids))).all()}
        if trainer_ids
        else {}
    )

    items: list[PlatformReviewRead] = [
        PlatformReviewRead(
            id=row.id,
            review_type="gym",
            gym_id=row.gym_id,
            gym_name=gyms_map.get(row.gym_id, "Gym"),
            member_id=row.member_id,
            member_name=members_map.get(row.member_id, "Former member"),
            rating=row.rating,
            feedback=row.feedback_text,
            owner_reply=row.owner_reply,
            is_active=row.is_active,
            created_at=row.created_at,
        )
        for row in gym_rows
    ]
    items.extend(
        PlatformReviewRead(
            id=row.id,
            review_type="trainer",
            gym_id=row.gym_id,
            gym_name=gyms_map.get(row.gym_id, "Gym"),
            member_id=row.member_id,
            member_name=members_map.get(row.member_id, "Former member"),
            trainer_id=row.trainer_id,
            trainer_name=trainers_map.get(row.trainer_id, "Former trainer"),
            rating=row.rating,
            feedback=row.feedback_text or row.feedback_option,
            owner_reply=row.owner_reply,
            is_active=row.is_active,
            created_at=row.created_at,
        )
        for row in trainer_rows
    )
    items.sort(key=lambda r: r.created_at, reverse=True)
    return items[:limit]


@router.patch("/developer/reviews/{review_type}/{review_id}/moderate", response_model=PlatformReviewRead)
def moderate_platform_review(
    review_type: str,
    review_id: UUID,
    payload: ReviewModerationPayload,
    db: Session = Depends(get_db),
    actor: User = Depends(require_super_admin),
) -> PlatformReviewRead:
    model = GymFeedback if review_type == "gym" else TrainerFeedback if review_type == "trainer" else None
    if model is None:
        raise HTTPException(status_code=404, detail="Review type was not found.")
    review = db.scalar(select(model).where(model.id == review_id).with_for_update())
    if review is None:
        raise HTTPException(status_code=404, detail="Review was not found.")

    review.is_active = payload.action == "restore"
    review.updated_by = actor.id
    _audit(
        db,
        actor,
        "review.moderated",
        f"{review_type}_feedback",
        review.id,
        {"gym_id": review.gym_id, "action": payload.action, "reason": payload.reason.strip()},
    )
    db.commit()
    db.refresh(review)

    gym = db.scalar(select(Gym).where(Gym.id == review.gym_id))
    member = db.scalar(select(Member).where(Member.id == review.member_id))
    trainer = (
        db.scalar(select(Trainer).where(Trainer.id == review.trainer_id))
        if review_type == "trainer"
        else None
    )
    return PlatformReviewRead(
        id=review.id,
        review_type="gym" if review_type == "gym" else "trainer",
        gym_id=review.gym_id,
        gym_name=gym.name if gym else "Gym",
        member_id=review.member_id,
        member_name=member.member_name if member else "Former member",
        trainer_id=getattr(review, "trainer_id", None),
        trainer_name=trainer.full_name if trainer else None,
        rating=review.rating,
        feedback=review.feedback_text or getattr(review, "feedback_option", None),
        owner_reply=review.owner_reply,
        is_active=review.is_active,
        created_at=review.created_at,
    )


GLOBAL_SETTINGS_KEY = "global"


@router.get("/developer/platform-settings", response_model=PlatformSettingsRead)
def get_platform_settings(
    db: Session = Depends(get_db),
    _: User = Depends(require_permission(PermissionCode.MANAGE_PLATFORM_SETTINGS)),
) -> PlatformSettingsRead:
    try:
        record = db.scalar(select(PlatformSetting).where(PlatformSetting.key == GLOBAL_SETTINGS_KEY))
    except SQLAlchemyError:
        db.rollback()
        logger.warning("platform_settings table unavailable; serving default platform settings")
        return PlatformSettingsRead()
    if record is None:
        return PlatformSettingsRead()
    return PlatformSettingsRead(**(record.value or {}), updated_at=record.updated_at)


@router.put("/developer/platform-settings", response_model=PlatformSettingsRead)
def update_platform_settings(
    payload: PlatformSettingsPayload,
    db: Session = Depends(get_db),
    actor: User = Depends(require_permission(PermissionCode.MANAGE_PLATFORM_SETTINGS)),
) -> PlatformSettingsRead:
    record = db.scalar(
        select(PlatformSetting).where(PlatformSetting.key == GLOBAL_SETTINGS_KEY).with_for_update()
    )
    serialized = payload.model_dump(mode="json")
    if record is None:
        record = PlatformSetting(
            key=GLOBAL_SETTINGS_KEY,
            value=serialized,
            created_by=actor.id,
            updated_by=actor.id,
        )
        db.add(record)
        db.flush()
    else:
        record.value = serialized
        record.updated_by = actor.id
    _audit(
        db,
        actor,
        "platform_settings.updated",
        "platform_setting",
        record.id,
        {"keys": sorted(serialized.keys())},
    )
    db.commit()
    db.refresh(record)
    return PlatformSettingsRead(**(record.value or {}), updated_at=record.updated_at)


@router.get("/developer/runtime-metrics", response_model=dict)
def get_developer_runtime_metrics(
    db: Session = Depends(get_db),
    _: User = Depends(require_super_admin),
) -> dict:
    return collect_full_telemetry(db)


@router.get("/developer/metrics/prometheus", response_class=PlainTextResponse)
def get_developer_prometheus_metrics(
    db: Session = Depends(get_db),
    _: User = Depends(require_super_admin),
) -> PlainTextResponse:
    body = render_prometheus_metrics(collect_full_telemetry(db))
    return PlainTextResponse(content=body, media_type="text/plain; version=0.0.4")
