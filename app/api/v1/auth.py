from typing import Annotated
from datetime import UTC, datetime, timedelta
import secrets
from uuid import uuid4
from fastapi import APIRouter, Depends, HTTPException, Query, Request, Response, status
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.auth.passwords import hash_token, verify_password, verify_token
from app.core.config import get_settings
from app.database.session import get_db
from app.dependencies.auth import get_current_user
from app.dependencies.permissions import require_super_admin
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
from app.services import auth as auth_service
from app.services.notification_service import publish_gym_payment_reviewers_live
from app.services.token_revocation import token_revocation_store

router = APIRouter(prefix="/auth", tags=["authentication"])

REFRESH_COOKIE_NAME = "pulsefit_refresh_token"
SUPER_ADMIN_REFRESH_COOKIE_NAME = "pulsefit_sa_refresh_token"


def _refresh_cookie_path(super_admin: bool) -> str:
    prefix = get_settings().api_v1_prefix.rstrip("/")
    return f"{prefix}/auth/super-admin" if super_admin else f"{prefix}/auth"


def _set_refresh_cookie(response: Response, refresh_token: str, *, super_admin: bool = False) -> None:
    settings = get_settings()
    is_prod = settings.environment.lower() in {"production", "prod"}
    response.set_cookie(
        key=SUPER_ADMIN_REFRESH_COOKIE_NAME if super_admin else REFRESH_COOKIE_NAME,
        value=refresh_token,
        max_age=settings.refresh_token_expire_days * 86400,
        httponly=True,
        secure=is_prod,
        samesite="lax",
        path=_refresh_cookie_path(super_admin),
    )


def _clear_refresh_cookie(response: Response, *, super_admin: bool = False) -> None:
    settings = get_settings()
    is_prod = settings.environment.lower() in {"production", "prod"}
    response.delete_cookie(
        key=SUPER_ADMIN_REFRESH_COOKIE_NAME if super_admin else REFRESH_COOKIE_NAME,
        httponly=True,
        secure=is_prod,
        samesite="lax",
        path=_refresh_cookie_path(super_admin),
    )


@router.get("/me", response_model=AuthenticatedUser)
def get_authenticated_user(
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> AuthenticatedUser:
    return auth_service.get_authenticated_user(current_user, db=db)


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
                otp = f"{secrets.randbelow(1_000_000):06d}"
                profile["phone_otp_hash"] = hash_token(otp)
                profile.pop("phone_otp", None)
                profile["phone_otp_expires_at"] = (datetime.now(UTC) + timedelta(minutes=15)).isoformat()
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
                otp = f"{secrets.randbelow(1_000_000):06d}"
                profile["email_otp_hash"] = hash_token(otp)
                profile.pop("email_otp", None)
                profile["email_otp_expires_at"] = (datetime.now(UTC) + timedelta(minutes=15)).isoformat()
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
    if current_user.role == RoleName.SUPER_ADMIN.value:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Super Admin accounts are protected and can only be changed in the codebase.",
        )
    if payload.contact_type not in {"email", "phone"}:
        raise HTTPException(status_code=400, detail="Invalid contact type.")

    profile = dict(current_user.profile or {})
    otp_key = f"{payload.contact_type}_otp"
    otp_hash_key = f"{payload.contact_type}_otp_hash"
    exp_key = f"{payload.contact_type}_otp_expires_at"
    stored_otp_hash = profile.get(otp_hash_key)
    stored_otp_legacy = profile.get(otp_key)
    if not stored_otp_hash and not stored_otp_legacy:
        raise HTTPException(
            status_code=400,
            detail="No active verification code found. Request a new contact change first.",
        )

    expires_raw = profile.get(exp_key)
    if isinstance(expires_raw, str):
        try:
            expires_at = datetime.fromisoformat(expires_raw)
            if expires_at.tzinfo is None:
                expires_at = expires_at.replace(tzinfo=UTC)
            if expires_at < datetime.now(UTC):
                profile.pop(otp_hash_key, None)
                profile.pop(otp_key, None)
                profile.pop(exp_key, None)
                current_user.profile = profile
                db.commit()
                raise HTTPException(
                    status_code=400,
                    detail="Verification code has expired. Request a new contact change.",
                )
        except ValueError:
            pass

    submitted_otp = payload.otp_code.strip()
    otp_valid = (
        verify_token(submitted_otp, str(stored_otp_hash))
        if stored_otp_hash
        else secrets.compare_digest(submitted_otp, str(stored_otp_legacy).strip())
    )
    if not otp_valid:
        raise HTTPException(status_code=400, detail="Invalid 6-digit verification code.")

    if payload.contact_type == "email":
        pending = profile.get("pending_email")
        if not pending:
            raise HTTPException(status_code=400, detail="No pending email change to verify.")
        current_user.email = pending
        current_user.is_email_verified = True
        profile.pop("pending_email", None)
        profile.pop("email_otp_hash", None)
        profile.pop("email_otp", None)
        profile.pop("email_otp_expires_at", None)
    else:
        pending = profile.get("pending_phone")
        if not pending:
            raise HTTPException(status_code=400, detail="No pending mobile number change to verify.")
        current_user.phone = pending
        profile["phone_verified"] = True
        profile.pop("pending_phone", None)
        profile.pop("phone_otp_hash", None)
        profile.pop("phone_otp", None)
        profile.pop("phone_otp_expires_at", None)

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
        return "iPhone • iOS"
    if "ipad" in ua:
        return "iPad • iPadOS"
    if "android" in ua:
        return "Android • Chrome" if "chrome" in ua else "Android Device"

    if "edg" in ua:
        browser = "Edge"
    elif "firefox" in ua:
        browser = "Firefox"
    elif "chrome" in ua:
        browser = "Chrome"
    elif "safari" in ua:
        browser = "Safari"
    else:
        browser = "Web Browser"

    if "windows" in ua:
        return f"Windows PC • {browser}"
    if "macintosh" in ua or "mac os" in ua:
        return f"Mac • {browser}"
    if "linux" in ua:
        return f"Linux • {browser}"
    if any(token in ua for token in ("expo", "okhttp", "cfnetwork", "darwin")):
        return "Mobile App"
    return "Web Browser Session"


@router.get("/security-events", response_model=list[SecurityEventRead])
def list_security_events(
    request: Request,
    limit: Annotated[int, Query(ge=1, le=100)] = 10,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> list[SecurityEventRead]:
    settings = get_settings()
    now = datetime.now(UTC)
    window_start = now - timedelta(days=settings.refresh_token_expire_days)

    last_revoked_at = db.scalar(
        select(AuditLog.created_at)
        .where(
            AuditLog.actor_user_id == current_user.id,
            AuditLog.action == "auth.sessions_revoked",
        )
        .order_by(AuditLog.created_at.desc())
        .limit(1)
    )
    if last_revoked_at is not None:
        if last_revoked_at.tzinfo is None:
            last_revoked_at = last_revoked_at.replace(tzinfo=UTC)
        cutoff = max(window_start, last_revoked_at)
    else:
        cutoff = window_start

    events = list(db.scalars(
        select(LoginEvent)
        .where(
            LoginEvent.email == current_user.email.lower(),
            LoginEvent.success.is_(True),
            LoginEvent.created_at >= cutoff,
        )
        .order_by(LoginEvent.created_at.desc())
        .limit(max(limit * 5, 50))
    ).all())

    current_ua = request.headers.get("user-agent")
    current_device = _format_device_name(current_ua)
    current_ip = getattr(request.state, "client_ip", None) or (request.client.host if request.client else None)

    deduped: list[tuple[LoginEvent, str]] = []
    seen_keys: set[tuple[str, str]] = set()
    for ev in events:
        if not ev.success:
            continue
        device_name = _format_device_name(ev.user_agent)
        key = (device_name, ev.ip_address or "")
        if key in seen_keys:
            continue
        seen_keys.add(key)
        deduped.append((ev, device_name))
        if len(deduped) >= limit:
            break

    current_index: int | None = None
    for idx, (ev, device_name) in enumerate(deduped):
        ip_matches = (ev.ip_address == current_ip) or not ev.ip_address or not current_ip
        if device_name == current_device and ip_matches:
            current_index = idx
            break
    if current_index is None and deduped:
        current_index = 0

    results: list[SecurityEventRead] = []
    for idx, (ev, device_name) in enumerate(deduped):
        is_cur = idx == current_index
        item = SecurityEventRead(
            id=ev.id,
            action="session.authenticated",
            created_at=ev.created_at,
            ip_address=ev.ip_address,
            user_agent=ev.user_agent,
            device_name=device_name,
            is_current=is_cur,
            status="success",
        )
        if is_cur:
            results.insert(0, item)
        else:
            results.append(item)

    if not results:
        results.append(SecurityEventRead(
            id=uuid4(),
            action="session.authenticated",
            created_at=now,
            ip_address=current_ip,
            user_agent=current_ua,
            device_name=current_device,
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
    settings = get_settings()
    token_revocation_store.revoke_user_before(
        str(current_user.id),
        int(datetime.now(UTC).timestamp() * 1000),
        ttl_seconds=settings.access_token_expire_minutes * 60 + 60,
    )
    return MessageResponse(message="Other active sessions have been signed out.")



@router.post("/register/owner", response_model=AuthResponse, status_code=201)
def register_owner(
    payload: OwnerRegistrationRequest,
    response: Response,
    db: Session = Depends(get_db),
) -> AuthResponse:
    auth_response = auth_service.register_owner(db, payload)
    _set_refresh_cookie(response, auth_response.tokens.refresh_token)
    return auth_response


@router.post("/register", response_model=AuthResponse, status_code=201)
def register_existing_gym_user(
    payload: GymUserRegistrationRequest,
    request: Request,
    response: Response,
    db: Session = Depends(get_db),
) -> AuthResponse:
    auth_response = auth_service.register_existing_gym_user(db, payload)
    _set_refresh_cookie(response, auth_response.tokens.refresh_token)
    if auth_response.user.role == RoleName.MEMBER and auth_response.user.gym_id is not None:
        publish_gym_payment_reviewers_live(db, request, auth_response.user.gym_id)
    return auth_response


@router.post("/login", response_model=AuthResponse)
def login(
    payload: LoginRequest,
    request: Request,
    response: Response,
    db: Session = Depends(get_db),
) -> AuthResponse:
    ip_address = getattr(request.state, "client_ip", None) or (
        request.client.host if request.client else None
    )
    auth_response = auth_service.login(
        db, payload.model_copy(update={"auth_app": "pulsefit-app"}), ip_address=ip_address, user_agent=request.headers.get("user-agent")
    )
    _set_refresh_cookie(response, auth_response.tokens.refresh_token)
    return auth_response


@router.post("/super-admin/login", response_model=AuthResponse)
def super_admin_login(
    payload: LoginRequest,
    request: Request,
    response: Response,
    db: Session = Depends(get_db),
) -> AuthResponse:
    ip_address = getattr(request.state, "client_ip", None) or (
        request.client.host if request.client else None
    )
    auth_response = auth_service.login(
        db, payload.model_copy(update={"auth_app": "pulsefit-super-admin"}),
        ip_address=ip_address,
        user_agent=request.headers.get("user-agent"),
    )
    _set_refresh_cookie(response, auth_response.tokens.refresh_token, super_admin=True)
    return auth_response


@router.post("/refresh", response_model=TokenPair)
def refresh(
    request: Request,
    response: Response,
    payload: RefreshTokenRequest | None = None,
    db: Session = Depends(get_db),
) -> TokenPair:
    raw_refresh = (payload.refresh_token if payload and payload.refresh_token else None) or request.cookies.get(REFRESH_COOKIE_NAME)
    if not raw_refresh:
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Refresh token is required.")
    tokens = auth_service.refresh(db, RefreshTokenRequest(refresh_token=raw_refresh, auth_app="pulsefit-app"))
    _set_refresh_cookie(response, tokens.refresh_token)
    return tokens


@router.post("/super-admin/refresh", response_model=TokenPair)
def super_admin_refresh(
    request: Request,
    response: Response,
    payload: RefreshTokenRequest | None = None,
    db: Session = Depends(get_db),
) -> TokenPair:
    raw_refresh = (payload.refresh_token if payload and payload.refresh_token else None) or request.cookies.get(SUPER_ADMIN_REFRESH_COOKIE_NAME)
    if not raw_refresh:
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Refresh token is required.")
    tokens = auth_service.refresh(db, RefreshTokenRequest(refresh_token=raw_refresh, auth_app="pulsefit-super-admin"))
    _set_refresh_cookie(response, tokens.refresh_token, super_admin=True)
    return tokens


@router.get("/super-admin/me", response_model=AuthenticatedUser)
def get_authenticated_super_admin(current_user: User = Depends(require_super_admin)) -> AuthenticatedUser:
    return auth_service.get_authenticated_user(current_user)


@router.post("/super-admin/logout", response_model=MessageResponse)
def super_admin_logout(
    response: Response,
    current_user: User = Depends(require_super_admin),
    db: Session = Depends(get_db),
) -> MessageResponse:
    db.add(AuditLog(
        gym_id=None,
        actor_user_id=current_user.id,
        action="super_admin.logout",
        resource_type="user",
        resource_id=current_user.id,
        extra_data={"email": current_user.email},
        created_by=current_user.id,
        updated_by=current_user.id,
    ))
    auth_service.logout(db, current_user)
    _clear_refresh_cookie(response, super_admin=True)
    return MessageResponse(message="Super Admin session logged out.")


@router.post("/logout", response_model=MessageResponse)
def logout(
    response: Response,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> MessageResponse:
    auth_service.logout(db, current_user)
    _clear_refresh_cookie(response)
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
