"""Tenant-scoped gym QR checkout with owner verification."""
from datetime import UTC, date, datetime, timedelta
from typing import Literal
from uuid import UUID, uuid4
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError
import re
from fastapi import APIRouter, Depends, HTTPException, Request
from pydantic import BaseModel, Field, field_validator, model_validator
from sqlalchemy import select
from sqlalchemy.orm import Session
from app.api.v1.member import _get_current_member
from app.database.session import get_db
from app.dependencies.permissions import require_member, require_permission
from app.dependencies.tenant import get_current_gym_id
from app.models.billing import Payment
from app.models.enums import PermissionCode
from app.models.existing_member_claim import ExistingMemberClaim
from app.models.gym import Gym
from app.models.member import Member
from app.models.plans import MembershipPlan
from app.models.user import User
from app.services.notification_service import (
    notify_payment_approval_requested,
    publish_notifications_live,
)
from app.services.payment_qr import read_payment_qr, validate_uploaded_qr

router = APIRouter(prefix="/membership-checkout", tags=["membership checkout"])

class QrSettings(BaseModel):
    payee_name: str = Field(default="", max_length=120)
    upi_id: str = Field(default="", max_length=180)
    qr_image_url: str = Field(default="", max_length=700_050)
    enabled: bool = False

    @field_validator("payee_name", "upi_id", "qr_image_url", mode="before")
    @classmethod
    def trim(cls, value):
        return value.strip() if isinstance(value, str) else value

    @field_validator("upi_id")
    @classmethod
    def upi(cls, value):
        if value and not re.fullmatch(r"[a-zA-Z0-9._-]+@[a-zA-Z0-9.-]+", value):
            raise ValueError("Enter a valid UPI ID")
        return value

    @field_validator("qr_image_url")
    @classmethod
    def image(cls, value):
        if value.startswith("data:"):
            validate_uploaded_qr(value)
            return value
        if value and not value.startswith("https://"):
            raise ValueError("QR image must use an HTTPS URL")
        return value

    @model_validator(mode="after")
    def matching_recipient(self):
        if self.qr_image_url.startswith("data:"):
            details = validate_uploaded_qr(self.qr_image_url)
            if self.upi_id and self.upi_id.lower() != details["upi_id"].lower():
                raise ValueError("The UPI ID must match the uploaded QR recipient.")
            self.upi_id = details["upi_id"]
        return self

class QrUpload(BaseModel):
    image_base64: str = Field(min_length=1, max_length=700_000)

class CheckoutRequest(BaseModel):
    plan_uuid: UUID
    method: Literal["manual_qr"]
    quoted_amount_cents: int = Field(gt=0)
    quoted_currency: str = Field(min_length=3, max_length=3)
    transaction_reference: str = Field(default="", max_length=180)

class ReviewRequest(BaseModel):
    decision: Literal["approve", "reject"]
    note: str = Field(default="", max_length=500)
    verified_reference: str = Field(default="", max_length=180)
    verified_amount_cents: int | None = Field(default=None, gt=0)
    start_date: date | None = None

def gym_or_404(db, gym_id, lock=False):
    statement = select(Gym).where(Gym.id == gym_id, Gym.is_active.is_(True))
    gym = db.scalar(statement.with_for_update() if lock else statement)
    if gym is None:
        raise HTTPException(404, "Gym not found")
    return gym

def config_response(gym):
    config = QrSettings.model_validate((gym.settings or {}).get("membership_payment_qr", {}))
    return config.model_dump()

REVIEWABLE_METHODS = ("manual_qr", "invitation_checkout")


def payment_response(payment):
    data = payment.extra_data or {}
    return {
        "id": str(payment.id),
        "member_id": str(payment.member_id),
        "plan_uuid": str(payment.membership_plan_id) if payment.membership_plan_id else "",
        "plan_name": data.get("plan_name", "Membership"),
        "member_name": payment.member_name,
        "amount_cents": payment.amount_cents,
        "currency": payment.currency,
        "status": payment.status,
        "method": payment.method,
        "request_type": "upi_qr" if payment.method == "manual_qr" else "new_member_approval",
        "requires_reference_match": payment.method == "manual_qr",
        "claim_id": data.get("claim_id"),
        "transaction_reference": payment.provider_reference,
        "review_note": data.get("review_note"),
        "start_date": data.get("start_date"),
        "expiry_date": data.get("expiry_date"),
        "created_at": payment.created_at.isoformat() if getattr(payment, "created_at", None) else None,
    }


def _sync_pending_onboarding_payments(db: Session, gym_id: UUID) -> None:
    """Materialize pending approval payment rows for any pending_payment member missing one."""
    pending_members = list(
        db.scalars(
            select(Member).where(
                Member.gym_id == gym_id,
                Member.is_active.is_(True),
                Member.status == "pending_payment",
            )
        ).all()
    )
    if not pending_members:
        return

    gym = db.scalar(select(Gym).where(Gym.id == gym_id, Gym.is_active.is_(True)))
    gym_tz = getattr(gym, "timezone", None) or "UTC"
    created_any = False

    for member in pending_members:
        existing_review_payment = db.scalar(
            select(Payment.id).where(
                Payment.gym_id == gym_id,
                Payment.member_id == member.id,
                Payment.is_active.is_(True),
                Payment.method.in_(REVIEWABLE_METHODS),
                Payment.status.in_(("pending", "failed")),
            )
        )
        if existing_review_payment is not None:
            continue

        claim = None
        if member.user_id is not None:
            claim = db.scalar(
                select(ExistingMemberClaim)
                .where(
                    ExistingMemberClaim.gym_id == gym_id,
                    ExistingMemberClaim.user_id == member.user_id,
                    ExistingMemberClaim.is_active.is_(True),
                    ExistingMemberClaim.status.in_(("pending_review", "clarification_requested")),
                )
                .order_by(ExistingMemberClaim.created_at.desc())
            )

        plan_id = member.membership_plan_id or (claim.membership_plan_id if claim else None)
        if plan_id is None:
            continue
        plan = db.scalar(
            select(MembershipPlan).where(
                MembershipPlan.id == plan_id,
                MembershipPlan.gym_id == gym_id,
                MembershipPlan.is_active.is_(True),
            )
        )
        if plan is None:
            continue

        amount_cents = (
            claim.amount_paid_cents
            if claim is not None and (claim.amount_paid_cents or 0) > 0
            else plan.price_cents
        )
        extra = {
            "source": "member_onboarding",
            "plan_name": plan.name,
            "duration_days": plan.duration_days,
            "gym_timezone": gym_tz,
        }
        if claim is not None:
            extra["claim_id"] = str(claim.id)

        db.add(
            Payment(
                id=uuid4(),
                gym_id=gym_id,
                member_id=member.id,
                membership_plan_id=plan.id,
                amount_cents=amount_cents,
                currency=plan.currency,
                method="invitation_checkout",
                status="pending",
                provider_reference=f"ONB-{(claim.id if claim else member.id).hex[:10].upper()}",
                extra_data=extra,
                created_by=member.user_id,
                updated_by=member.user_id,
            )
        )
        created_any = True

    if created_any:
        db.commit()

def activate(db, payment, actor_id=None, start_date_override: date | None = None):
    if payment.status == "paid":
        return
    if payment.status != "pending":
        raise HTTPException(409, "This payment has already been reviewed.")
    member = db.scalar(select(Member).where(Member.id == payment.member_id,
        Member.gym_id == payment.gym_id, Member.is_active.is_(True)).with_for_update().execution_options(populate_existing=True))
    if member is None:
        raise HTTPException(404, "Member not found")
    days = int((payment.extra_data or {}).get("duration_days", 0))
    if days <= 0 and payment.membership_plan_id is not None:
        plan_obj = db.scalar(
            select(MembershipPlan).where(
                MembershipPlan.id == payment.membership_plan_id,
                MembershipPlan.gym_id == payment.gym_id,
            )
        )
        if plan_obj is not None and plan_obj.duration_days > 0:
            days = int(plan_obj.duration_days)
    if days <= 0:
        raise HTTPException(409, "Payment has no valid membership duration")
    try:
        zone = ZoneInfo((payment.extra_data or {}).get("gym_timezone", "UTC"))
    except (ZoneInfoNotFoundError, ValueError, TypeError):
        zone = UTC
    today = datetime.now(zone).date()
    renewing = (
        start_date_override is None
        and member.membership_plan_id == payment.membership_plan_id
        and member.membership_ends_at
        and member.membership_ends_at >= today
    )
    start = start_date_override if start_date_override is not None else (
        member.membership_ends_at + timedelta(days=1) if renewing else today
    )
    end = start + timedelta(days=days - 1)
    if not renewing:
        member.membership_starts_at = start
    member.membership_ends_at = end
    member.membership_plan_id = payment.membership_plan_id
    member.status = "active"
    member.updated_by = actor_id
    payment.status = "paid"
    payment.paid_at = datetime.now(UTC)
    payment.updated_by = actor_id
    payment.extra_data = {**payment.extra_data, "start_date": start.isoformat(), "expiry_date": end.isoformat()}

    # Supersede any other redundant pending onboarding placeholder for the same member
    stale_placeholders = list(
        db.scalars(
            select(Payment).where(
                Payment.gym_id == payment.gym_id,
                Payment.member_id == payment.member_id,
                Payment.id != payment.id,
                Payment.is_active.is_(True),
                Payment.method == "invitation_checkout",
                Payment.status == "pending",
            )
        ).all()
    )
    for stale in stale_placeholders:
        stale.is_active = False
        stale.updated_by = actor_id

    # Auto-approve any pending onboarding claim for this member so Inquiries & Member Claims stay in sync
    if member.user_id is not None:
        pending_claims = list(
            db.scalars(
                select(ExistingMemberClaim).where(
                    ExistingMemberClaim.gym_id == payment.gym_id,
                    ExistingMemberClaim.user_id == member.user_id,
                    ExistingMemberClaim.is_active.is_(True),
                    ExistingMemberClaim.status.in_(("pending_review", "clarification_requested")),
                )
            ).all()
        )
        now_utc = datetime.now(UTC)
        for claim in pending_claims:
            claim.status = "approved"
            claim.member_id = member.id
            claim.verified_plan_id = payment.membership_plan_id
            claim.verified_join_date = start
            claim.verified_expiry_date = end
            claim.verified_amount_cents = payment.amount_cents
            claim.reviewed_by = actor_id
            claim.reviewed_at = now_utc
            claim.updated_by = actor_id

@router.get("/settings")
def owner_settings(db: Session = Depends(get_db), gym_id: UUID = Depends(get_current_gym_id),
    user: User = Depends(require_permission(PermissionCode.MANAGE_PAYMENTS))):
    return config_response(gym_or_404(db, gym_id))

@router.post("/settings/qr-image")
def upload_qr(payload: QrUpload, gym_id: UUID = Depends(get_current_gym_id),
    user: User = Depends(require_permission(PermissionCode.CONFIGURE_GYM))):
    try:
        return read_payment_qr(payload.image_base64)
    except ValueError as error:
        raise HTTPException(422, str(error)) from error

@router.put("/settings")
def save_settings(payload: QrSettings, db: Session = Depends(get_db), gym_id: UUID = Depends(get_current_gym_id),
    user: User = Depends(require_permission(PermissionCode.CONFIGURE_GYM))):
    if payload.enabled and (not payload.payee_name or not (payload.upi_id or payload.qr_image_url)):
        raise HTTPException(422, "Add a payee name and a UPI ID or QR image before enabling payments.")
    gym = gym_or_404(db, gym_id, True)
    gym.settings = {**(gym.settings or {}), "membership_payment_qr": payload.model_dump()}
    gym.updated_by = user.id
    db.commit()
    return config_response(gym)

@router.get("/member")
def member_checkout(db: Session = Depends(get_db), user: User = Depends(require_member)):
    member = _get_current_member(db, user)
    payments = db.scalars(select(Payment).where(Payment.gym_id == member.gym_id,
        Payment.member_id == member.id, Payment.is_active.is_(True),
        Payment.method.in_(REVIEWABLE_METHODS)).order_by(Payment.created_at.desc()).limit(50)).all()
    return {"settings": config_response(gym_or_404(db, member.gym_id)), "payments": [payment_response(p) for p in payments]}

@router.post("/member", status_code=201)
def submit_checkout(
    payload: CheckoutRequest,
    db: Session = Depends(get_db),
    user: User = Depends(require_member),
    request: Request = None,
):
    member = _get_current_member(db, user)
    gym = gym_or_404(db, member.gym_id, True)
    plan = db.scalar(select(MembershipPlan).where(MembershipPlan.id == payload.plan_uuid,
        MembershipPlan.gym_id == member.gym_id, MembershipPlan.is_active.is_(True)))
    if plan is None:
        raise HTTPException(404, "Plan not available at your gym")
    if plan.price_cents <= 0 or plan.duration_days <= 0:
        raise HTTPException(409, "Contact your gym to activate this plan.")
    if payload.quoted_amount_cents != plan.price_cents or payload.quoted_currency != plan.currency:
        raise HTTPException(409, "The plan price has changed. Refresh the plan before paying or contact the gym if you already paid.")
    if plan.currency != "INR":
        raise HTTPException(409, "UPI QR payments require a plan priced in INR. Contact your gym for other payment options.")
    if not config_response(gym)["enabled"]:
        raise HTTPException(409, "QR payments are not enabled by your gym.")
    reference = payload.transaction_reference.strip().upper()
    if not re.fullmatch(r"[A-Z0-9-]{6,180}", reference):
        raise HTTPException(422, "Enter the transaction reference from your payment app (at least 6 letters or digits).")
    existing = db.scalar(select(Payment).where(Payment.gym_id == member.gym_id, Payment.provider_reference == reference))
    if existing:
        if existing.member_id == member.id and existing.membership_plan_id == plan.id and existing.status != "failed":
            return payment_response(existing)
        raise HTTPException(409, "That transaction reference has already been submitted.")
    existing = db.scalar(select(Payment).where(Payment.gym_id == member.gym_id, Payment.member_id == member.id,
        Payment.membership_plan_id == plan.id, Payment.method == payload.method,
        Payment.status == "pending", Payment.is_active.is_(True)))
    if existing:
        if payload.method == "manual_qr" and existing.provider_reference != reference:
            raise HTTPException(409, "A payment for this plan is already awaiting review. Contact your gym before paying again.")
        return payment_response(existing)
    # Supersede any pending onboarding placeholder for this member so only the submitted QR payment is reviewed
    old_placeholders = list(
        db.scalars(
            select(Payment).where(
                Payment.gym_id == member.gym_id,
                Payment.member_id == member.id,
                Payment.method == "invitation_checkout",
                Payment.status == "pending",
                Payment.is_active.is_(True),
            )
        ).all()
    )
    for old in old_placeholders:
        old.is_active = False
        old.updated_by = user.id

    payment = Payment(id=uuid4(), gym_id=member.gym_id, member_id=member.id, membership_plan_id=plan.id,
        amount_cents=plan.price_cents, currency=plan.currency, method=payload.method, status="pending",
        provider_reference=reference, created_by=user.id, updated_by=user.id,
        extra_data={"source": "member_checkout", "plan_name": plan.name, "duration_days": plan.duration_days,
            "gym_timezone": getattr(gym, "timezone", None) or "UTC"})
    db.add(payment)
    member_full_name = f"{getattr(member, 'first_name', '')} {getattr(member, 'last_name', '')}".strip() or getattr(user, "full_name", "Member")
    recipient_ids = notify_payment_approval_requested(
        db,
        gym_id=member.gym_id,
        member_name=member_full_name,
        plan_name=plan.name,
        amount_cents=plan.price_cents,
        currency=plan.currency,
        payment_id=payment.id,
        reference=reference,
        source="manual_qr",
        actor_id=user.id,
    )
    db.commit()
    db.refresh(payment)
    publish_notifications_live(request, recipient_ids)
    return payment_response(payment)

@router.post("/member/{payment_id}/check")
def check_payment(payment_id: UUID, db: Session = Depends(get_db), user: User = Depends(require_member)):
    member = _get_current_member(db, user)
    payment = db.scalar(select(Payment).where(Payment.id == payment_id, Payment.gym_id == member.gym_id,
        Payment.member_id == member.id, Payment.is_active.is_(True)).with_for_update())
    if payment is None:
        raise HTTPException(404, "Payment not found")
    db.commit()
    return payment_response(payment)

@router.get("/reviews")
def reviews(db: Session = Depends(get_db), gym_id: UUID = Depends(get_current_gym_id),
    user: User = Depends(require_permission(PermissionCode.MANAGE_PAYMENTS))):
    _sync_pending_onboarding_payments(db, gym_id)
    payments = db.scalars(select(Payment).where(Payment.gym_id == gym_id, Payment.is_active.is_(True),
        Payment.method.in_(REVIEWABLE_METHODS), Payment.status == "pending").order_by(Payment.created_at.desc())).all()
    return [payment_response(p) for p in payments]

@router.post("/reviews/{payment_id}")
def review(payment_id: UUID, payload: ReviewRequest, db: Session = Depends(get_db),
    gym_id: UUID = Depends(get_current_gym_id), user: User = Depends(require_permission(PermissionCode.MANAGE_PAYMENTS))):
    payment = db.scalar(select(Payment).where(Payment.id == payment_id, Payment.gym_id == gym_id,
        Payment.is_active.is_(True), Payment.method.in_(REVIEWABLE_METHODS)).with_for_update())
    if payment is None:
        raise HTTPException(404, "Payment not found")
    if payment.status != "pending":
        raise HTTPException(409, "This payment has already been reviewed.")
    verified_ref = payload.verified_reference.strip().upper()
    verified_amount = payload.verified_amount_cents
    if payload.decision == "approve":
        if payment.method == "manual_qr":
            if (verified_ref != (payment.provider_reference or "").strip().upper()
                or not verified_ref
                or verified_amount != payment.amount_cents):
                raise HTTPException(422, "Enter the matching bank transaction reference and received amount before approving.")
        else:
            if verified_amount is not None and verified_amount != payment.amount_cents:
                raise HTTPException(422, "Received amount must match the selected plan price before approving.")
            verified_amount = verified_amount if verified_amount is not None else payment.amount_cents
            if verified_ref:
                payment.provider_reference = verified_ref
            else:
                verified_ref = (payment.provider_reference or "").strip().upper()
        activate(db, payment, user.id, start_date_override=payload.start_date)
    else:
        payment.status = "failed"
        claim_id_raw = (payment.extra_data or {}).get("claim_id")
        if claim_id_raw:
            try:
                linked_claim = db.scalar(
                    select(ExistingMemberClaim).where(
                        ExistingMemberClaim.id == UUID(str(claim_id_raw)),
                        ExistingMemberClaim.gym_id == gym_id,
                        ExistingMemberClaim.is_active.is_(True),
                        ExistingMemberClaim.status.in_(("pending_review", "clarification_requested")),
                    )
                )
                if linked_claim is not None:
                    linked_claim.status = "rejected"
                    linked_claim.rejection_reason = payload.note.strip() or "Payment request rejected by gym."
                    linked_claim.reviewed_by = user.id
                    linked_claim.reviewed_at = datetime.now(UTC)
                    linked_claim.updated_by = user.id
            except (ValueError, TypeError):
                pass
    payment.updated_by = user.id
    payment.extra_data = {
        **(payment.extra_data or {}),
        "review_note": payload.note.strip(),
        "reviewed_by": str(user.id),
        "reviewed_at": datetime.now(UTC).isoformat(),
        "verified_reference": verified_ref,
        "verified_amount_cents": verified_amount,
    }
    db.commit()
    return payment_response(payment)

