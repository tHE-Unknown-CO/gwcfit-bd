import secrets
from datetime import UTC, datetime, timedelta

from fastapi import HTTPException, status
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.auth.passwords import hash_token
from app.models.audit import AuditLog
from app.models.enums import GymStatus, InvitationStatus, RoleName
from app.models.gym import Gym
from app.models.invitation import Invitation
from app.models.plans import MembershipPlan
from app.models.user import User
from app.schemas.invitation import (
    InvitationCreateRequest,
    InvitationCreated,
    InvitationPlanItem,
    InvitationRead,
    InvitationValidation,
)

GYM_INVITABLE_ROLES = {
    RoleName.TRAINER,
    RoleName.RECEPTIONIST,
    RoleName.MEMBER,
}
GYM_INVITATION_MANAGER_ROLES = {
    RoleName.GYM_OWNER,
    RoleName.RECEPTIONIST,
}
_GYM_INVITABLE_ROLE_VALUES = {role.value for role in GYM_INVITABLE_ROLES}
_VALID_ROLE_VALUES = [role.value for role in RoleName]


def _now() -> datetime:
    return datetime.now(UTC)


def _fail(detail: str, code: int = status.HTTP_400_BAD_REQUEST) -> None:
    raise HTTPException(status_code=code, detail=detail)


def _active_gym(db: Session, gym_id) -> Gym:
    gym = db.scalar(select(Gym).where(Gym.id == gym_id, Gym.is_active.is_(True)))
    if gym is None:
        _fail("Gym was not found.", status.HTTP_404_NOT_FOUND)
    if gym.status != GymStatus.ACTIVE.value:
        _fail("Invitations are disabled while this gym is suspended.", status.HTTP_403_FORBIDDEN)
    return gym


def _normalize_status(invitation: Invitation) -> None:
    if invitation.status == InvitationStatus.ACTIVE.value and invitation.expires_at <= _now():
        invitation.status = InvitationStatus.EXPIRED.value
        invitation.is_active = False


def _read(invitation: Invitation) -> InvitationRead:
    return InvitationRead(
        id=invitation.id,
        gym_id=invitation.gym_id,
        gym_name=invitation.gym.name if invitation.gym else None,
        role=RoleName(invitation.role),
        email=invitation.email,
        phone=getattr(invitation, "phone", None),
        invited_name=getattr(invitation, "invited_name", None),
        invitation_type=getattr(invitation, "invitation_type", None) or "standard",
        existing_member_id=getattr(invitation, "existing_member_id", None),
        status=InvitationStatus(invitation.status),
        expires_at=invitation.expires_at,
        use_count=invitation.use_count,
        max_uses=invitation.max_uses,
        created_at=invitation.created_at,
        created_by=invitation.created_by,
        used_at=invitation.used_at,
        used_by=invitation.used_by,
        # Raw invitation tokens are returned only once by the create/reissue endpoints.
        # List/read responses deliberately never re-expose bearer credentials.
        token=None,
    )


def _audit(db: Session, invitation: Invitation, actor_id, action: str) -> None:
    db.add(
        AuditLog(
            gym_id=invitation.gym_id,
            actor_user_id=actor_id,
            action=action,
            resource_type="invitation",
            resource_id=invitation.id,
            extra_data={"role": invitation.role, "email": invitation.email},
            created_by=actor_id,
            updated_by=actor_id,
        )
    )


def _can_manage_invitation(actor: User, invitation: Invitation) -> bool:
    actor_role = RoleName(actor.role)
    if actor_role == RoleName.SUPER_ADMIN:
        return True
    if actor.gym_id is None or actor.gym_id != invitation.gym_id:
        return False
    if actor_role == RoleName.GYM_OWNER:
        return True
    if actor_role == RoleName.RECEPTIONIST:
        return invitation.role in _GYM_INVITABLE_ROLE_VALUES
    return False


def create_invitation(db: Session, actor: User, payload: InvitationCreateRequest) -> InvitationCreated:
    actor_role = RoleName(actor.role)
    if actor_role == RoleName.SUPER_ADMIN:
        if payload.role != RoleName.GYM_OWNER:
            _fail("Application owners can only invite gym owners.", status.HTTP_403_FORBIDDEN)
        gym = None
    elif actor_role in GYM_INVITATION_MANAGER_ROLES:
        if payload.role not in GYM_INVITABLE_ROLES:
            _fail("Gym staff can only invite gym-scoped users.", status.HTTP_403_FORBIDDEN)
        if actor.gym_id is None:
            _fail("Account is not assigned to a gym.", status.HTTP_409_CONFLICT)
        gym = _active_gym(db, actor.gym_id)
    else:
        _fail("Only the application owner, a gym owner, or a receptionist can create invitations.", status.HTTP_403_FORBIDDEN)

    raw_token = secrets.token_urlsafe(32)
    invitation = Invitation(
        gym_id=gym.id if gym else None,
        role=payload.role.value,
        email=str(payload.email).lower() if payload.email else None,
        token_hash=hash_token(raw_token),
        expires_at=_now() + timedelta(hours=payload.expires_in_hours),
        created_by=actor.id,
        updated_by=actor.id,
    )
    db.add(invitation)
    db.flush()
    _audit(db, invitation, actor.id, "invitation.created")
    db.commit()
    db.refresh(invitation)
    result = _read(invitation)
    return InvitationCreated(**result.model_dump(exclude={"token"}), token=raw_token)


def list_invitations(
    db: Session, actor: User, *, skip: int = 0, limit: int = 50
) -> list[InvitationRead]:
    actor_role = RoleName(actor.role)
    statement = (
        select(Invitation)
        .where(Invitation.role.in_(_VALID_ROLE_VALUES))
        .order_by(Invitation.created_at.desc())
        .offset(skip)
        .limit(min(limit, 200))
    )
    if actor_role in GYM_INVITATION_MANAGER_ROLES:
        if actor.gym_id is None:
            return []
        statement = statement.where(Invitation.gym_id == actor.gym_id)
        if actor_role == RoleName.RECEPTIONIST:
            statement = statement.where(Invitation.role.in_(_GYM_INVITABLE_ROLE_VALUES))
    elif actor_role != RoleName.SUPER_ADMIN:
        _fail("Only the application owner, a gym owner, or a receptionist can view invitations.", status.HTTP_403_FORBIDDEN)

    invitations = list(db.scalars(statement).all())
    changed = False
    for invitation in invitations:
        old_status = invitation.status
        _normalize_status(invitation)
        changed = changed or old_status != invitation.status
    if changed:
        db.commit()
    return [_read(invitation) for invitation in invitations]


def revoke_invitation(db: Session, actor: User, invitation_id) -> InvitationRead:
    invitation = db.scalar(select(Invitation).where(Invitation.id == invitation_id).with_for_update())
    if invitation is None:
        _fail("Invitation was not found.", status.HTTP_404_NOT_FOUND)
    if not _can_manage_invitation(actor, invitation):
        _fail("You cannot revoke this invitation.", status.HTTP_403_FORBIDDEN)
    _normalize_status(invitation)
    if invitation.status != InvitationStatus.ACTIVE.value:
        _fail("Only active invitations can be revoked.", status.HTTP_409_CONFLICT)
    invitation.status = InvitationStatus.REVOKED.value
    invitation.is_active = False
    invitation.updated_by = actor.id
    _audit(db, invitation, actor.id, "invitation.revoked")
    db.commit()
    db.refresh(invitation)
    return _read(invitation)


def reissue_invitation(
    db: Session, actor: User, invitation_id, *, expires_in_hours: int = 168
) -> InvitationCreated:
    source = db.scalar(select(Invitation).where(Invitation.id == invitation_id).with_for_update())
    if source is None:
        _fail("Invitation was not found.", status.HTTP_404_NOT_FOUND)
    if not _can_manage_invitation(actor, source):
        _fail("You cannot reissue this invitation.", status.HTTP_403_FORBIDDEN)
    if source.gym_id is not None:
        _active_gym(db, source.gym_id)

    _normalize_status(source)
    if source.status == InvitationStatus.ACTIVE.value:
        source.status = InvitationStatus.REVOKED.value
        source.is_active = False
        source.updated_by = actor.id
        _audit(db, source, actor.id, "invitation.revoked_for_reissue")

    raw_token = secrets.token_urlsafe(32)
    fresh = Invitation(
        gym_id=source.gym_id,
        role=source.role,
        email=source.email,
        phone=getattr(source, "phone", None),
        invited_name=getattr(source, "invited_name", None),
        invitation_type=getattr(source, "invitation_type", None) or "standard",
        existing_member_id=getattr(source, "existing_member_id", None),
        token_hash=hash_token(raw_token),
        expires_at=_now() + timedelta(hours=expires_in_hours),
        created_by=actor.id,
        updated_by=actor.id,
    )
    db.add(fresh)
    db.flush()
    _audit(db, fresh, actor.id, "invitation.reissued")
    db.commit()
    db.refresh(fresh)
    result = _read(fresh)
    return InvitationCreated(**result.model_dump(exclude={"token"}), token=raw_token)


def get_valid_invitation(db: Session, token: str, *, lock: bool = False) -> Invitation:
    statement = select(Invitation).where(Invitation.token_hash == hash_token(token.strip()))
    if lock:
        statement = statement.with_for_update()
    invitation = db.scalar(statement)
    if invitation is None:
        _fail("Invitation token is invalid.")
    if invitation.role not in _VALID_ROLE_VALUES:
        _fail("Invitation role is no longer supported.", status.HTTP_403_FORBIDDEN)
    _normalize_status(invitation)
    if invitation.status != InvitationStatus.ACTIVE.value or not invitation.is_active:
        _fail(f"Invitation is {invitation.status}.")
    if invitation.use_count >= invitation.max_uses:
        invitation.status = InvitationStatus.USED.value
        invitation.is_active = False
        _fail("Invitation has already been used.")
    if invitation.gym_id is not None:
        _active_gym(db, invitation.gym_id)
    return invitation


def validate_invitation(db: Session, token: str) -> InvitationValidation:
    invitation = get_valid_invitation(db, token)
    plans: list[InvitationPlanItem] = []
    if invitation.role == RoleName.MEMBER.value and invitation.gym_id is not None:
        plan_models = db.scalars(
            select(MembershipPlan)
            .where(
                MembershipPlan.gym_id == invitation.gym_id,
                MembershipPlan.is_active.is_(True),
            )
            .order_by(MembershipPlan.price_cents.asc())
        ).all()
        plans = [
            InvitationPlanItem(
                id=plan.id,
                name=plan.name,
                description=plan.description,
                price_cents=plan.price_cents,
                currency=plan.currency,
                duration_days=plan.duration_days,
            )
            for plan in plan_models
        ]
    return InvitationValidation(
        role=RoleName(invitation.role),
        gym_id=invitation.gym_id,
        gym_name=invitation.gym.name if invitation.gym else None,
        email=invitation.email,
        phone=getattr(invitation, "phone", None),
        invited_name=getattr(invitation, "invited_name", None),
        invitation_type=getattr(invitation, "invitation_type", "standard") or "standard",
        expires_at=invitation.expires_at,
        plans=plans,
    )


def consume_invitation(db: Session, token: str, email: str, expected_role: RoleName) -> Invitation:
    invitation = get_valid_invitation(db, token, lock=True)
    if RoleName(invitation.role) != expected_role:
        _fail("Invitation is not valid for this account type.", status.HTTP_403_FORBIDDEN)
    if invitation.email and invitation.email.lower() != email.lower():
        _fail("Invitation was issued to a different email address.", status.HTTP_403_FORBIDDEN)
    return invitation


def mark_consumed(db: Session, invitation: Invitation, user: User) -> None:
    invitation.use_count += 1
    invitation.used_at = _now()
    invitation.used_by = user.id
    invitation.updated_by = user.id
    invitation.status = InvitationStatus.USED.value
    invitation.is_active = False
    _audit(db, invitation, user.id, "invitation.accepted")
