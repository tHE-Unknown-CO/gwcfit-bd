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
    if any(role in roles for role in ("receptionist",)) and permission is None:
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


def _format_money_label(amount_cents: int, currency: str) -> str:
    code = (currency or "INR").upper()
    symbols = {"INR": "₹", "USD": "$", "EUR": "€", "GBP": "£"}
    major = amount_cents / 100
    formatted_num = f"{int(major):,}" if amount_cents % 100 == 0 else f"{major:,.2f}"
    prefix = symbols.get(code)
    return f"{prefix}{formatted_num}" if prefix else f"{code} {formatted_num}"


def get_gym_payment_review_recipients(db, gym_id: UUID) -> list[User]:
    """Return active gym owners and staff authorized to review/manage payments."""
    candidates = list(
        db.scalars(
            select(User).where(
                User.gym_id == gym_id,
                User.is_active.is_(True),
                User.role.in_(
                    (
                        RoleName.GYM_OWNER.value,
                        RoleName.RECEPTIONIST.value,
                    )
                ),
            )
        ).all()
    )
    return [
        u
        for u in candidates
        if u.role == RoleName.GYM_OWNER.value or has_permission(u, PermissionCode.MANAGE_PAYMENTS)
    ]


def notify_payment_approval_requested(
    db,
    *,
    gym_id: UUID,
    member_name: str,
    plan_name: str,
    amount_cents: int,
    currency: str,
    payment_id: UUID | None = None,
    reference: str | None = None,
    source: str = "invitation_checkout",
    actor_id: UUID | None = None,
) -> list[UUID]:
    """Insert immediate in-app + push-pending notifications for the gym owner & payment staff."""
    recipients = get_gym_payment_review_recipients(db, gym_id)
    if not recipients:
        return []

    clean_member = (member_name or "A new member").strip()
    clean_plan = (plan_name or "Membership").strip()
    amount_label = _format_money_label(max(0, int(amount_cents or 0)), currency)

    if source == "manual_qr":
        title = "New payment verification request"
        ref_part = f" (Ref: {reference})" if reference else ""
        body = (
            f"{clean_member} submitted a UPI/QR payment of {amount_label} for {clean_plan}{ref_part}. "
            "Review and approve under Payments."
        )
    else:
        title = "New member awaiting payment approval"
        price_part = f" ({amount_label})" if amount_cents and amount_cents > 0 else ""
        body = (
            f"{clean_member} created a profile for {clean_plan}{price_part} and is pending payment & approval. "
            "Review and activate under Payments."
        )

    recipient_ids: list[UUID] = []
    for recipient in recipients:
        db.add(
            Notification(
                id=uuid4(),
                gym_id=gym_id,
                user_id=recipient.id,
                title=title[:180],
                body=body[:1200],
                channel="in_app",
                payload={
                    "category": "payment_approval",
                    "event_type": "payment_approval_requested",
                    "route": "Payments",
                    "resource_id": str(payment_id) if payment_id else None,
                    "important": True,
                    "push_pending": True,
                    "source": source,
                },
                is_active=True,
                created_by=actor_id,
                updated_by=actor_id,
            )
        )
        recipient_ids.append(recipient.id)
    return recipient_ids


def publish_notifications_live(request, recipient_ids: list[UUID]) -> None:
    """Best-effort live WebSocket wakeup for connected gym owners/staff."""
    if not request or not recipient_ids:
        return
    hub = getattr(getattr(request, "app", None), "state", None)
    notification_hub = getattr(hub, "notification_hub", None)
    if notification_hub is None or not hasattr(notification_hub, "publish"):
        return
    for uid in recipient_ids:
        try:
            notification_hub.publish(str(uid))
        except Exception:
            pass


def publish_gym_payment_reviewers_live(db, request, gym_id: UUID | None) -> None:
    """Publish live notification refresh to all payment reviewers of a gym."""
    if not request or gym_id is None:
        return
    recipients = get_gym_payment_review_recipients(db, gym_id)
    publish_notifications_live(request, [u.id for u in recipients])
