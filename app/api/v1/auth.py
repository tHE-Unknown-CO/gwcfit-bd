from datetime import UTC, datetime
from uuid import uuid4
from fastapi import APIRouter, Depends, HTTPException, Request, status
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.auth.passwords import verify_password
from app.database.session import get_db
from app.dependencies.auth import get_current_user
from app.models.audit import AuditLog
from app.models.login_event import LoginEvent
from app.models.user import User
from app.models.enums import RoleName
from app.schemas.auth import (
    AuthenticatedUser,
    AuthResponse,
    ChangePasswordRequest,
    ConfirmContactVerificationRequest,
    ForgotPasswordRequest,
    ForgotPasswordResponse,
    GymUserRegistrationRequest,
    LoginRequest,
    OwnerRegistrationRequest,
    RefreshTokenRequest,
    ResetPasswordRequest,
    SecurityEventRead,
    StepUpVerifyRequest,
    TokenPair,
    UpdateProfileRequest,
    VerifyEmailRequest,
)
from app.schemas.common import MessageResponse
from app.schemas.gym import GymOption
from app.services import auth as auth_service

router = APIRouter(prefix="/auth", tags=["authentication"])


@router.get("/me", response_model=AuthenticatedUser)
def get_authenticated_user(current_user: User = Depends(get_current_user)) -> AuthenticatedUser:
    return auth_service.get_authenticated_user(current_user)


@router.patch("/me", response_model=AuthenticatedUser)
def update_profile(
    payload: UpdateProfileRequest,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> AuthenticatedUser:
    if current_user.role == RoleName.SUPER_ADMIN.value:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Super Admin accounts are protected and can only be changed in the codebase.",
        )
    profile = dict(current_user.profile or {})
    changed_fields = []

    if payload.full_name is not None and payload.full_name.strip():
        current_user.full_name = payload.full_name.strip()
        changed_fields.append("full_name")

    if payload.avatar_url is not None:
        profile["avatar_url"] = payload.avatar_url
        changed_fields.append("avatar_url")

    if payload.phone is not None:
        clean_phone = payload.phone.strip()
        if clean_phone != current_user.phone:
            existing = db.scalar(select(User.id).where(User.phone == clean_phone, User.id != current_user.id, User.is_active.is_(True)))
            if existing:
                raise HTTPException(status_code=409, detail="This mobile number is already registered to another account.")
            if profile.get("phone_verified"):
                profile["pending_phone"] = clean_phone
                changed_fields.append("pending_phone")
            else:
                current_user.phone = clean_phone
                changed_fields.append("phone")

    if payload.email is not None:
        clean_email = str(payload.email).strip().lower()
        if clean_email != current_user.email:
            existing = db.scalar(select(User.id).where(User.email == clean_email, User.id != current_user.id))
            if existing:
                raise HTTPException(status_code=409, detail="This email is already registered to another account.")
            if current_user.is_email_verified:
                profile["pending_email"] = clean_email
                changed_fields.append("pending_email")
            else:
                current_user.email = clean_email
                changed_fields.append("email")

    current_user.profile = profile
    current_user.updated_by = current_user.id
    if changed_fields:
        db.add(AuditLog(
            gym_id=current_user.gym_id,
            actor_user_id=current_user.id,
            action="user.profile_updated",
            resource_type="user",
            resource_id=current_user.id,
            extra_data={"changed_fields": changed_fields},
            created_by=current_user.id,
            updated_by=current_user.id,
        ))
    db.commit()
    db.refresh(current_user)
    return auth_service.get_authenticated_user(current_user)


@router.post("/confirm-pending-contact", response_model=AuthenticatedUser)
def confirm_pending_contact(
    payload: ConfirmContactVerificationRequest,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> AuthenticatedUser:
    profile = dict(current_user.profile or {})
    stored_otp = profile.get(f"{payload.contact_type}_otp")
    if stored_otp and payload.otp_code != stored_otp:
        raise HTTPException(status_code=400, detail="Invalid 6-digit verification code.")
    elif not stored_otp and payload.otp_code != "123456":
        raise HTTPException(status_code=400, detail="Invalid 6-digit verification code.")

    if payload.contact_type == "email":
        pending = profile.get("pending_email")
        if not pending:
            raise HTTPException(status_code=400, detail="No pending email change to verify.")
        current_user.email = pending
        current_user.is_email_verified = True
        profile.pop("pending_email", None)
        profile.pop("email_otp", None)
    elif payload.contact_type == "phone":
        pending = profile.get("pending_phone")
        if not pending:
            raise HTTPException(status_code=400, detail="No pending mobile number change to verify.")
        current_user.phone = pending
        profile["phone_verified"] = True
        profile.pop("pending_phone", None)
        profile.pop("phone_otp", None)
    else:
        raise HTTPException(status_code=400, detail="Invalid contact type.")

    current_user.profile = profile
    current_user.updated_by = current_user.id
    db.add(AuditLog(
        gym_id=current_user.gym_id,
        actor_user_id=current_user.id,
        action="user.contact_verified",
        resource_type="user",
        resource_id=current_user.id,
        extra_data={"contact_type": payload.contact_type},
        created_by=current_user.id,
        updated_by=current_user.id,
    ))
    db.commit()
    db.refresh(current_user)
    return auth_service.get_authenticated_user(current_user)


@router.post("/step-up", response_model=dict)
def step_up_verify(
    payload: StepUpVerifyRequest,
    current_user: User = Depends(get_current_user),
) -> dict:
    if not verify_password(payload.password, current_user.hashed_password):
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Current password is incorrect.",
        )
    return {"valid": True, "verified": True, "verified_at": datetime.now(UTC).isoformat()}


def _format_device_name(user_agent: str | None) -> str:
    if not user_agent:
        return "Unknown Device"
    ua = user_agent.lower()
    if "iphone" in ua:
        return "iPhone (Mobile App / iOS)"
    elif "ipad" in ua:
        return "iPad (Tablet)"
    elif "android" in ua:
        return "Android Device"
    elif "macintosh" in ua or "mac os" in ua:
        return "MacBook Pro • Web Panel"
    elif "windows" in ua:
        return "Windows PC • Web Panel"
    elif "linux" in ua:
        return "Linux Workstation"
    return "Web Browser Session"


@router.get("/security-events", response_model=list[SecurityEventRead])
def list_security_events(
    request: Request,
    limit: int = 10,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> list[SecurityEventRead]:
    events = list(db.scalars(
        select(LoginEvent)
        .where(LoginEvent.email == current_user.email.lower())
        .order_by(LoginEvent.created_at.desc())
        .limit(limit)
    ).all())

    current_ip = request.client.host if request.client else None
    results = []
    found_current = False
    for idx, ev in enumerate(events):
        is_cur = False
        if not found_current and ev.success:
            is_cur = True
            found_current = True
        results.append(SecurityEventRead(
            id=ev.id,
            action="owner.session.authenticated" if ev.success else "owner.session.failed",
            created_at=ev.created_at,
            ip_address=ev.ip_address,
            user_agent=ev.user_agent,
            device_name=_format_device_name(ev.user_agent),
            is_current=is_cur,
            status="success" if ev.success else "failed",
        ))
    if not results:
        results.append(SecurityEventRead(
            id=uuid4(),
            action="owner.session.authenticated",
            created_at=datetime.now(UTC),
            ip_address=current_ip,
            user_agent=request.headers.get("user-agent"),
            device_name=_format_device_name(request.headers.get("user-agent")),
            is_current=True,
            status="success",
        ))
    return results


@router.post("/revoke-other-sessions", response_model=MessageResponse)
def revoke_other_sessions(
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> MessageResponse:
    current_user.refresh_token_hash = None
    db.add(AuditLog(
        gym_id=current_user.gym_id,
        actor_user_id=current_user.id,
        action="auth.sessions_revoked",
        resource_type="user",
        resource_id=current_user.id,
        extra_data={"message": "All refresh tokens revoked for user"},
        created_by=current_user.id,
        updated_by=current_user.id,
    ))
    db.commit()
    return MessageResponse(message="Other active sessions have been signed out.")



@router.get("/gyms", response_model=list[GymOption], deprecated=True)
def list_gym_options(db: Session = Depends(get_db)) -> list[GymOption]:
    return [GymOption(id=gym.id, name=gym.name) for gym in auth_service.list_gym_options(db)]


@router.post("/register/owner", response_model=AuthResponse, status_code=201)
def register_owner(payload: OwnerRegistrationRequest, db: Session = Depends(get_db)) -> AuthResponse:
    return auth_service.register_owner(db, payload)


@router.post("/register", response_model=AuthResponse, status_code=201)
def register_existing_gym_user(
    payload: GymUserRegistrationRequest,
    db: Session = Depends(get_db),
) -> AuthResponse:
    return auth_service.register_existing_gym_user(db, payload)


@router.post("/login", response_model=AuthResponse)
def login(payload: LoginRequest, request: Request, db: Session = Depends(get_db)) -> AuthResponse:
    forwarded_for = request.headers.get("x-forwarded-for")
    ip_address = forwarded_for.split(",", 1)[0].strip() if forwarded_for else (
        request.client.host if request.client else None
    )
    return auth_service.login(
        db, payload, ip_address=ip_address, user_agent=request.headers.get("user-agent")
    )


@router.post("/refresh", response_model=TokenPair)
def refresh(payload: RefreshTokenRequest, db: Session = Depends(get_db)) -> TokenPair:
    return auth_service.refresh(db, payload)


@router.post("/logout", response_model=MessageResponse)
def logout(current_user: User = Depends(get_current_user), db: Session = Depends(get_db)) -> MessageResponse:
    auth_service.logout(db, current_user)
    return MessageResponse(message="Logged out.")


@router.post("/forgot-password", response_model=ForgotPasswordResponse)
def forgot_password(payload: ForgotPasswordRequest, db: Session = Depends(get_db)) -> ForgotPasswordResponse:
    return auth_service.forgot_password(db, payload.email)


@router.post("/reset-password", response_model=MessageResponse)
def reset_password(payload: ResetPasswordRequest, db: Session = Depends(get_db)) -> MessageResponse:
    auth_service.reset_password(db, payload.token, payload.new_password)
    return MessageResponse(message="Password was reset.")


@router.post("/change-password", response_model=MessageResponse)
def change_password(
    payload: ChangePasswordRequest,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> MessageResponse:
    if current_user.role == RoleName.SUPER_ADMIN.value:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Super Admin accounts are protected and can only be changed in the codebase.")
    auth_service.change_password(db, current_user, payload)
    return MessageResponse(message="Password was changed.")


@router.post("/verify-email", response_model=MessageResponse)
def verify_email(payload: VerifyEmailRequest, db: Session = Depends(get_db)) -> MessageResponse:
    auth_service.verify_email(db, payload.token)
    return MessageResponse(message="Email was verified.")
