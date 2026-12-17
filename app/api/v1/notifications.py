import logging
import asyncio
import time
from datetime import UTC, datetime
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Query, Request, status, WebSocket, WebSocketDisconnect
from fastapi.security import HTTPAuthorizationCredentials
from starlette.middleware.cors import CORSMiddleware
from sqlalchemy import false, select, func, text
from sqlalchemy.orm import Session

from app.database.session import get_db
from app.database.session import SessionLocal
from app.auth.jwt import decode_token
from app.core.config import get_settings
from app.dependencies.auth import get_current_user
from app.models.billing import Subscription
from app.models.enums import GymStatus, RoleName
from app.models.gym import Gym
from app.models.notification import Notification, NotificationDelivery, NotificationPreference
from app.models.audit import AuditLog
from app.models.user import User
from app.schemas.notifications import (
    BroadcastNotificationRequest,
    BroadcastNotificationResponse,
    DeliveryReview,
    NotificationBulkDeleteRequest,
    NotificationBulkDeleteResponse,
    NotificationPreferenceUpdate,
    NotificationRead,
    PushDevice,
)
from app.dependencies.permissions import require_super_admin
from app.services.platform_notifications import sync_platform_notifications
from app.services.notification_service import trainer_notification_scope

router = APIRouter(prefix="/notifications", tags=["notifications"])
logger = logging.getLogger(__name__)


def _uncertain_delivery():
    return (NotificationDelivery.last_error.in_(["legacy_outcome_unknown", "unknown_send_outcome"]) |
            ((NotificationDelivery.ticket_id.is_not(None)) &
             NotificationDelivery.last_error.in_(["receipt_missing", "transport_error"])))


def _authenticate_socket(token):
    claims = decode_token(token, expected_type="access")
    with SessionLocal() as db:
        user = get_current_user(HTTPAuthorizationCredentials(scheme="Bearer", credentials=token), db)
        return str(user.id), float(claims["exp"])


@router.websocket("/live")
async def live_notifications(socket: WebSocket):
    settings = get_settings()
    origin = socket.headers.get("origin")
    policy = CORSMiddleware(socket.app, allow_origins=settings.cors_origins, allow_origin_regex=settings.cors_origin_regex)
    if origin and not policy.is_allowed_origin(origin):
        await socket.close(code=4403)
        return
    await socket.accept()
    try:
        # Keep bearer tokens out of URLs, browser history, and access logs.
        message = await asyncio.wait_for(socket.receive_json(), timeout=10)
        token = message.get("access_token") if isinstance(message, dict) else None
        if not isinstance(token, str) or len(token) > 8192:
            await socket.close(code=4401)
            return
        user_id, expires = await asyncio.to_thread(_authenticate_socket, token)
        hub = socket.app.state.notification_hub
        if len(hub.subscribers.get(user_id, ())) >= 10:
            await socket.close(code=4429)
            return
        with hub.subscribe(user_id) as queue:
            await socket.send_json({"type": "ready"})
            last_auth = time.monotonic()
            while True:
                remaining = expires - time.time()
                if remaining <= 0:
                    await socket.close(code=4401)
                    return
                try:
                    await asyncio.wait_for(queue.get(), timeout=min(20, remaining))
                    kind = "notifications_changed"
                except TimeoutError:
                    kind = "heartbeat"
                if time.monotonic() - last_auth >= 20:
                    await asyncio.to_thread(_authenticate_socket, token)
                    last_auth = time.monotonic()
                await socket.send_json({"type": kind})
    except (HTTPException, ValueError, TimeoutError):
        await socket.close(code=4401)
    except WebSocketDisconnect:
        pass
    except Exception:
        logger.exception("Live notification connection failed")
        await socket.close(code=1011)


def _refresh_platform_history(db: Session, current_user: User) -> None:
    if current_user.role != "super_admin":
        return
    try:
        sync_platform_notifications(db, recipient_id=current_user.id)
    except Exception:
        # A failure in one event source must not hide already-saved alerts.
        # Roll back the failed transaction before querying notification storage.
        db.rollback()
        logger.exception("Platform notification refresh failed; serving saved history")


def _read(notification: Notification) -> NotificationRead:
    return NotificationRead(
        id=notification.id,
        title=notification.title,
        body=notification.body,
        channel=notification.channel,
        read_at=notification.read_at,
        created_at=notification.created_at,
        status="read" if notification.read_at else "unread",
        gym_name=notification.gym_name,
        category=(notification.payload or {}).get("category", "general"),
        important=(notification.payload or {}).get("important", False),
        route=(notification.payload or {}).get("route"),
        resource_id=(notification.payload or {}).get("resource_id"),
    )


def _scope(current_user: User):
    if getattr(current_user, "role", None) == "super_admin" or not hasattr(current_user, "gym_id"):
        return True
    return Notification.gym_id == current_user.gym_id if current_user.gym_id else false()


@router.get("", response_model=list[NotificationRead])
def list_notifications(
    unread_only: bool = Query(default=False),
    limit: int = Query(default=50, ge=1, le=100),
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
) -> list[NotificationRead]:
    # Materialize current platform events before reading the history. The bell
    # must also work when the periodic background monitor hasn't run yet.
    _refresh_platform_history(db, current_user)
    statement = select(Notification).where(
        Notification.user_id == current_user.id,
        Notification.is_active.is_(True),
        _scope(current_user),
        trainer_notification_scope(current_user),
    )
    if unread_only:
        statement = statement.where(Notification.read_at.is_(None))
    statement = statement.order_by(Notification.created_at.desc()).limit(limit)
    return [_read(item) for item in db.scalars(statement).all()]


@router.get("/unread-count")
def unread_count(db: Session = Depends(get_db), current_user: User = Depends(get_current_user)):
    _refresh_platform_history(db, current_user)
    count = db.scalar(select(func.count()).select_from(Notification).where(
        Notification.user_id == current_user.id, Notification.is_active.is_(True), Notification.read_at.is_(None), _scope(current_user), trainer_notification_scope(current_user)))
    return {"count": count or 0}


@router.post("/push-device", status_code=204)
def register_push_device(payload: PushDevice, db: Session = Depends(get_db), current_user: User = Depends(get_current_user)):
    # One physical token belongs to the currently signed-in account only.
    if hasattr(db, "execute"):
        db.execute(text("SELECT pg_advisory_xact_lock(hashtextextended(:token, 0))"), {"token": payload.token})
    if hasattr(db, "refresh"):
        db.refresh(current_user, with_for_update=True)
    owners = db.scalars(select(User).where(User.profile["push_tokens"].contains([payload.token])).with_for_update()).all()
    for owner in owners:
        owner.profile = {**owner.profile, "push_tokens": [t for t in owner.profile.get("push_tokens", []) if t != payload.token]}
    profile = dict(current_user.profile or {})
    profile["push_tokens"] = list(dict.fromkeys([*profile.get("push_tokens", []), payload.token]))[-10:]
    current_user.profile = profile
    db.commit()


@router.delete("/push-device", status_code=204)
def unregister_push_device(payload: PushDevice, db: Session = Depends(get_db), current_user: User = Depends(get_current_user)):
    current_user.profile = {**(current_user.profile or {}), "push_tokens": [t for t in (current_user.profile or {}).get("push_tokens", []) if t != payload.token]}
    db.commit()


@router.get("/preferences")
def list_preferences(db: Session = Depends(get_db), current_user: User = Depends(get_current_user)):
    preferences = db.scalars(select(NotificationPreference).where(NotificationPreference.user_id == current_user.id)).all()
    return [{"category": item.category, "channel": item.channel, "enabled": item.enabled,
             "consent_at": item.consent_at, "consent_version": item.consent_version,
             "quiet_start": item.quiet_start, "quiet_end": item.quiet_end, "timezone": item.timezone} for item in preferences]


@router.put("/preferences")
def update_preference(payload: NotificationPreferenceUpdate, db: Session = Depends(get_db), current_user: User = Depends(get_current_user)):
    from sqlalchemy.dialects.postgresql import insert
    now = datetime.now(UTC)
    consent_at = now if payload.enabled and payload.consent_version else None
    statement = insert(NotificationPreference).values(user_id=current_user.id, category=payload.category,
        channel=payload.channel, enabled=payload.enabled, consent_at=consent_at,
        consent_version=payload.consent_version if payload.enabled else None, quiet_start=payload.quiet_start,
        quiet_end=payload.quiet_end, timezone=payload.timezone, created_by=current_user.id, updated_by=current_user.id)
    db.execute(statement.on_conflict_do_update(constraint="uq_notification_preference", set_={
        "enabled": payload.enabled, "consent_at": consent_at, "consent_version": payload.consent_version if payload.enabled else None,
        "quiet_start": payload.quiet_start, "quiet_end": payload.quiet_end, "timezone": payload.timezone,
        "updated_by": current_user.id, "updated_at": now}))
    db.add(AuditLog(gym_id=current_user.gym_id, actor_user_id=current_user.id, action="notification.preference_updated",
        resource_type="notification_preference", extra_data={"category": payload.category, "channel": payload.channel, "enabled": payload.enabled}))
    db.commit()
    return {"category": payload.category, "channel": payload.channel, "enabled": payload.enabled,
            "consent_at": consent_at, "consent_version": payload.consent_version if payload.enabled else None,
            "quiet_start": payload.quiet_start, "quiet_end": payload.quiet_end, "timezone": payload.timezone}


@router.get("/delivery-review")
def list_uncertain_deliveries(limit: int = Query(default=50, ge=1, le=100), skip: int = Query(default=0, ge=0),
                              db: Session = Depends(get_db), _: User = Depends(require_super_admin)):
    reviewed = select(AuditLog.id).where(AuditLog.action == "notification.delivery_reviewed",
        AuditLog.resource_type == "notification_delivery", AuditLog.resource_id == NotificationDelivery.id).exists()
    rows = db.execute(select(NotificationDelivery, reviewed).where(NotificationDelivery.channel == "push",
        NotificationDelivery.status == "terminal_failure", _uncertain_delivery())
        .order_by(NotificationDelivery.created_at.desc(), NotificationDelivery.id).offset(skip).limit(limit)).all()
    return [{"id": delivery.id, "notification_id": delivery.notification_id, "reason": delivery.last_error,
             "created_at": delivery.created_at, "reviewed": was_reviewed} for delivery, was_reviewed in rows]


@router.post("/delivery-review/{delivery_id}")
def review_uncertain_delivery(delivery_id: UUID, payload: DeliveryReview, db: Session = Depends(get_db),
                              current_user: User = Depends(require_super_admin)):
    delivery = db.scalar(select(NotificationDelivery).where(NotificationDelivery.id == delivery_id,
        NotificationDelivery.channel == "push", NotificationDelivery.status == "terminal_failure",
        _uncertain_delivery()).with_for_update())
    if delivery is None:
        raise HTTPException(status_code=404, detail="Uncertain delivery was not found.")
    already_reviewed = db.scalar(select(AuditLog.id).where(AuditLog.action == "notification.delivery_reviewed",
        AuditLog.resource_type == "notification_delivery", AuditLog.resource_id == delivery.id))
    if already_reviewed is None:
        db.add(AuditLog(actor_user_id=current_user.id, action="notification.delivery_reviewed",
            resource_type="notification_delivery", resource_id=delivery.id,
            extra_data={"reason": delivery.last_error, "note": payload.note}))
        db.commit()
    return {"id": delivery.id, "reviewed": True, "status": delivery.status}


@router.patch("/read-all", response_model=list[NotificationRead])
@router.post("/read-all", response_model=list[NotificationRead])
def mark_all_notifications_read(
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
) -> list[NotificationRead]:
    _refresh_platform_history(db, current_user)
    now = datetime.now(UTC)
    items = db.scalars(select(Notification).where(
        Notification.user_id == current_user.id,
        Notification.is_active.is_(True),
        _scope(current_user),
        trainer_notification_scope(current_user),
    ).order_by(Notification.created_at.desc()).limit(200)).all()
    for item in items:
        if item.read_at is None:
            item.read_at = now
            item.payload = {**(item.payload or {}), "push_pending": False}
            item.updated_by = current_user.id
    db.commit()
    return [_read(item) for item in items]


@router.post("/clear-all")
@router.delete("")
def clear_all_notifications(
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
) -> dict[str, object]:
    _refresh_platform_history(db, current_user)
    now = datetime.now(UTC)
    items = db.scalars(select(Notification).where(
        Notification.user_id == current_user.id,
        Notification.is_active.is_(True),
        _scope(current_user),
        trainer_notification_scope(current_user),
    )).all()
    for item in items:
        item.is_active = False
        item.read_at = item.read_at or now
        item.payload = {**(item.payload or {}), "push_pending": False}
        item.updated_by = current_user.id
    db.commit()
    return {"status": "cleared", "cleared_count": len(items)}


@router.post("/delete-selected", response_model=NotificationBulkDeleteResponse)
def delete_selected_notifications(
    payload: NotificationBulkDeleteRequest,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
) -> NotificationBulkDeleteResponse:
    unique_ids = list(dict.fromkeys(payload.notification_ids))
    now = datetime.now(UTC)
    items = db.scalars(select(Notification).where(
        Notification.id.in_(unique_ids),
        Notification.user_id == current_user.id,
        Notification.is_active.is_(True),
        _scope(current_user),
        trainer_notification_scope(current_user),
    )).all()
    deleted_ids: list[UUID] = []
    for item in items:
        item.is_active = False
        item.read_at = item.read_at or now
        item.payload = {**(item.payload or {}), "push_pending": False}
        item.updated_by = current_user.id
        deleted_ids.append(item.id)
    db.commit()
    return NotificationBulkDeleteResponse(
        status="deleted",
        deleted_count=len(deleted_ids),
        deleted_ids=deleted_ids,
    )


@router.delete("/{notification_id}")
def dismiss_notification(
    notification_id: UUID,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
) -> dict[str, str]:
    notification = db.scalar(select(Notification).where(
        Notification.id == notification_id,
        Notification.user_id == current_user.id,
        Notification.is_active.is_(True),
        _scope(current_user),
        trainer_notification_scope(current_user),
    ))
    if notification is None:
        raise HTTPException(status_code=404, detail="Notification was not found.")
    notification.is_active = False
    notification.read_at = notification.read_at or datetime.now(UTC)
    notification.payload = {**(notification.payload or {}), "push_pending": False}
    notification.updated_by = current_user.id
    db.commit()
    return {"status": "dismissed", "id": str(notification_id)}


@router.patch("/{notification_id}/read", response_model=NotificationRead)
def mark_notification_read(
    notification_id: UUID,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
) -> NotificationRead:
    notification = db.scalar(select(Notification).where(
        Notification.id == notification_id,
        Notification.user_id == current_user.id,
        Notification.is_active.is_(True),
        _scope(current_user),
        trainer_notification_scope(current_user),
    ))
    if notification is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Notification was not found.")
    notification.read_at = notification.read_at or datetime.now(UTC)
    notification.updated_by = current_user.id
    db.commit()
    db.refresh(notification)
    return _read(notification)


@router.post("/broadcast", response_model=BroadcastNotificationResponse, status_code=201)
def broadcast_platform_announcement(
    payload: BroadcastNotificationRequest,
    request: Request,
    db: Session = Depends(get_db),
    actor: User = Depends(require_super_admin),
) -> BroadcastNotificationResponse:
    roles = [RoleName.GYM_OWNER.value]
    if payload.include_staff:
        roles.extend([RoleName.RECEPTIONIST.value, RoleName.TRAINER.value])

    target_gym_ids: list[UUID] | None = None
    if payload.audience == "gym":
        gym = db.scalar(select(Gym).where(Gym.id == payload.gym_id, Gym.is_active.is_(True)))
        if gym is None:
            raise HTTPException(status_code=404, detail="Target gym was not found.")
        target_gym_ids = [gym.id]
    elif payload.audience == "active_owners":
        target_gym_ids = list(
            db.scalars(
                select(Gym.id).where(Gym.is_active.is_(True), Gym.status == GymStatus.ACTIVE.value)
            ).all()
        )
    elif payload.audience == "trial_owners":
        target_gym_ids = list(
            db.scalars(
                select(Subscription.gym_id).where(Subscription.status.in_(["trialing", "trial"]))
            ).all()
        )

    stmt = select(User).where(User.is_active.is_(True), User.role.in_(roles))
    if target_gym_ids is not None:
        if not target_gym_ids:
            return BroadcastNotificationResponse(
                recipients_count=0,
                message="No matching recipients found for this audience.",
            )
        stmt = stmt.where(User.gym_id.in_(target_gym_ids))

    recipients = list(db.scalars(stmt).all())
    for recipient in recipients:
        db.add(
            Notification(
                gym_id=recipient.gym_id,
                user_id=recipient.id,
                title=payload.title[:180],
                body=payload.body[:1200],
                channel="in_app",
                payload={
                    "category": "announcement",
                    "route": "Notifications",
                    "important": payload.important,
                    "push_pending": True,
                },
                created_by=actor.id,
                updated_by=actor.id,
            )
        )

    db.add(
        AuditLog(
            gym_id=payload.gym_id if payload.audience == "gym" else None,
            actor_user_id=actor.id,
            action="notification.broadcast_sent",
            resource_type="notification",
            extra_data={
                "audience": payload.audience,
                "include_staff": payload.include_staff,
                "recipients_count": len(recipients),
                "title": payload.title[:120],
            },
            created_by=actor.id,
            updated_by=actor.id,
        )
    )
    db.commit()

    hub = getattr(getattr(request, "app", None), "state", None)
    notification_hub = getattr(hub, "notification_hub", None)
    if notification_hub is not None and hasattr(notification_hub, "publish"):
        for recipient in recipients:
            try:
                notification_hub.publish(str(recipient.id))
            except Exception:
                pass

    return BroadcastNotificationResponse(
        recipients_count=len(recipients),
        message=f"Announcement sent to {len(recipients)} recipient{'s' if len(recipients) == 1 else ''}.",
    )
