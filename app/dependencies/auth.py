import re
from uuid import UUID

from fastapi import Depends, HTTPException, Request, status
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.auth.jwt import decode_token
from app.database.session import get_db
from app.models.enums import RoleName
from app.models.user import User
from app.services.gym_access import (
    require_active_gym,
    require_active_gym_or_expired_owner_plan,
    require_active_member_membership,
)
from app.services.token_revocation import token_revocation_store

bearer_scheme = HTTPBearer(auto_error=False)
_VALID_ROLE_VALUES = frozenset(role.value for role in RoleName)

EXPIRED_OWNER_ALLOWED_ROUTES: frozenset[tuple[str, str]] = frozenset({
    ("GET", "/api/v1/auth/me"),
    ("POST", "/api/v1/auth/logout"),
    ("GET", "/api/v1/gyms/me"),
    ("GET", "/api/v1/gyms/me/subscription"),
    ("POST", "/api/v1/gyms/me/subscription/renewal-request"),
    ("GET", "/api/v1/gyms/me/support-tickets"),
    ("POST", "/api/v1/gyms/me/support-tickets"),
})

EXPIRED_MEMBER_ALLOWED_ROUTES: frozenset[tuple[str, str]] = frozenset({
    ("GET", "/api/v1/auth/me"),
    ("POST", "/api/v1/auth/logout"),
    ("GET", "/api/v1/member/profile"),
    ("GET", "/api/v1/member/membership"),
    ("GET", "/api/v1/member/payments"),
    ("GET", "/api/v1/member/notifications"),
    ("PATCH", "/api/v1/member/notifications/read-all"),
    ("POST", "/api/v1/member/notifications/read-all"),
    ("GET", "/api/v1/membership-checkout/member"),
    ("POST", "/api/v1/membership-checkout/member"),
    ("GET", "/api/v1/invitations/claims/me"),
})

_EXPIRED_MEMBER_ALLOWED_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("GET", re.compile(r"^/api/v1/member/payments/[0-9a-fA-F-]+/receipt$")),
    ("POST", re.compile(r"^/api/v1/membership-checkout/member/[0-9a-fA-F-]+/check$")),
    ("PATCH", re.compile(r"^/api/v1/member/notifications/[0-9a-fA-F-]+/read$")),
    ("PATCH", re.compile(r"^/api/v1/invitations/claims/[0-9a-fA-F-]+$")),
)


def is_expired_owner_allowed_route(method: str, path: str) -> bool:
    normalized = path.rstrip("/") or "/"
    return (method.upper(), normalized) in EXPIRED_OWNER_ALLOWED_ROUTES


def is_expired_member_allowed_route(method: str, path: str) -> bool:
    upper = method.upper()
    normalized = path.rstrip("/") or "/"
    if (upper, normalized) in EXPIRED_MEMBER_ALLOWED_ROUTES:
        return True
    return any(m == upper and pattern.match(normalized) for m, pattern in _EXPIRED_MEMBER_ALLOWED_PATTERNS)


def get_current_user(
    credentials: HTTPAuthorizationCredentials | None = Depends(bearer_scheme),
    db: Session = Depends(get_db),
    request: Request = None,
) -> User:
    if credentials is None:
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Authentication required.")

    try:
        payload = decode_token(credentials.credentials, expected_type="access")
    except HTTPException as exc:
        if exc.status_code == status.HTTP_401_UNAUTHORIZED:
            raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Authentication required.") from exc
        raise
    user_id = payload.get("user_id") or payload.get("sub")
    if not user_id:
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Authentication required.")

    if token_revocation_store.is_jti_revoked(payload.get("jti")) or token_revocation_store.is_user_token_revoked(
        str(user_id),
        payload.get("iat"),
        payload.get("iat_ms"),
    ):
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Authentication required.")

    try:
        user_uuid = UUID(user_id)
    except ValueError as exc:
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Authentication required.") from exc

    user = db.scalar(select(User).where(User.id == user_uuid, User.is_active.is_(True)))
    if user is None or user.role not in _VALID_ROLE_VALUES:
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Authentication required.")

    token_app = payload.get("auth_app")
    if token_app is not None:
        is_super_admin = user.role == RoleName.SUPER_ADMIN.value
        if is_super_admin != (token_app == "pulsefit-super-admin"):
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="This token cannot be used with this PulseFit application.",
            )

    req_method = request.method if request is not None else None
    req_path = request.url.path if request is not None else None

    if (
        user.role == RoleName.GYM_OWNER.value
        and req_method is not None
        and req_path is not None
        and is_expired_owner_allowed_route(req_method, req_path)
    ):
        require_active_gym_or_expired_owner_plan(db, user)
    else:
        require_active_gym(db, user)

    if (
        user.role == RoleName.MEMBER.value
        and req_method is not None
        and req_path is not None
        and not is_expired_member_allowed_route(req_method, req_path)
    ):
        require_active_member_membership(db, user)

    return user
