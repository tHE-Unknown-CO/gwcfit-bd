import random
from math import asin, cos, radians, sin, sqrt
from typing import Annotated, Any
from uuid import UUID, uuid4

from fastapi import APIRouter, Depends, HTTPException, Query, Request, Response, status
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.auth.passwords import verify_password
from app.database.session import get_db
from app.dependencies.auth import get_current_user
from app.dependencies.permissions import require_permission, require_super_admin
from app.dependencies.tenant import get_current_gym_id
from app.models.audit import AuditLog
from app.models.enums import GymStatus, PermissionCode
from app.models.billing import Subscription
from app.models.gym import Gym
from app.models.notification import Notification
from app.models.platform_plan import PlatformPlan
from app.models.user import User
from app.schemas.common import MessageResponse
from app.schemas.gym import (
    GymAdminUpdate,
    GymCreate,
    GymDeletionRequest,
    GymInvoiceRead,
    GymOption,
    GymProfileChangeDecision,
    GymProfileChangeDecisionResponse,
    GymProfileChangeRequestCreate,
    GymProfileChangeRequestRead,
    GymRead,
    GymSoftwareSubscriptionRead,
    GymSubscriptionRenewalRequest,
    GymSubscriptionRenewalResponse,
    GymSupportTicketCreate,
    GymSupportTicketRead,
    GymUpdate,
    PublicGymDirectoryRead,
)
from app.services import auth as auth_service
from app.services import gym_website as website_service
from app.services import member_inquiries as member_inquiry_service
from app.services.captcha import verify_turnstile_token
from app.services.gym_access import (
    is_subscription_expired_snapshot,
    require_public_gym_site_available,
)
from app.services.platform_notifications import (
    enqueue_deletion_request_notifications,
    enqueue_support_ticket_notifications,
)
from app.schemas.member_inquiry import PublicMemberInquiryCreate, PublicMemberInquiryCreated
from app.schemas.gym_website import GymWebsiteEdit, GymWebsiteRead, GymWebsiteEditorRead
from app.utils.codes import generate_gym_code
from app.core.config import get_settings

router = APIRouter(prefix="/gyms", tags=["gyms"])


PRICE_ACCESS_COOKIE_MAX_AGE_SECONDS = 60 * 60 * 24 * 90


def _price_access_cookie_name(gym_id: UUID) -> str:
    return f"pf_price_access_{str(gym_id).replace('-', '')}"


from pydantic import BaseModel, Field
from typing import Literal
from datetime import UTC, datetime, timedelta

class GymActivation(BaseModel):
    platform_plan_id: UUID
    activation_type: Literal["paid", "free"]

class GymPaymentGrace(BaseModel):
    days: int = Field(ge=1, le=30)

@router.post("/{gym_id}/payment-grace", response_model=GymRead)
def grant_payment_grace(gym_id: UUID, payload: GymPaymentGrace, db: Session = Depends(get_db), actor: User = Depends(require_super_admin)):
    gym = db.scalar(select(Gym).where(Gym.id == gym_id).with_for_update())
    if gym is None:
        raise HTTPException(404, "Gym was not found.")
    subscription = db.scalar(select(Subscription).where(Subscription.gym_id == gym_id))
    if subscription is None or subscription.platform_plan_id is None:
        raise HTTPException(422, "Assign a Platform Membership Plan before granting payment time.")
    now = datetime.now(UTC)
    gym.is_active = True
    gym.status = "active"
    gym.settings = {**(gym.settings or {}), "suspension_reason": None, "payment_grace_started_at": now.isoformat(), "payment_grace_ends_at": (now + timedelta(days=payload.days)).isoformat(), "payment_grace_days": payload.days, "payment_grace_by": str(actor.id)}
    gym.updated_by = actor.id
    db.add(AuditLog(gym_id=gym.id, actor_user_id=actor.id, action="gym.payment_grace_granted", resource_type="gym", resource_id=gym.id, extra_data={"days": payload.days}, created_by=actor.id, updated_by=actor.id))
    db.commit()
    db.refresh(gym)
    return gym

@router.post("/{gym_id}/reactivate", response_model=GymRead)
def reactivate_gym(gym_id: UUID, payload: GymActivation, db: Session = Depends(get_db), current_user: User = Depends(require_super_admin)):
    gym = db.scalar(select(Gym).where(Gym.id == gym_id).with_for_update())
    if gym is None:
        raise HTTPException(404, "Gym was not found.")
    plan = db.scalar(select(PlatformPlan).where(PlatformPlan.id == payload.platform_plan_id, PlatformPlan.is_active.is_(True)))
    if plan is None:
        raise HTTPException(422, "Select an active Platform Membership Plan.")
    if plan.billing_period not in {"month", "year"}:
        raise HTTPException(422, "This plan needs a monthly or yearly billing period before activation.")
    if payload.activation_type == "paid" and plan.price_cents is None:
        raise HTTPException(422, "Set a plan price before recording paid activation.")
    subscription = db.scalar(select(Subscription).where(Subscription.gym_id == gym_id).with_for_update())
    if subscription is None:
        subscription = Subscription(gym_id=gym_id, created_by=current_user.id)
        db.add(subscription)
    now = datetime.now(UTC)
    subscription.platform_plan_id = plan.id
    subscription.plan_name = plan.name
    subscription.status = "active"
    subscription.is_active = True
    subscription.amount_cents = 0 if payload.activation_type == "free" else plan.price_cents or 0
    subscription.billing_provider = "admin_free" if payload.activation_type == "free" else "admin_paid"
    subscription.current_period_ends_at = now + timedelta(days=365 if plan.billing_period == "year" else 30)
    subscription.updated_by = current_user.id
    gym.is_active = True
    gym.status = "active"
    gym.settings = {k: v for k, v in (gym.settings or {}).items() if k not in {"suspension_reason", "platform_access_override", "platform_access_override_by", "payment_grace_started_at", "payment_grace_ends_at", "payment_grace_days", "payment_grace_by", "platform_renewal_request"}}
    gym.settings = {**gym.settings, "platform_activation_type": payload.activation_type, "platform_activation_plan": plan.name, "platform_activation_by": str(current_user.id), "platform_activation_at": now.isoformat()}
    gym.updated_by = current_user.id
    db.add(AuditLog(gym_id=gym.id, actor_user_id=current_user.id, action="gym.reactivated", resource_type="gym", resource_id=gym.id, extra_data={"activation_type": payload.activation_type, "platform_plan_id": str(plan.id)}, created_by=current_user.id, updated_by=current_user.id))
    db.commit()
    db.refresh(gym)
    return gym


@router.get("/public/options", response_model=list[GymOption])
def list_public_gym_options(
    limit: Annotated[int, Query(ge=1, le=200)] = 100,
    db: Session = Depends(get_db),
) -> list[GymOption]:
    return [GymOption(id=gym.id, name=gym.name) for gym in auth_service.list_gym_options(db, limit=limit)]


def _distance_km(latitude: float, longitude: float, gym_latitude: float, gym_longitude: float) -> float:
    lat1, lon1, lat2, lon2 = map(radians, (latitude, longitude, gym_latitude, gym_longitude))
    lat_delta, lon_delta = lat2 - lat1, lon2 - lon1
    value = sin(lat_delta / 2) ** 2 + cos(lat1) * cos(lat2) * sin(lon_delta / 2) ** 2
    return round(6371 * 2 * asin(sqrt(value)), 1)


@router.get("/public/directory", response_model=list[PublicGymDirectoryRead])
def list_public_gym_directory(
    latitude: Annotated[float | None, Query(ge=-90, le=90)] = None,
    longitude: Annotated[float | None, Query(ge=-180, le=180)] = None,
    skip: Annotated[int, Query(ge=0)] = 0,
    limit: Annotated[int, Query(ge=1, le=200)] = 50,
    db: Session = Depends(get_db),
) -> list[PublicGymDirectoryRead]:
    rows = db.execute(
        select(
            Gym.id, Gym.name, Gym.code, Gym.status, Gym.email, Gym.phone,
            Gym.address, Gym.settings, PlatformPlan.name.label("plan_name"),
            Subscription.status.label("subscription_status"),
            Subscription.current_period_ends_at.label("subscription_ends_at"),
            Gym.created_at,
        )
        .outerjoin(Subscription, Subscription.gym_id == Gym.id)
        .outerjoin(PlatformPlan, PlatformPlan.id == Subscription.platform_plan_id)
        .where(Gym.is_active.is_(True), Gym.status == GymStatus.ACTIVE.value)
        .order_by(Gym.created_at.desc())
        .limit(500)
    ).all()
    gyms = []
    for row in rows:
        item = dict(row._mapping)
        profile = item.pop("settings") or {}
        subscription_ends_at = item.pop("subscription_ends_at", None)
        if item.get("status") != GymStatus.ACTIVE.value:
            continue
        is_expired, _ = is_subscription_expired_snapshot(
            profile,
            item.get("subscription_status"),
            subscription_ends_at,
        )
        if is_expired:
            continue
        gym_latitude, gym_longitude = profile.get("latitude"), profile.get("longitude")
        address_parts = [item.get("address"), profile.get("city"), profile.get("state"), profile.get("pincode")]
        item["address"] = ", ".join(str(part).strip() for part in address_parts if part and str(part).strip()) or None
        distance = None
        if latitude is not None and longitude is not None and gym_latitude is not None and gym_longitude is not None:
            distance = _distance_km(latitude, longitude, float(gym_latitude), float(gym_longitude))
        gyms.append(PublicGymDirectoryRead(
            **item,
            business_email=profile.get("business_email", item.pop("email")),
            business_phone=profile.get("business_phone", item.pop("phone")),
            latitude=gym_latitude,
            longitude=gym_longitude,
            distance_km=distance,
            description=profile.get("description"),
            facilities=profile.get("facilities", []),
            categories=profile.get("categories", []),
            gallery_photos=profile.get("gallery_photos", []),
            hero_photos=profile.get("hero_photos", []),
            gender_policy=profile.get("gender_policy"),
            opening_hours=profile.get("opening_hours", {}),
            starting_price_cents=profile.get("starting_price_cents"),
            rating=profile.get("rating"),
            review_count=profile.get("review_count", 0),
            trial_available=profile.get("trial_available", False),
            verified=profile.get("verified", False),
        ))
    sorted_gyms = sorted(gyms, key=lambda gym: (gym.distance_km is None, gym.distance_km or 0, gym.name.lower()))
    return sorted_gyms[skip : skip + limit]


@router.get("/public/{gym_id}/website", response_model=GymWebsiteRead)
def get_public_gym_website(gym_id: UUID, request: Request, db: Session = Depends(get_db)):
    require_public_gym_site_available(db, gym_id)
    token = request.cookies.get(_price_access_cookie_name(gym_id))
    return website_service.public_website(
        db, gym_id, member_inquiry_service.price_access_token_hash(gym_id, token)
    )


@router.post("/public/{gym_id}/inquiries", response_model=PublicMemberInquiryCreated, status_code=status.HTTP_201_CREATED)
def submit_public_gym_inquiry(
    gym_id: UUID,
    payload: PublicMemberInquiryCreate,
    response: Response,
    request: Request = None,
    db: Session = Depends(get_db),
):
    # Public: the gym comes from the website URL, never from the request body.
    if not (payload.company and payload.company.strip()):
        remote_ip = (
            getattr(request.state, "client_ip", None)
            or (request.client.host if request and request.client else None)
        ) if request is not None else None
        verify_turnstile_token(payload.captcha_token, remote_ip)
    token = member_inquiry_service.create_price_access_token()
    result = member_inquiry_service.submit_public_inquiry(db, gym_id, payload, token)
    response.set_cookie(
        key=_price_access_cookie_name(gym_id), value=token,
        max_age=PRICE_ACCESS_COOKIE_MAX_AGE_SECONDS, httponly=True,
        secure=get_settings().environment.lower() in {"production", "prod"},
        samesite="lax", path=f"/api/v1/gyms/public/{gym_id}",
    )
    return result


@router.get("/{gym_id}/website", response_model=GymWebsiteEditorRead)
def get_gym_website_editor(gym_id: UUID, db: Session = Depends(get_db), current_user: User = Depends(get_current_user)):
    website_service.authorize_website_editor(current_user, gym_id)
    gym = website_service.website_gym(db, gym_id)
    trainers, owners = website_service.website_team(db, gym_id, gym.settings or {}, include_hidden=True)
    return GymWebsiteEditorRead(profile=website_service.edit_profile(gym.settings, trainers, owners, gym), trainers=trainers, owners=owners)


@router.patch("/{gym_id}/website", response_model=GymWebsiteRead)
def update_gym_website(gym_id: UUID, payload: GymWebsiteEdit, db: Session = Depends(get_db), current_user: User = Depends(get_current_user)):
    return website_service.save_website(db, gym_id, payload, current_user)


@router.get("", response_model=list[GymRead])
def list_gyms(
    skip: int = Query(default=0, ge=0),
    limit: int = Query(default=50, ge=1, le=200),
    db: Session = Depends(get_db),
    _: User = Depends(require_super_admin),
) -> list[Gym]:
    statement = select(Gym).order_by(Gym.created_at.desc(), Gym.id).offset(skip).limit(min(limit, 200))
    from app.services.gym_access import platform_expired
    gyms = list(db.scalars(statement).all())
    for gym in gyms:
        platform_expired(db, gym)
    return gyms


@router.post("", response_model=GymRead, status_code=201)
def create_gym(
    payload: GymCreate,
    db: Session = Depends(get_db),
    current_user: User = Depends(require_permission(PermissionCode.MANAGE_GYMS)),
) -> Gym:
    gym = Gym(
        name=payload.name,
        code=generate_gym_code(payload.name),
        email=payload.email,
        phone=payload.phone,
        address=payload.address,
        timezone=payload.timezone,
        created_by=current_user.id,
        updated_by=current_user.id,
    )
    db.add(gym)
    db.flush()
    db.add(
        AuditLog(
            gym_id=gym.id,
            actor_user_id=current_user.id,
            action="gym.created",
            resource_type="gym",
            resource_id=gym.id,
            extra_data={"name": gym.name, "code": gym.code},
            created_by=current_user.id,
            updated_by=current_user.id,
        )
    )
    db.commit()
    db.refresh(gym)
    return gym


@router.get("/me", response_model=GymRead)
def get_my_gym(
    gym_id: UUID = Depends(get_current_gym_id),
    db: Session = Depends(get_db),
    _: User = Depends(get_current_user),
) -> Gym:
    gym = db.scalar(select(Gym).where(Gym.id == gym_id, Gym.is_active.is_(True)))
    if gym is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Gym was not found.")
    return gym


@router.patch("/me", response_model=GymRead)
def update_my_gym(
    payload: GymUpdate,
    gym_id: UUID = Depends(get_current_gym_id),
    db: Session = Depends(get_db),
    current_user: User = Depends(require_permission(PermissionCode.CONFIGURE_GYM)),
) -> Gym:
    gym = db.scalar(select(Gym).where(Gym.id == gym_id, Gym.is_active.is_(True)))
    if gym is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Gym was not found.")
    for key, value in payload.model_dump(exclude_unset=True).items():
        if key == "settings" and current_user.role != "super_admin":
            reserved = {"platform_access_override", "platform_access_override_by", "suspension_reason", "platform_activation_type", "platform_activation_plan", "platform_activation_by", "platform_activation_at", "profile_change_requests"}
            value = {**{k: v for k, v in (value or {}).items() if k not in reserved and not k.startswith("payment_grace_")}, **{k: v for k, v in (gym.settings or {}).items() if k in reserved or k.startswith("payment_grace_")}}
        setattr(gym, key, value)
    gym.updated_by = current_user.id
    db.commit()
    db.refresh(gym)
    return gym


GYM_PROFILE_TOP_FIELDS: dict[str, str] = {
    "name": "Gym Name",
    "email": "Gym Email",
    "phone": "Gym Phone",
    "address": "Gym Address",
    "timezone": "Timezone",
}

GYM_PROFILE_SETTING_FIELDS: dict[str, str] = {
    "landmark": "Landmark",
    "city": "City",
    "state": "State",
    "pincode": "Pincode",
    "opening_time": "Opening Time",
    "closing_time": "Closing Time",
    "weekly_off": "Weekly Off",
    "website_url": "Website URL",
    "instagram_handle": "Instagram Handle",
    "special_closures": "Special Closures",
}


def _normalize_profile_value(val: Any) -> Any:
    if val is None:
        return None
    if isinstance(val, str):
        cleaned = val.strip()
        return cleaned if cleaned else None
    if isinstance(val, list):
        return val
    return val


def _sanitize_profile_change_payload(payload: GymProfileChangeRequestCreate) -> dict[str, Any]:
    raw = payload.model_dump(exclude_unset=True)
    sanitized: dict[str, Any] = {}
    for field in GYM_PROFILE_TOP_FIELDS:
        if field in raw:
            val = _normalize_profile_value(raw[field])
            if field == "name" and not val:
                continue
            sanitized[field] = val

    raw_settings = raw.get("settings")
    if isinstance(raw_settings, dict):
        clean_settings: dict[str, Any] = {}
        for key in GYM_PROFILE_SETTING_FIELDS:
            if key not in raw_settings:
                continue
            val = raw_settings[key]
            if key == "weekly_off":
                clean_settings[key] = [str(item).strip() for item in (val or []) if str(item).strip()] if isinstance(val, list) else []
            elif key == "special_closures":
                cleaned_closures = []
                if isinstance(val, list):
                    for item in val:
                        if isinstance(item, dict) and str(item.get("date", "")).strip() and str(item.get("reason", "")).strip():
                            cleaned_closures.append({
                                "date": str(item.get("date", "")).strip(),
                                "reason": str(item.get("reason", "")).strip(),
                            })
                clean_settings[key] = cleaned_closures
            else:
                clean_settings[key] = _normalize_profile_value(val) or ""
        if clean_settings:
            sanitized["settings"] = clean_settings
    return sanitized


def _compute_gym_profile_diffs(gym: Gym, proposed: dict[str, Any]) -> list[dict[str, Any]]:
    diffs: list[dict[str, Any]] = []
    for field, label in GYM_PROFILE_TOP_FIELDS.items():
        if field not in proposed:
            continue
        cur_val = _normalize_profile_value(getattr(gym, field, None))
        req_val = _normalize_profile_value(proposed.get(field))
        if cur_val != req_val:
            diffs.append({
                "field": field,
                "label": label,
                "current_value": cur_val,
                "requested_value": req_val,
            })

    cur_settings = gym.settings or {}
    req_settings = proposed.get("settings") or {}
    if isinstance(req_settings, dict):
        for key, label in GYM_PROFILE_SETTING_FIELDS.items():
            if key not in req_settings:
                continue
            cur_val = cur_settings.get(key)
            req_val = req_settings.get(key)
            if key in ("weekly_off", "special_closures"):
                cur_norm = cur_val if isinstance(cur_val, list) else []
                req_norm = req_val if isinstance(req_val, list) else []
            else:
                cur_norm = _normalize_profile_value(cur_val)
                req_norm = _normalize_profile_value(req_val)
            if cur_norm != req_norm:
                diffs.append({
                    "field": f"settings.{key}",
                    "label": label,
                    "current_value": cur_norm,
                    "requested_value": req_norm,
                })
    return diffs


def _apply_approved_gym_profile(gym: Gym, proposed: dict[str, Any]) -> None:
    for field in GYM_PROFILE_TOP_FIELDS:
        if field in proposed:
            val = proposed[field]
            if field in ("name", "timezone") and not val:
                continue
            setattr(gym, field, val)

    req_settings = proposed.get("settings")
    if isinstance(req_settings, dict):
        next_settings = dict(gym.settings or {})
        for key in GYM_PROFILE_SETTING_FIELDS:
            if key in req_settings:
                next_settings[key] = req_settings[key]
        gym.settings = next_settings


def _notify_gym_owners_of_profile_request(
    db: Session,
    gym: Gym,
    requester: User,
    request_id: str,
    change_count: int,
) -> None:
    owners = db.scalars(
        select(User).where(
            User.gym_id == gym.id,
            User.role == "gym_owner",
            User.is_active.is_(True),
        )
    ).all()
    requester_name = requester.full_name or requester.email or "Reception"
    for owner in owners:
        db.add(
            Notification(
                gym_id=gym.id,
                user_id=owner.id,
                title="Gym Profile Approval Requested",
                body=f"{requester_name} requested {change_count} change(s) to {gym.name}'s profile. Review and approve in Settings.",
                channel="in_app",
                payload={
                    "category": "gym_profile_approval",
                    "route": "Profile",
                    "params": {"view": "gym_profile"},
                    "request_id": request_id,
                },
                created_by=requester.id,
                updated_by=requester.id,
            )
        )


def _notify_requester_of_decision(
    db: Session,
    gym: Gym,
    requester_id_str: str,
    reviewer: User,
    decision: str,
    request_id: str,
    review_note: str | None,
) -> None:
    try:
        requester_uuid = UUID(str(requester_id_str))
    except (ValueError, TypeError):
        return
    reviewer_name = reviewer.full_name or reviewer.email or "Gym Owner"
    title = (
        "Gym Profile Changes Approved"
        if decision == "approved"
        else "Gym Profile Changes Rejected"
    )
    body = (
        f"{reviewer_name} approved your gym profile changes. They are now live."
        if decision == "approved"
        else f"{reviewer_name} rejected your gym profile change request."
    )
    if review_note:
        body = f"{body} Note: {review_note}"
    db.add(
        Notification(
            gym_id=gym.id,
            user_id=requester_uuid,
            title=title,
            body=body[:1200],
            channel="in_app",
            payload={
                "category": "gym_profile_approval",
                "route": "Profile",
                "params": {"view": "gym_profile"},
                "request_id": request_id,
                "decision": decision,
            },
            created_by=reviewer.id,
            updated_by=reviewer.id,
        )
    )


def _serialize_profile_request(raw: dict[str, Any], gym_id: UUID) -> GymProfileChangeRequestRead:
    return GymProfileChangeRequestRead(
        id=str(raw["id"]),
        gym_id=gym_id,
        status=str(raw.get("status", "pending")),
        requested_by=str(raw.get("requested_by", "")),
        requested_by_name=str(raw.get("requested_by_name", "Reception")),
        requested_by_role=str(raw.get("requested_by_role", "receptionist")),
        requested_at=datetime.fromisoformat(raw["requested_at"]) if isinstance(raw.get("requested_at"), str) else raw["requested_at"],
        note=raw.get("note"),
        proposed_data=dict(raw.get("proposed_data") or {}),
        changes=list(raw.get("changes") or []),
        reviewed_by=raw.get("reviewed_by"),
        reviewed_by_name=raw.get("reviewed_by_name"),
        reviewed_at=datetime.fromisoformat(raw["reviewed_at"]) if isinstance(raw.get("reviewed_at"), str) else raw.get("reviewed_at"),
        review_note=raw.get("review_note"),
    )


@router.get("/me/profile-change-requests", response_model=list[GymProfileChangeRequestRead])
def list_gym_profile_change_requests(
    gym_id: UUID = Depends(get_current_gym_id),
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
) -> list[GymProfileChangeRequestRead]:
    if current_user.role not in {"gym_owner", "super_admin", "receptionist"}:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="You are not permitted to view gym profile change requests.",
        )
    gym = db.scalar(select(Gym).where(Gym.id == gym_id, Gym.is_active.is_(True)))
    if gym is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Gym was not found.")
    raw_requests = list((gym.settings or {}).get("profile_change_requests", []))
    raw_requests.sort(key=lambda item: str(item.get("requested_at", "")), reverse=True)
    return [_serialize_profile_request(item, gym.id) for item in raw_requests]


@router.post("/me/profile-change-requests", response_model=GymProfileChangeRequestRead, status_code=201)
def create_gym_profile_change_request(
    payload: GymProfileChangeRequestCreate,
    gym_id: UUID = Depends(get_current_gym_id),
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
) -> GymProfileChangeRequestRead:
    if current_user.role != "receptionist":
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Only reception staff submit gym profile change requests for owner approval.",
        )
    gym = db.scalar(select(Gym).where(Gym.id == gym_id, Gym.is_active.is_(True)).with_for_update())
    if gym is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Gym was not found.")

    proposed = _sanitize_profile_change_payload(payload)
    diffs = _compute_gym_profile_diffs(gym, proposed)
    if not diffs:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="No changes detected in the submitted gym profile.",
        )

    now = datetime.now(UTC)
    request_id = f"GPR-{uuid4().hex[:8].upper()}"
    next_settings = dict(gym.settings or {})
    existing = [dict(item) for item in next_settings.get("profile_change_requests", [])]
    for item in existing:
        if item.get("status") == "pending" and str(item.get("requested_by")) == str(current_user.id):
            item["status"] = "superseded"

    new_record = {
        "id": request_id,
        "status": "pending",
        "requested_by": str(current_user.id),
        "requested_by_name": current_user.full_name or current_user.email or "Reception",
        "requested_by_role": current_user.role,
        "requested_at": now.isoformat(),
        "note": (payload.note or "").strip() or None,
        "proposed_data": proposed,
        "changes": diffs,
        "reviewed_by": None,
        "reviewed_by_name": None,
        "reviewed_at": None,
        "review_note": None,
    }
    existing.insert(0, new_record)
    next_settings["profile_change_requests"] = existing[:50]
    gym.settings = next_settings
    gym.updated_by = current_user.id

    db.add(
        AuditLog(
            gym_id=gym.id,
            actor_user_id=current_user.id,
            action="gym.profile_change_requested",
            resource_type="gym",
            resource_id=gym.id,
            extra_data={"request_id": request_id, "changed_fields": [d["field"] for d in diffs]},
            created_by=current_user.id,
            updated_by=current_user.id,
        )
    )
    _notify_gym_owners_of_profile_request(db, gym, current_user, request_id, len(diffs))
    db.commit()
    return _serialize_profile_request(new_record, gym.id)


@router.post("/me/profile-change-requests/{request_id}/approve", response_model=GymProfileChangeDecisionResponse)
def approve_gym_profile_change_request(
    request_id: str,
    payload: GymProfileChangeDecision | None = None,
    gym_id: UUID = Depends(get_current_gym_id),
    db: Session = Depends(get_db),
    current_user: User = Depends(require_permission(PermissionCode.CONFIGURE_GYM)),
) -> GymProfileChangeDecisionResponse:
    if current_user.role not in {"gym_owner", "super_admin"}:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Only the gym owner can approve gym profile changes.",
        )
    gym = db.scalar(select(Gym).where(Gym.id == gym_id, Gym.is_active.is_(True)).with_for_update())
    if gym is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Gym was not found.")

    next_settings = dict(gym.settings or {})
    requests = [dict(item) for item in next_settings.get("profile_change_requests", [])]
    target_idx = next((idx for idx, item in enumerate(requests) if str(item.get("id")) == request_id), None)
    if target_idx is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Profile change request was not found.")
    if requests[target_idx].get("status") != "pending":
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail="This profile change request has already been processed.")

    now = datetime.now(UTC)
    clean_note = ((payload.review_note if payload else None) or "").strip() or None
    _apply_approved_gym_profile(gym, dict(requests[target_idx].get("proposed_data") or {}))

    updated_settings = dict(gym.settings or {})
    requests[target_idx]["status"] = "approved"
    requests[target_idx]["reviewed_by"] = str(current_user.id)
    requests[target_idx]["reviewed_by_name"] = current_user.full_name or current_user.email or "Gym Owner"
    requests[target_idx]["reviewed_at"] = now.isoformat()
    requests[target_idx]["review_note"] = clean_note
    updated_settings["profile_change_requests"] = requests
    gym.settings = updated_settings
    gym.updated_by = current_user.id

    db.add(
        AuditLog(
            gym_id=gym.id,
            actor_user_id=current_user.id,
            action="gym.profile_change_approved",
            resource_type="gym",
            resource_id=gym.id,
            extra_data={"request_id": request_id, "review_note": clean_note},
            created_by=current_user.id,
            updated_by=current_user.id,
        )
    )
    _notify_requester_of_decision(
        db, gym, str(requests[target_idx].get("requested_by", "")), current_user, "approved", request_id, clean_note
    )
    db.commit()
    db.refresh(gym)
    return GymProfileChangeDecisionResponse(
        request=_serialize_profile_request(requests[target_idx], gym.id),
        gym=GymRead.model_validate(gym),
    )


@router.post("/me/profile-change-requests/{request_id}/reject", response_model=GymProfileChangeDecisionResponse)
def reject_gym_profile_change_request(
    request_id: str,
    payload: GymProfileChangeDecision | None = None,
    gym_id: UUID = Depends(get_current_gym_id),
    db: Session = Depends(get_db),
    current_user: User = Depends(require_permission(PermissionCode.CONFIGURE_GYM)),
) -> GymProfileChangeDecisionResponse:
    if current_user.role not in {"gym_owner", "super_admin"}:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Only the gym owner can reject gym profile changes.",
        )
    gym = db.scalar(select(Gym).where(Gym.id == gym_id, Gym.is_active.is_(True)).with_for_update())
    if gym is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Gym was not found.")

    next_settings = dict(gym.settings or {})
    requests = [dict(item) for item in next_settings.get("profile_change_requests", [])]
    target_idx = next((idx for idx, item in enumerate(requests) if str(item.get("id")) == request_id), None)
    if target_idx is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Profile change request was not found.")
    if requests[target_idx].get("status") != "pending":
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail="This profile change request has already been processed.")

    now = datetime.now(UTC)
    clean_note = ((payload.review_note if payload else None) or "").strip() or None
    requests[target_idx]["status"] = "rejected"
    requests[target_idx]["reviewed_by"] = str(current_user.id)
    requests[target_idx]["reviewed_by_name"] = current_user.full_name or current_user.email or "Gym Owner"
    requests[target_idx]["reviewed_at"] = now.isoformat()
    requests[target_idx]["review_note"] = clean_note
    next_settings["profile_change_requests"] = requests
    gym.settings = next_settings
    gym.updated_by = current_user.id

    db.add(
        AuditLog(
            gym_id=gym.id,
            actor_user_id=current_user.id,
            action="gym.profile_change_rejected",
            resource_type="gym",
            resource_id=gym.id,
            extra_data={"request_id": request_id, "review_note": clean_note},
            created_by=current_user.id,
            updated_by=current_user.id,
        )
    )
    _notify_requester_of_decision(
        db, gym, str(requests[target_idx].get("requested_by", "")), current_user, "rejected", request_id, clean_note
    )
    db.commit()
    db.refresh(gym)
    return GymProfileChangeDecisionResponse(
        request=_serialize_profile_request(requests[target_idx], gym.id),
        gym=GymRead.model_validate(gym),
    )


@router.post("/me/profile-change-requests/{request_id}/cancel", response_model=GymProfileChangeRequestRead)
def cancel_gym_profile_change_request(
    request_id: str,
    gym_id: UUID = Depends(get_current_gym_id),
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
) -> GymProfileChangeRequestRead:
    if current_user.role != "receptionist":
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Only the requesting reception user can cancel a pending request.",
        )
    gym = db.scalar(select(Gym).where(Gym.id == gym_id, Gym.is_active.is_(True)).with_for_update())
    if gym is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Gym was not found.")

    next_settings = dict(gym.settings or {})
    requests = [dict(item) for item in next_settings.get("profile_change_requests", [])]
    target_idx = next((idx for idx, item in enumerate(requests) if str(item.get("id")) == request_id), None)
    if target_idx is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Profile change request was not found.")
    if str(requests[target_idx].get("requested_by")) != str(current_user.id):
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="You can only cancel your own pending requests.")
    if requests[target_idx].get("status") != "pending":
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail="This profile change request has already been processed.")

    requests[target_idx]["status"] = "cancelled"
    next_settings["profile_change_requests"] = requests
    gym.settings = next_settings
    gym.updated_by = current_user.id
    db.add(
        AuditLog(
            gym_id=gym.id,
            actor_user_id=current_user.id,
            action="gym.profile_change_cancelled",
            resource_type="gym",
            resource_id=gym.id,
            extra_data={"request_id": request_id},
            created_by=current_user.id,
            updated_by=current_user.id,
        )
    )
    db.commit()
    return _serialize_profile_request(requests[target_idx], gym.id)


@router.get("/me/subscription", response_model=GymSoftwareSubscriptionRead)
def get_my_subscription(
    gym_id: UUID = Depends(get_current_gym_id),
    db: Session = Depends(get_db),
    current_user: User = Depends(require_permission(PermissionCode.CONFIGURE_GYM)),
) -> GymSoftwareSubscriptionRead:
    subscription = db.scalar(select(Subscription).where(Subscription.gym_id == gym_id))
    plan = None
    if subscription and getattr(subscription, "platform_plan_id", None):
        plan = db.scalar(select(PlatformPlan).where(PlatformPlan.id == subscription.platform_plan_id))

    gym = db.scalar(select(Gym).where(Gym.id == gym_id))
    settings = (gym.settings if gym else {}) or {}

    raw_invoices = settings.get("software_invoices", [])
    invoices = []
    dues_cents = 0
    if raw_invoices:
        for inv in raw_invoices:
            invoice_obj = GymInvoiceRead(**inv)
            invoices.append(invoice_obj)
            if invoice_obj.status == "unpaid":
                dues_cents += int(invoice_obj.amount_cents or 0)
    elif subscription:
        period_str = f"{subscription.created_at.strftime('%b %Y')} – {(subscription.current_period_ends_at or datetime.now(UTC)).strftime('%b %Y')}"
        invoices.append(GymInvoiceRead(
            invoice_number=f"INV-PF-{subscription.created_at.strftime('%Y-%m')}",
            period=period_str,
            issued_at=subscription.created_at,
            amount_cents=subscription.amount_cents,
            currency=plan.currency if plan else "INR",
            status="paid" if subscription.status == "active" else "unpaid",
            pdf_url=None,
        ))

    plan_name = subscription.plan_name if subscription else (settings.get("platform_activation_plan") or "No active plan")
    tier_slug = (plan.slug if plan else "none").lower()
    status_str = subscription.status if subscription else "inactive"
    amount_cents = subscription.amount_cents if subscription else (plan.price_cents if plan else 0)
    currency = plan.currency if plan else "INR"
    billing_period = plan.billing_period if plan else "month"

    return GymSoftwareSubscriptionRead(
        id=subscription.id if subscription else None,
        plan_name=plan_name,
        tier_slug=tier_slug,
        status=status_str,
        amount_cents=amount_cents or 0,
        currency=currency,
        billing_period=billing_period,
        trial_started_at=subscription.trial_started_at if subscription else None,
        current_period_ends_at=subscription.current_period_ends_at if subscription else None,
        dues_cents=dues_cents,
        invoices=invoices,
        pending_renewal_request=settings.get("platform_renewal_request"),
    )


@router.post("/me/subscription/renewal-request", response_model=GymSubscriptionRenewalResponse, status_code=201)
def request_subscription_renewal(
    payload: GymSubscriptionRenewalRequest,
    gym_id: UUID = Depends(get_current_gym_id),
    db: Session = Depends(get_db),
    current_user: User = Depends(require_permission(PermissionCode.CONFIGURE_GYM)),
) -> GymSubscriptionRenewalResponse:
    if current_user.role != "gym_owner":
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Only the gym owner can submit a platform subscription renewal request.",
        )
    gym = db.scalar(select(Gym).where(Gym.id == gym_id, Gym.is_active.is_(True)).with_for_update())
    if gym is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Gym was not found.")
    plan = db.scalar(
        select(PlatformPlan).where(
            PlatformPlan.id == payload.platform_plan_id,
            PlatformPlan.is_active.is_(True),
        )
    )
    if plan is None:
        raise HTTPException(status_code=status.HTTP_422_UNPROCESSABLE_ENTITY, detail="Select an active platform plan.")

    now = datetime.now(UTC)
    ticket_id = f"RNW-{random.randint(1000, 9999)}"
    clean_ref = payload.payment_reference.strip()
    clean_note = payload.note.strip()
    renewal_record = {
        "ticket_id": ticket_id,
        "plan_id": str(plan.id),
        "plan_name": plan.name,
        "amount_cents": plan.price_cents or 0,
        "currency": plan.currency,
        "billing_period": plan.billing_period,
        "payment_reference": clean_ref or None,
        "note": clean_note or None,
        "status": "pending_review",
        "requested_at": now.isoformat(),
        "requested_by": str(current_user.id),
    }

    summary = f"Platform renewal request: {plan.name}"
    details_parts = [
        f"Requested plan: {plan.name} ({plan.currency} {(plan.price_cents or 0) / 100:.2f}/{plan.billing_period})",
    ]
    if clean_ref:
        details_parts.append(f"Payment reference: {clean_ref}")
    if clean_note:
        details_parts.append(f"Note: {clean_note}")

    settings = dict(gym.settings or {})
    settings["platform_renewal_request"] = renewal_record
    tickets = list(settings.get("support_tickets", []))
    tickets.insert(
        0,
        {
            "id": ticket_id,
            "category": "billing",
            "summary": summary,
            "description": " | ".join(details_parts),
            "status": "Pending",
            "created_at": now.isoformat(),
            "created_by": str(current_user.id),
        },
    )
    settings["support_tickets"] = tickets
    gym.settings = settings
    gym.updated_by = current_user.id

    db.add(
        AuditLog(
            gym_id=gym.id,
            actor_user_id=current_user.id,
            action="gym.subscription_renewal_requested",
            resource_type="subscription",
            resource_id=gym.id,
            extra_data={"ticket_id": ticket_id, "platform_plan_id": str(plan.id), "plan_name": plan.name},
            created_by=current_user.id,
            updated_by=current_user.id,
        )
    )
    try:
        enqueue_support_ticket_notifications(db, gym, ticket_id, summary)
    except Exception:
        pass
    db.commit()
    return GymSubscriptionRenewalResponse(
        ticket_id=ticket_id,
        plan_id=plan.id,
        plan_name=plan.name,
        amount_cents=plan.price_cents or 0,
        currency=plan.currency,
        payment_reference=clean_ref or None,
        status="pending_review",
        requested_at=now,
        message=(
            f"Renewal request {ticket_id} submitted for {plan.name}. "
            "Your workspace will unlock automatically once platform activation is confirmed."
        ),
    )


@router.get("/me/support-tickets", response_model=list[GymSupportTicketRead])
def list_support_tickets(
    gym_id: UUID = Depends(get_current_gym_id),
    db: Session = Depends(get_db),
    _: User = Depends(require_permission(PermissionCode.CONFIGURE_GYM)),
) -> list[GymSupportTicketRead]:
    gym = db.scalar(select(Gym).where(Gym.id == gym_id))
    if gym is None:
        raise HTTPException(status_code=404, detail="Gym was not found.")
    raw_tickets = (gym.settings or {}).get("support_tickets", [])
    results = []
    for t in raw_tickets:
        replied_at_raw = t.get("replied_at")
        replied_at = (
            datetime.fromisoformat(replied_at_raw)
            if isinstance(replied_at_raw, str)
            else replied_at_raw
        )
        results.append(GymSupportTicketRead(
            id=t["id"],
            category=t["category"],
            summary=t["summary"],
            description=t["description"],
            status=t.get("status", "Resolved"),
            created_at=datetime.fromisoformat(t["created_at"]) if isinstance(t["created_at"], str) else t["created_at"],
            admin_reply=t.get("admin_reply"),
            replied_at=replied_at,
        ))
    return results


@router.post("/me/support-tickets", response_model=GymSupportTicketRead, status_code=201)
def create_support_ticket(
    payload: GymSupportTicketCreate,
    gym_id: UUID = Depends(get_current_gym_id),
    db: Session = Depends(get_db),
    current_user: User = Depends(require_permission(PermissionCode.CONFIGURE_GYM)),
) -> GymSupportTicketRead:
    gym = db.scalar(select(Gym).where(Gym.id == gym_id).with_for_update())
    if gym is None:
        raise HTTPException(status_code=404, detail="Gym was not found.")
    ticket_id = f"TKT-{random.randint(1000, 9999)}"
    now = datetime.now(UTC)
    ticket_data = {
        "id": ticket_id,
        "category": payload.category,
        "summary": payload.summary,
        "description": payload.description,
        "status": "Pending",
        "created_at": now.isoformat(),
        "created_by": str(current_user.id),
    }
    settings = dict(gym.settings or {})
    tickets = list(settings.get("support_tickets", []))
    tickets.insert(0, ticket_data)
    settings["support_tickets"] = tickets
    gym.settings = settings
    gym.updated_by = current_user.id
    db.add(AuditLog(
        gym_id=gym.id,
        actor_user_id=current_user.id,
        action="gym.support_ticket_created",
        resource_type="support_ticket",
        extra_data={"ticket_id": ticket_id, "category": payload.category},
        created_by=current_user.id,
        updated_by=current_user.id,
    ))
    try:
        enqueue_support_ticket_notifications(db, gym, ticket_id, payload.summary)
    except Exception:
        pass
    db.commit()
    return GymSupportTicketRead(
        id=ticket_id,
        category=payload.category,
        summary=payload.summary,
        description=payload.description,
        status="Pending",
        created_at=now,
    )


@router.post("/me/deletion-request", response_model=MessageResponse)
def request_gym_deletion(
    payload: GymDeletionRequest,
    gym_id: UUID = Depends(get_current_gym_id),
    db: Session = Depends(get_db),
    current_user: User = Depends(require_permission(PermissionCode.CONFIGURE_GYM)),
) -> MessageResponse:
    if not verify_password(payload.password, current_user.hashed_password):
        raise HTTPException(status_code=401, detail="Password verification failed.")
    if payload.confirmation_text.strip().upper() != "REQUEST DELETION":
        raise HTTPException(status_code=400, detail='Type "REQUEST DELETION" to confirm.')

    gym = db.scalar(select(Gym).where(Gym.id == gym_id).with_for_update())
    if gym is None:
        raise HTTPException(status_code=404, detail="Gym was not found.")
    now = datetime.now(UTC)
    settings = dict(gym.settings or {})
    settings["deletion_request"] = {
        "requested_at": now.isoformat(),
        "requested_by": str(current_user.id),
        "reason": payload.reason,
        "status": "pending_compliance_review",
    }
    gym.settings = settings
    gym.updated_by = current_user.id
    db.add(AuditLog(
        gym_id=gym.id,
        actor_user_id=current_user.id,
        action="gym.deletion_requested",
        resource_type="gym",
        resource_id=gym.id,
        extra_data={"reason": payload.reason},
        created_by=current_user.id,
        updated_by=current_user.id,
    ))
    try:
        enqueue_deletion_request_notifications(db, gym, payload.reason)
    except Exception:
        pass
    db.commit()
    return MessageResponse(
        message="Account deletion request submitted for compliance review. Records are protected per audit rules."
    )



@router.get("/{gym_id}", response_model=GymRead)
def get_gym(
    gym_id: UUID,
    db: Session = Depends(get_db),
    _: User = Depends(require_super_admin),
) -> Gym:
    gym = db.scalar(select(Gym).where(Gym.id == gym_id))
    if gym is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Gym was not found.")
    return gym


@router.patch("/{gym_id}", response_model=GymRead)
def update_gym_by_super_admin(
    gym_id: UUID,
    payload: GymAdminUpdate,
    db: Session = Depends(get_db),
    current_user: User = Depends(require_super_admin),
) -> Gym:
    gym = db.scalar(select(Gym).where(Gym.id == gym_id).with_for_update())
    if gym is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Gym was not found.")
    changes = payload.model_dump(exclude_unset=True)
    settings = dict(gym.settings or {})
    for setting_key in ("verified", "trial_available"):
        if setting_key in changes and changes[setting_key] is not None:
            settings[setting_key] = changes.pop(setting_key)
    for field, value in changes.items():
        if field == "name" and value is None:
            continue
        if field == "timezone" and value is None:
            continue
        setattr(gym, field, value)
    gym.settings = settings
    gym.updated_by = current_user.id
    db.add(AuditLog(
        gym_id=gym.id,
        actor_user_id=current_user.id,
        action="gym.updated_by_super_admin",
        resource_type="gym",
        resource_id=gym.id,
        extra_data={"changed_fields": sorted(payload.model_dump(exclude_unset=True).keys())},
        created_by=current_user.id,
        updated_by=current_user.id,
    ))
    db.commit()
    db.refresh(gym)
    return gym


@router.post("/{gym_id}/suspend", response_model=GymRead)
def suspend_gym(
    gym_id: UUID,
    reason: str = Query(default="manual", pattern="^(manual|platform_unpaid)$"),
    db: Session = Depends(get_db),
    current_user: User = Depends(require_super_admin),
) -> Gym:
    gym = db.scalar(select(Gym).where(Gym.id == gym_id, Gym.is_active.is_(True)))
    if gym is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Gym was not found.")
    gym.status = GymStatus.SUSPENDED.value
    cleaned_settings = {
        k: v
        for k, v in (gym.settings or {}).items()
        if not k.startswith("payment_grace_")
    }
    gym.settings = {**cleaned_settings, "suspension_reason": reason}
    gym.updated_by = current_user.id
    db.add(AuditLog(gym_id=gym.id, actor_user_id=current_user.id, action="gym.suspended", resource_type="gym", resource_id=gym.id, extra_data={"reason": reason}, created_by=current_user.id, updated_by=current_user.id))
    db.commit()
    db.refresh(gym)
    return gym


@router.delete("/{gym_id}", response_model=MessageResponse)
def delete_gym(
    gym_id: UUID,
    db: Session = Depends(get_db),
    current_user: User = Depends(require_super_admin),
) -> MessageResponse:
    gym = db.scalar(select(Gym).where(Gym.id == gym_id, Gym.is_active.is_(True)))
    if gym is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Gym was not found.")
    gym.status = GymStatus.DELETED.value
    gym.is_active = False
    gym.updated_by = current_user.id
    db.add(AuditLog(gym_id=gym.id, actor_user_id=current_user.id, action="gym.deleted", resource_type="gym", resource_id=gym.id, extra_data={}, created_by=current_user.id, updated_by=current_user.id))
    db.commit()
    return MessageResponse(message="Gym was deleted.")
