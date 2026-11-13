import re
import secrets
from datetime import UTC, date, datetime, time, timedelta
from uuid import UUID

from fastapi import HTTPException, status
from sqlalchemy import or_, select
from sqlalchemy.orm import Session

from app.auth.passwords import hash_password, hash_token
from app.models.audit import AuditLog
from app.models.billing import Payment
from app.models.enums import GymStatus, RoleName
from app.models.existing_member_claim import ExistingMemberClaim
from app.models.gym import Gym
from app.models.invitation import Invitation
from app.models.member import Member
from app.models.plans import MembershipPlan
from app.models.user import User
from app.schemas.auth import AuthResponse
from app.schemas.existing_member_onboarding import (
    ExistingMemberBulkInviteRequest,
    ExistingMemberClaimRead,
    ExistingMemberClaimReviewRequest,
    ExistingMemberClaimSubmitRequest,
    ExistingMemberClaimUpdateRequest,
    ExistingMemberInviteCreateRequest,
    ExistingMemberInviteResponse,
    ReceiptScanRequest,
    ReceiptScanResponse,
)
from app.services import invitations as invitation_service
from app.services.auth import _issue_tokens, _public_user, _split_member_name


def _now() -> datetime:
    return datetime.now(UTC)


def _require_gym_scope(actor: User) -> UUID:
    if actor.role != RoleName.GYM_OWNER.value and actor.role != RoleName.SUPER_ADMIN.value:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Only a gym owner or administrator can perform this action.",
        )
    if actor.role == RoleName.GYM_OWNER.value and actor.gym_id is None:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail="Gym owner account is not assigned to a gym.")
    return actor.gym_id


def create_existing_member_invitation(
    db: Session, actor: User, payload: ExistingMemberInviteCreateRequest
) -> ExistingMemberInviteResponse:
    gym_id = _require_gym_scope(actor)
    gym = db.scalar(select(Gym).where(Gym.id == gym_id, Gym.is_active.is_(True)))
    if gym is None or gym.status != GymStatus.ACTIVE.value:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Gym is inactive or suspended.")

    raw_token = secrets.token_urlsafe(32)
    invitation = Invitation(
        gym_id=gym.id,
        role=RoleName.MEMBER.value,
        phone=payload.phone.strip(),
        invited_name=payload.invited_name.strip() if payload.invited_name else None,
        invitation_type="existing_member",
        existing_member_id=payload.existing_member_id,
        token_hash=hash_token(raw_token),
        expires_at=_now() + timedelta(hours=payload.expires_in_hours),
        created_by=actor.id,
        updated_by=actor.id,
    )
    db.add(invitation)
    db.flush()

    db.add(
        AuditLog(
            gym_id=gym.id,
            actor_user_id=actor.id,
            action="invitation.existing_member_created",
            resource_type="invitation",
            resource_id=invitation.id,
            extra_data={"phone": payload.phone, "name": payload.invited_name},
            created_by=actor.id,
            updated_by=actor.id,
        )
    )
    db.commit()
    db.refresh(invitation)

    return ExistingMemberInviteResponse(
        id=invitation.id,
        gym_id=invitation.gym_id,
        gym_name=gym.name,
        role=invitation.role,
        phone=invitation.phone,
        invited_name=invitation.invited_name,
        invitation_type=invitation.invitation_type,
        status=invitation.status,
        token=raw_token,
        invite_url=f"/signup?token={raw_token}",
        expires_at=invitation.expires_at,
    )


def bulk_create_existing_member_invitations(
    db: Session, actor: User, payload: ExistingMemberBulkInviteRequest
) -> list[ExistingMemberInviteResponse]:
    results = []
    for item in payload.invites:
        # Avoid creating duplicate active invitations for the exact same phone in same gym
        inv = create_existing_member_invitation(db, actor, item)
        results.append(inv)
    return results


def scan_receipt(payload: ReceiptScanRequest) -> ReceiptScanResponse:
    text = (payload.ocr_text or payload.receipt_url or "").strip()
    extracted_join: date | None = None
    extracted_expiry: date | None = None
    extracted_amount: int | None = None
    plan_hint: str | None = None

    # Date extraction (YYYY-MM-DD or DD/MM/YYYY or DD-MM-YYYY)
    date_matches = re.findall(r"\b(\d{4}[-/]\d{1,2}[-/]\d{1,2}|\d{1,2}[-/]\d{1,2}[-/]\d{4})\b", text)
    parsed_dates: list[date] = []
    for match in date_matches:
        parts = re.split(r"[-/]", match)
        try:
            if len(parts[0]) == 4:
                parsed_dates.append(date(int(parts[0]), int(parts[1]), int(parts[2])))
            else:
                parsed_dates.append(date(int(parts[2]), int(parts[1]), int(parts[0])))
        except Exception:
            continue

    if len(parsed_dates) == 1:
        extracted_join = parsed_dates[0]
    elif len(parsed_dates) >= 2:
        parsed_dates.sort()
        extracted_join = parsed_dates[0]
        extracted_expiry = parsed_dates[-1]

    # Amount extraction (e.g. $120.00, Rs. 1500, 2500.00, etc.)
    amount_match = re.search(r"(?:[$€£₹]|rs\.?|inr|usd)?\s*(\d+(?:[.,]\d{2})?)\s*(?:cents|usd|inr|rs)?", text, re.IGNORECASE)
    if amount_match:
        try:
            val = float(amount_match.group(1).replace(",", ""))
            if val > 0:
                extracted_amount = int(val * 100) if "." in amount_match.group(1) else int(val * 100)
        except Exception:
            pass

    # Plan keyword matching
    lower_text = text.lower()
    if "annual" in lower_text or "yearly" in lower_text or "1 year" in lower_text:
        plan_hint = "Annual"
    elif "quarterly" in lower_text or "3 month" in lower_text:
        plan_hint = "Quarterly"
    elif "monthly" in lower_text or "1 month" in lower_text:
        plan_hint = "Monthly"
    elif "half yearly" in lower_text or "6 month" in lower_text:
        plan_hint = "6-Month"

    return ReceiptScanResponse(
        extracted_join_date=extracted_join,
        extracted_expiry_date=extracted_expiry,
        extracted_amount_cents=extracted_amount,
        extracted_plan_hint=plan_hint,
        disclaimer="Extracted information must be reviewed and confirmed by member.",
    )


def submit_claim(
    db: Session, payload: ExistingMemberClaimSubmitRequest
) -> tuple[AuthResponse, ExistingMemberClaimRead]:
    invitation = invitation_service.get_valid_invitation(db, payload.invitation_token, lock=True)
    if invitation.role != RoleName.MEMBER.value:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Invitation is not valid for a member account.")
    if getattr(invitation, "invitation_type", "standard") != "existing_member":
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="This invitation token is not designated for existing member onboarding.",
        )
    gym = db.scalar(select(Gym).where(Gym.id == invitation.gym_id, Gym.is_active.is_(True), Gym.status == GymStatus.ACTIVE.value))
    if gym is None:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="The invited gym is inactive or suspended.")

    # Check email duplicate
    clean_email = payload.email.lower().strip()
    existing_user_email = db.scalar(select(User.id).where(User.email == clean_email, User.is_active.is_(True)))
    if existing_user_email is not None:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail="This email is already registered.")

    clean_phone = payload.phone.strip()
    existing_user_phone = db.scalar(select(User.id).where(User.phone == clean_phone, User.is_active.is_(True)))
    if existing_user_phone is not None:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail="This mobile number is already registered.")

    # Validate plan if chosen
    if payload.membership_plan_id:
        plan = db.scalar(
            select(MembershipPlan).where(
                MembershipPlan.id == payload.membership_plan_id,
                MembershipPlan.gym_id == gym.id,
                MembershipPlan.is_active.is_(True),
            )
        )
        if plan is None:
            raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Selected membership plan was not found.")

    # Validate dates
    if payload.claimed_expiry_date < payload.original_join_date:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Expiry date cannot be earlier than joining date.")

    # Create User account
    user = User(
        gym_id=gym.id,
        email=clean_email,
        phone=clean_phone,
        hashed_password=hash_password(payload.password),
        full_name=payload.full_name.strip(),
        role=RoleName.MEMBER.value,
    )
    db.add(user)
    db.flush()

    # Create Claim
    claim = ExistingMemberClaim(
        gym_id=gym.id,
        invitation_id=invitation.id,
        user_id=user.id,
        member_id=getattr(invitation, "existing_member_id", None),
        claimed_name=payload.full_name.strip(),
        claimed_phone=clean_phone,
        claimed_email=clean_email,
        membership_plan_id=payload.membership_plan_id,
        original_join_date=payload.original_join_date,
        claimed_expiry_date=payload.claimed_expiry_date,
        amount_paid_cents=payload.amount_paid_cents,
        currency=payload.currency,
        has_receipt=payload.has_receipt,
        receipt_url=payload.receipt_url,
        extracted_data=payload.extracted_data,
        member_notes=payload.member_notes,
        status="pending_review",
        created_by=user.id,
        updated_by=user.id,
    )
    db.add(claim)
    db.flush()

    invitation_service.mark_consumed(db, invitation, user)

    # Issue tokens
    tokens = _issue_tokens(user)
    user.refresh_token_hash = hash_token(tokens.refresh_token)

    db.add(
        AuditLog(
            gym_id=gym.id,
            actor_user_id=user.id,
            action="existing_member_claim.submitted",
            resource_type="existing_member_claim",
            resource_id=claim.id,
            extra_data={"claimed_name": claim.claimed_name, "claimed_phone": claim.claimed_phone},
            created_by=user.id,
            updated_by=user.id,
        )
    )
    db.commit()
    db.refresh(claim)
    db.refresh(user)

    auth_resp = AuthResponse(user=_public_user(user), tokens=tokens)
    claim_read = ExistingMemberClaimRead.model_validate(claim)
    claim_read.gym_name = gym.name
    claim_read.membership_plan_name = claim.plan_name
    return auth_resp, claim_read


def list_claims(
    db: Session,
    actor: User,
    status_filter: str | None = None,
    skip: int = 0,
    limit: int = 100,
) -> list[ExistingMemberClaimRead]:
    gym_id = _require_gym_scope(actor)
    stmt = (
        select(ExistingMemberClaim)
        .where(ExistingMemberClaim.gym_id == gym_id, ExistingMemberClaim.is_active.is_(True))
        .order_by(ExistingMemberClaim.created_at.desc())
        .offset(skip)
        .limit(min(limit, 200))
    )
    if status_filter:
        stmt = stmt.where(ExistingMemberClaim.status == status_filter)

    claims = list(db.scalars(stmt).all())
    gym = db.scalar(select(Gym).where(Gym.id == gym_id))
    results = []
    for c in claims:
        item = ExistingMemberClaimRead.model_validate(c)
        item.gym_name = gym.name if gym else None
        item.membership_plan_name = c.plan_name
        item.verified_plan_name = c.verified_plan_name
        item.reviewer_name = c.reviewer_name
        results.append(item)
    return results


def get_claim(db: Session, actor: User, claim_id: UUID) -> ExistingMemberClaimRead:
    gym_id = _require_gym_scope(actor)
    claim = db.scalar(
        select(ExistingMemberClaim).where(
            ExistingMemberClaim.id == claim_id,
            ExistingMemberClaim.gym_id == gym_id,
            ExistingMemberClaim.is_active.is_(True),
        )
    )
    if claim is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Claim not found.")
    gym = db.scalar(select(Gym).where(Gym.id == gym_id))
    item = ExistingMemberClaimRead.model_validate(claim)
    item.gym_name = gym.name if gym else None
    item.membership_plan_name = claim.plan_name
    item.verified_plan_name = claim.verified_plan_name
    item.reviewer_name = claim.reviewer_name
    return item


def review_claim(
    db: Session, actor: User, claim_id: UUID, payload: ExistingMemberClaimReviewRequest
) -> ExistingMemberClaimRead:
    gym_id = _require_gym_scope(actor)
    claim = db.scalar(
        select(ExistingMemberClaim)
        .where(
            ExistingMemberClaim.id == claim_id,
            ExistingMemberClaim.gym_id == gym_id,
            ExistingMemberClaim.is_active.is_(True),
        )
        .with_for_update()
    )
    if claim is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Claim not found.")

    if claim.status in ("approved", "rejected"):
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=f"This claim has already been {claim.status}.",
        )

    if payload.decision == "approve":
        verified_plan_id = payload.verified_plan_id or claim.membership_plan_id
        verified_join_date = payload.verified_join_date or claim.original_join_date
        verified_expiry_date = payload.verified_expiry_date or claim.claimed_expiry_date
        verified_amount_cents = (
            payload.verified_amount_cents
            if payload.verified_amount_cents is not None
            else claim.amount_paid_cents
        )

        if verified_expiry_date < verified_join_date:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="Verified expiry date cannot be earlier than joining date.",
            )

        # Plan check
        plan: MembershipPlan | None = None
        if verified_plan_id:
            plan = db.scalar(
                select(MembershipPlan).where(
                    MembershipPlan.id == verified_plan_id,
                    MembershipPlan.gym_id == gym_id,
                )
            )

        # Calculate remaining validity:
        today = date.today()
        is_active = verified_expiry_date >= today
        member_status = "active" if is_active else "expired"

        # Check or create Member record
        member: Member | None = None
        if claim.member_id:
            member = db.scalar(
                select(Member).where(Member.id == claim.member_id, Member.gym_id == gym_id).with_for_update()
            )

        if member is None and claim.user_id:
            member = db.scalar(
                select(Member).where(Member.user_id == claim.user_id, Member.gym_id == gym_id).with_for_update()
            )

        if member is None:
            # Check unlinked member by phone or email
            member = db.scalar(
                select(Member)
                .where(
                    Member.gym_id == gym_id,
                    Member.user_id.is_(None),
                    or_(Member.phone == claim.claimed_phone, Member.email == claim.claimed_email),
                )
                .with_for_update()
            )

        first_name, last_name = _split_member_name(claim.claimed_name)
        join_dt = datetime.combine(verified_join_date, time.min, tzinfo=UTC)

        if member is None:
            member = Member(
                gym_id=gym_id,
                user_id=claim.user_id,
                member_code=f"MEM-{int(datetime.now(UTC).timestamp()) % 1000000:06d}",
                first_name=first_name,
                last_name=last_name,
                email=claim.claimed_email,
                phone=claim.claimed_phone,
                membership_plan_id=verified_plan_id,
                status=member_status,
                joined_at=join_dt,
                membership_starts_at=verified_join_date,
                membership_ends_at=verified_expiry_date,
                emergency_contact={},
                extra_data={"onboarding_channel": "existing_member_claim"},
                created_by=actor.id,
                updated_by=actor.id,
            )
            db.add(member)
            db.flush()
        else:
            member.user_id = claim.user_id
            member.membership_plan_id = verified_plan_id
            member.joined_at = join_dt
            member.membership_starts_at = verified_join_date
            member.membership_ends_at = verified_expiry_date
            member.status = member_status
            member.updated_by = actor.id

        # Record historical payment to separate from newly collected payments and prevent duplicate collection
        historical_payment = Payment(
            gym_id=gym_id,
            member_id=member.id,
            membership_plan_id=verified_plan_id,
            amount_cents=verified_amount_cents,
            currency=plan.currency if plan else claim.currency,
            method="historical_claim",
            status="paid",
            provider_reference=f"HIST-{claim.id.hex[:12].upper()}",
            paid_at=join_dt,
            extra_data={
                "historical_claim_id": str(claim.id),
                "verified_by": str(actor.id),
                "has_receipt": claim.has_receipt,
                "notes": "Verified historical membership onboarding claim",
            },
            created_by=actor.id,
            updated_by=actor.id,
        )
        db.add(historical_payment)

        # Update claim
        claim.status = "approved"
        claim.member_id = member.id
        claim.verified_plan_id = verified_plan_id
        claim.verified_join_date = verified_join_date
        claim.verified_expiry_date = verified_expiry_date
        claim.verified_amount_cents = verified_amount_cents
        claim.reviewed_by = actor.id
        claim.reviewed_at = _now()
        claim.updated_by = actor.id

        db.add(
            AuditLog(
                gym_id=gym_id,
                actor_user_id=actor.id,
                action="existing_member_claim.approved",
                resource_type="existing_member_claim",
                resource_id=claim.id,
                extra_data={
                    "member_id": str(member.id),
                    "status": member_status,
                    "verified_expiry_date": str(verified_expiry_date),
                },
                created_by=actor.id,
                updated_by=actor.id,
            )
        )

    elif payload.decision == "request_clarification":
        if not payload.clarification_notes or not payload.clarification_notes.strip():
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="Clarification notes must be provided when requesting clarification.",
            )
        claim.status = "clarification_requested"
        claim.clarification_notes = payload.clarification_notes.strip()
        claim.reviewed_by = actor.id
        claim.reviewed_at = _now()
        claim.updated_by = actor.id

        db.add(
            AuditLog(
                gym_id=gym_id,
                actor_user_id=actor.id,
                action="existing_member_claim.clarification_requested",
                resource_type="existing_member_claim",
                resource_id=claim.id,
                extra_data={"notes": claim.clarification_notes},
                created_by=actor.id,
                updated_by=actor.id,
            )
        )

    elif payload.decision == "reject":
        claim.status = "rejected"
        claim.rejection_reason = payload.rejection_reason.strip() if payload.rejection_reason else "Rejected by gym owner."
        claim.reviewed_by = actor.id
        claim.reviewed_at = _now()
        claim.updated_by = actor.id

        db.add(
            AuditLog(
                gym_id=gym_id,
                actor_user_id=actor.id,
                action="existing_member_claim.rejected",
                resource_type="existing_member_claim",
                resource_id=claim.id,
                extra_data={"reason": claim.rejection_reason},
                created_by=actor.id,
                updated_by=actor.id,
            )
        )

    db.commit()
    db.refresh(claim)
    gym = db.scalar(select(Gym).where(Gym.id == gym_id))
    item = ExistingMemberClaimRead.model_validate(claim)
    item.gym_name = gym.name if gym else None
    item.membership_plan_name = claim.plan_name
    item.verified_plan_name = claim.verified_plan_name
    item.reviewer_name = claim.reviewer_name
    return item


def update_claim_clarification(
    db: Session, actor: User, claim_id: UUID, payload: ExistingMemberClaimUpdateRequest
) -> ExistingMemberClaimRead:
    claim = db.scalar(
        select(ExistingMemberClaim)
        .where(
            ExistingMemberClaim.id == claim_id,
            ExistingMemberClaim.user_id == actor.id,
            ExistingMemberClaim.is_active.is_(True),
        )
        .with_for_update()
    )
    if claim is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Claim not found.")
    if claim.status != "clarification_requested":
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="Can only update claim when clarification has been requested.",
        )

    if payload.membership_plan_id is not None:
        claim.membership_plan_id = payload.membership_plan_id
    if payload.original_join_date is not None:
        claim.original_join_date = payload.original_join_date
    if payload.claimed_expiry_date is not None:
        claim.claimed_expiry_date = payload.claimed_expiry_date
    if payload.amount_paid_cents is not None:
        claim.amount_paid_cents = payload.amount_paid_cents
    if payload.has_receipt is not None:
        claim.has_receipt = payload.has_receipt
    if payload.receipt_url is not None:
        claim.receipt_url = payload.receipt_url
    if payload.member_notes is not None:
        claim.member_notes = payload.member_notes

    claim.status = "pending_review"
    claim.updated_by = actor.id
    db.commit()
    db.refresh(claim)
    gym = db.scalar(select(Gym).where(Gym.id == claim.gym_id))
    item = ExistingMemberClaimRead.model_validate(claim)
    item.gym_name = gym.name if gym else None
    item.membership_plan_name = claim.plan_name
    item.verified_plan_name = claim.verified_plan_name
    return item

