from datetime import UTC, datetime
import re
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Query, status
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.database.session import get_db
from app.dependencies.permissions import require_permission
from app.models.enums import PermissionCode, RoleName
from app.models.existing_member_claim import ExistingMemberClaim
from app.models.invitation import Invitation
from app.models.member import Member
from app.models.member_inquiry import MemberInquiry
from app.models.user import User
from app.services.member_inquiries import validate_plan
from app.schemas.member_inquiry import (
    InquiryOnboardingStage,
    MemberInquiryCount,
    MemberInquiryCreate,
    MemberInquiryRead,
    MemberInquiryUpdate,
)

router = APIRouter(prefix="/member-inquiries", tags=["member-inquiries"])


def _gym_id(user: User) -> UUID:
    if user.gym_id is None:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="User is not linked to a gym.")
    return user.gym_id


def _normalize_phone_key(phone: str | None) -> str | None:
    if not phone:
        return None
    digits = re.sub(r"\D", "", phone)
    if len(digits) < 7:
        return None
    return digits[-10:] if len(digits) >= 10 else digits


def _normalize_email_key(email: str | None) -> str | None:
    if not email:
        return None
    cleaned = email.strip().lower()
    return cleaned or None


def _as_utc(value: datetime | None) -> datetime | None:
    if value is None:
        return None
    return value if value.tzinfo is not None else value.replace(tzinfo=UTC)


def _enrich_inquiries(db: Session, gym_id: UUID, items: list[MemberInquiry]) -> list[MemberInquiryRead]:
    if not items:
        return []

    now = datetime.now(UTC)
    invitations = list(
        db.scalars(
            select(Invitation)
            .where(
                Invitation.gym_id == gym_id,
                Invitation.role == RoleName.MEMBER.value,
            )
            .order_by(Invitation.created_at.desc())
        ).all()
    )
    claims = list(
        db.scalars(
            select(ExistingMemberClaim)
            .where(
                ExistingMemberClaim.gym_id == gym_id,
                ExistingMemberClaim.is_active.is_(True),
            )
            .order_by(ExistingMemberClaim.created_at.desc())
        ).all()
    )
    members = list(
        db.scalars(
            select(Member)
            .where(
                Member.gym_id == gym_id,
                Member.is_active.is_(True),
            )
            .order_by(Member.created_at.desc())
        ).all()
    )

    inv_by_phone: dict[str, Invitation] = {}
    inv_by_email: dict[str, Invitation] = {}
    for inv in invitations:
        pk = _normalize_phone_key(inv.phone)
        if pk and pk not in inv_by_phone:
            inv_by_phone[pk] = inv
        ek = _normalize_email_key(inv.email)
        if ek and ek not in inv_by_email:
            inv_by_email[ek] = inv

    claim_by_inv_id: dict[UUID, ExistingMemberClaim] = {}
    claim_by_phone: dict[str, ExistingMemberClaim] = {}
    claim_by_email: dict[str, ExistingMemberClaim] = {}
    for claim in claims:
        if claim.invitation_id and claim.invitation_id not in claim_by_inv_id:
            claim_by_inv_id[claim.invitation_id] = claim
        pk = _normalize_phone_key(claim.claimed_phone)
        if pk and pk not in claim_by_phone:
            claim_by_phone[pk] = claim
        ek = _normalize_email_key(claim.claimed_email)
        if ek and ek not in claim_by_email:
            claim_by_email[ek] = claim

    member_by_id: dict[UUID, Member] = {m.id: m for m in members}
    member_by_phone: dict[str, Member] = {}
    member_by_email: dict[str, Member] = {}
    for member in members:
        pk = _normalize_phone_key(member.phone)
        if pk and pk not in member_by_phone:
            member_by_phone[pk] = member
        ek = _normalize_email_key(member.email)
        if ek and ek not in member_by_email:
            member_by_email[ek] = member

    enriched: list[MemberInquiryRead] = []
    for item in items:
        base = MemberInquiryRead.model_validate(item, from_attributes=True)
        pk = _normalize_phone_key(item.phone)
        ek = _normalize_email_key(item.email)

        inv = (inv_by_phone.get(pk) if pk else None) or (inv_by_email.get(ek) if ek else None)
        claim = (
            (claim_by_inv_id.get(inv.id) if inv else None)
            or (claim_by_phone.get(pk) if pk else None)
            or (claim_by_email.get(ek) if ek else None)
        )
        member = (
            (member_by_id.get(claim.member_id) if claim and claim.member_id else None)
            or (member_by_phone.get(pk) if pk else None)
            or (member_by_email.get(ek) if ek else None)
        )

        effective_inv_status: str | None = None
        if inv is not None:
            effective_inv_status = inv.status
            exp_utc = _as_utc(inv.expires_at)
            if effective_inv_status == "active" and exp_utc is not None and exp_utc <= now:
                effective_inv_status = "expired"

        has_unapproved_claim = bool(
            claim is not None and claim.status in {"pending_review", "clarification_requested", "rejected"}
        )
        member_is_activated = bool(
            member is not None
            and str(getattr(member, "status", "")).strip().lower()
            not in {"pending_payment", "pending_approval", "pending"}
        )
        member_joined = bool(
            member_is_activated
            or (claim is not None and claim.status == "approved")
            or (not has_unapproved_claim and inv is not None and effective_inv_status == "used" and member is None)
        )
        joined_at = (
            (member.joined_at or member.created_at)
            if member is not None
            else (
                claim.reviewed_at
                if claim is not None and claim.status == "approved"
                else (inv.used_at if inv is not None and effective_inv_status == "used" else None)
            )
        )

        stage: InquiryOnboardingStage
        if member_joined:
            stage = "joined"
        elif claim is not None and claim.status == "pending_review":
            stage = "claim_pending"
        elif claim is not None and claim.status == "clarification_requested":
            stage = "claim_clarification"
        elif claim is not None and claim.status == "rejected":
            stage = "claim_rejected"
        elif inv is not None:
            stage = "invitation_sent"
        else:
            stage = "not_invited"

        enriched.append(
            base.model_copy(
                update={
                    "invitation_sent": inv is not None,
                    "invitation_id": inv.id if inv else None,
                    "invitation_status": effective_inv_status,
                    "invitation_sent_at": inv.created_at if inv else None,
                    "invitation_expires_at": inv.expires_at if inv else None,
                    "claim_id": claim.id if claim else None,
                    "claim_status": claim.status if claim else None,
                    "claim_submitted_at": claim.created_at if claim else None,
                    "member_id": member.id if member else (claim.member_id if claim else None),
                    "member_joined": member_joined,
                    "member_joined_at": joined_at,
                    "onboarding_stage": stage,
                }
            )
        )
    return enriched


def _read(item: MemberInquiry) -> MemberInquiryRead:
    return MemberInquiryRead.model_validate(item, from_attributes=True)


@router.get("/count", response_model=MemberInquiryCount)
def open_count(
    db: Session = Depends(get_db),
    user: User = Depends(require_permission(PermissionCode.MANAGE_MEMBERS)),
) -> MemberInquiryCount:
    gym_id = _gym_id(user)
    count = db.scalar(
        select(func.count(MemberInquiry.id)).where(
            MemberInquiry.gym_id == gym_id,
            MemberInquiry.is_active.is_(True),
            MemberInquiry.status == "new",
        )
    )
    return MemberInquiryCount(count=int(count or 0))


@router.get("", response_model=list[MemberInquiryRead])
def list_inquiries(
    status_filter: str | None = Query(default=None, alias="status"),
    db: Session = Depends(get_db),
    user: User = Depends(require_permission(PermissionCode.MANAGE_MEMBERS)),
) -> list[MemberInquiryRead]:
    gym_id = _gym_id(user)
    statement = select(MemberInquiry).where(MemberInquiry.gym_id == gym_id, MemberInquiry.is_active.is_(True))
    if status_filter:
        statement = statement.where(MemberInquiry.status == status_filter)
    rows = list(db.scalars(statement.order_by(MemberInquiry.created_at.desc())).all())
    return _enrich_inquiries(db, gym_id, rows)


@router.get("/{inquiry_id}", response_model=MemberInquiryRead)
def get_inquiry(
    inquiry_id: UUID,
    db: Session = Depends(get_db),
    user: User = Depends(require_permission(PermissionCode.MANAGE_MEMBERS)),
) -> MemberInquiryRead:
    gym_id = _gym_id(user)
    item = db.scalar(
        select(MemberInquiry).where(
            MemberInquiry.id == inquiry_id,
            MemberInquiry.gym_id == gym_id,
            MemberInquiry.is_active.is_(True),
        )
    )
    if item is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Member inquiry was not found.")
    return _enrich_inquiries(db, gym_id, [item])[0]


@router.post("", response_model=MemberInquiryRead, status_code=status.HTTP_201_CREATED)
def create_inquiry(
    payload: MemberInquiryCreate,
    db: Session = Depends(get_db),
    user: User = Depends(require_permission(PermissionCode.MANAGE_MEMBERS)),
) -> MemberInquiryRead:
    gym_id = _gym_id(user)
    validate_plan(db, gym_id, payload.interested_plan_id)
    item = MemberInquiry(gym_id=gym_id, source="staff", created_by=user.id, updated_by=user.id, **payload.model_dump())
    db.add(item)
    db.commit()
    db.refresh(item)
    return _enrich_inquiries(db, gym_id, [item])[0]


@router.patch("/{inquiry_id}", response_model=MemberInquiryRead)
def update_inquiry(
    inquiry_id: UUID,
    payload: MemberInquiryUpdate,
    db: Session = Depends(get_db),
    user: User = Depends(require_permission(PermissionCode.MANAGE_MEMBERS)),
) -> MemberInquiryRead:
    gym_id = _gym_id(user)
    item = db.scalar(select(MemberInquiry).where(MemberInquiry.id == inquiry_id, MemberInquiry.gym_id == gym_id, MemberInquiry.is_active.is_(True)))
    if item is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Member inquiry was not found.")
    for field, value in payload.model_dump(exclude_unset=True).items():
        setattr(item, field, value)
    item.updated_by = user.id
    db.commit()
    db.refresh(item)
    return _enrich_inquiries(db, gym_id, [item])[0]
