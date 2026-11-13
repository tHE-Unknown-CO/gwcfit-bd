"""Transactional notification outbox. Callers own the business transaction."""
import logging
import random
from datetime import UTC, datetime, timedelta
from uuid import UUID, uuid4

from sqlalchemy import String, cast, exists, select, update
from sqlalchemy.dialects.postgresql import insert

from app.models.enums import PermissionCode, RoleName
from app.models.member import Member
from app.models.notification import Notification, NotificationDelivery, NotificationEvent, NotificationPreference
from app.models.trainer import Trainer
from app.models.user import User
from app.permissions.rbac import has_permission

logger = logging.getLogger(__name__)
ROLES = {role.value for role in RoleName}
MAX_ATTEMPTS = 8


def trainer_notification_scope(user):
    """Fail closed when a trainer notification lacks trusted member provenance."""
    if getattr(user, "role", None) != "trainer" or not hasattr(user, "gym_id"):
        return True
    return exists(select(1).select_from(NotificationDelivery)
        .join(NotificationEvent, NotificationEvent.id == NotificationDelivery.event_id)
        .join(Member, cast(Member.id, String) == NotificationEvent.data["member_id"].as_string())
        .join(Trainer, Trainer.id == Member.trainer_id)
        .where(NotificationDelivery.notification_id == Notification.id,
            NotificationDelivery.user_id == user.id, NotificationDelivery.channel == "in_app",
            NotificationEvent.gym_id == user.gym_id, Member.gym_id == user.gym_id,
            Trainer.gym_id == user.gym_id, Trainer.user_id == user.id,
            Member.is_active.is_(True), Trainer.is_active.is_(True)))


def enqueue_event(db, *, event_key: str, event_type: str, gym_id: UUID | None,
                  roles: list[str], title: str, body: str, category: str,
                  member_id: UUID | None = None, permission: str | None = None):
    """Insert without committing; use the same session as the business write."""
    if not event_key or len(event_key) > 255 or not event_type or len(event_type) > 100:
        raise ValueError("Invalid notification event identity")
    if not roles or not set(roles) <= ROLES or (gym_id is None and set(roles) != {"super_admin"}):
        raise ValueError("Invalid notification audience")
    if gym_id is not None and "super_admin" in roles:
        raise ValueError("Platform and gym audiences must be separate events")
    if any(role in roles for role in ("receptionist", "sub_admin")) and permission is None:
        raise ValueError("Staff audiences require an explicit permission")
    if any(role in roles for role in ("member", "trainer")) and member_id is None:
        raise ValueError("Member and trainer recipients require a member assignment")
    if permission is not None:
        PermissionCode(permission)
    if not title or len(title) > 180 or not body or len(body) > 1200 or not category or len(category) > 80:
        raise ValueError("Invalid notification content")
    data = {"roles": roles, "title": title, "body": body, "category": category,
            "member_id": str(member_id) if member_id else None, "permission": permission}
    result = db.execute(insert(NotificationEvent).values(id=uuid4(), event_key=event_key,
        event_type=event_type, gym_id=gym_id, data=data).on_conflict_do_nothing(
            index_elements=[NotificationEvent.event_key]).returning(NotificationEvent.id))
    created = result.scalar_one_or_none()
    if created is None:
        existing = db.scalar(select(NotificationEvent).where(NotificationEvent.event_key == event_key))
        if existing is None or existing.gym_id != gym_id or existing.event_type != event_type or existing.data != data:
            raise ValueError("Notification event key conflicts with a different event")
    return created


def resolve_recipients(db, event):
    data = event.data
    roles = set(data["roles"])
    statement = select(User).where(User.is_active.is_(True), User.role.in_(roles))
    if event.gym_id is None:
        statement = statement.where(User.role == "super_admin")
    else:
        statement = statement.where(User.gym_id == event.gym_id, User.role != "super_admin")
    users = db.scalars(statement).all()
    member = None
    if data.get("member_id"):
        member = db.scalar(select(Member).where(Member.id == UUID(data["member_id"]),
            Member.gym_id == event.gym_id, Member.is_active.is_(True)))
    trainer_user_id = None
    if member and member.trainer_id:
        trainer_user_id = db.scalar(select(Trainer.user_id).where(Trainer.id == member.trainer_id,
            Trainer.gym_id == event.gym_id, Trainer.is_active.is_(True)))
    permission = PermissionCode(data["permission"]) if data.get("permission") else None
    return [user for user in users if (permission is None or has_permission(user, permission))
            and (user.role != "member" or (member is not None and member.user_id == user.id))
            and (user.role != "trainer" or (member is not None and trainer_user_id == user.id))]


def process_events(db, limit=50):
    """Lock bounded events while writing local DB records; no network calls here."""
    events = db.scalars(select(NotificationEvent).where(NotificationEvent.status.in_(["pending", "retry"]),
        NotificationEvent.available_at <= datetime.now(UTC)).order_by(NotificationEvent.created_at)
        .limit(limit).with_for_update(skip_locked=True)).all()
    for event in events:
        try:
            with db.begin_nested():
                for user in resolve_recipients(db, event):
                    delivery_id = uuid4()
                    inserted = db.execute(insert(NotificationDelivery).values(id=delivery_id, event_id=event.id,
                        user_id=user.id, channel="in_app", status="pending").on_conflict_do_nothing(
                            constraint="uq_notification_event_recipient_channel").returning(NotificationDelivery.id)).scalar_one_or_none()
                    if inserted is None:
                        continue
                    category = event.data["category"]
                    preference = db.scalar(select(NotificationPreference).where(NotificationPreference.user_id == user.id,
                        NotificationPreference.category == category, NotificationPreference.channel == "in_app"))
                    enabled = category != "promotion" if preference is None else preference.enabled
                    if category == "promotion":
                        enabled = bool(preference and preference.enabled and preference.consent_at and preference.consent_version)
                    if category == "security":
                        enabled = True
                    delivery = db.get(NotificationDelivery, delivery_id)
                    if not enabled:
                        delivery.status = "suppressed"
                        continue
                    push_preference = db.scalar(select(NotificationPreference).where(NotificationPreference.user_id == user.id,
                        NotificationPreference.category == category, NotificationPreference.channel == "push"))
                    push_enabled = category != "promotion" if push_preference is None else push_preference.enabled
                    notification = Notification(id=uuid4(), user_id=user.id, gym_id=event.gym_id,
                        title=event.data["title"], body=event.data["body"], channel="in_app",
                        payload={"category": category, "event_type": event.event_type, "push_pending": push_enabled,
                                 "private_preview": True}, is_active=True)
                    db.add(notification)
                    db.flush()
                    delivery.notification_id = notification.id
                    delivery.status = "delivered"
                event.status = "completed"
                event.last_error = None
                db.flush()
        except Exception:
            logger.exception("Notification event processing failed: %s", event.id)
            event.attempts += 1
            event.status = "failed" if event.attempts >= MAX_ATTEMPTS else "retry"
            event.last_error = "processing_error"
            event.available_at = datetime.now(UTC) + timedelta(seconds=min(3600, 2 ** event.attempts) + random.uniform(0, 1))
    db.commit()


def expire_history(db, retention_days):
    """Optional soft retention; preserve rows and event identities for deduplication."""
    if not retention_days:
        return
    cutoff = datetime.now(UTC) - timedelta(days=retention_days)
    pending = select(NotificationDelivery.id).where(NotificationDelivery.notification_id == Notification.id,
        NotificationDelivery.channel == "push", NotificationDelivery.status.in_(["pending", "leased", "accepted", "receipt_pending", "retry"]))
    db.execute(update(Notification).where(Notification.is_active.is_(True), Notification.created_at < cutoff,
        ~pending.exists(), Notification.payload["push_pending"].as_boolean().is_not(True))
        .values(is_active=False, updated_at=datetime.now(UTC)))
    db.commit()
