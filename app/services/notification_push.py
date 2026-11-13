"""Durable Expo delivery, including import of legacy per-token tickets."""
import hashlib
import logging
import random
from datetime import UTC, datetime, timedelta
from uuid import uuid4
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

import httpx
from sqlalchemy import literal_column, or_, select
from sqlalchemy.dialects.postgresql import insert

from app.core.config import get_settings
from app.database.session import SessionLocal
from app.models.gym import Gym
from app.models.notification import Notification, NotificationDelivery, NotificationPreference
from app.models.user import User
from app.services.notification_service import trainer_notification_scope

logger = logging.getLogger(__name__)
MAX_ATTEMPTS = 8


def token_hash(token):
    return hashlib.sha256(token.encode()).hexdigest()


def import_pending(db):
    """Transfer legacy JSON state atomically; retain the original JSON for audit."""
    items = db.scalars(select(Notification).where(Notification.payload["push_pending"].as_boolean().is_(True))
                       .order_by(Notification.created_at).limit(100).with_for_update(skip_locked=True)).all()
    for item in items:
        user = db.get(User, item.user_id)
        tokens = (user.profile or {}).get("push_tokens", []) if user else []
        old = (item.payload or {}).get("push_deliveries", {})
        old = old if isinstance(old, dict) else {}
        for token in set(t for t in [*tokens, *old.keys()] if isinstance(t, str)):
            if not isinstance(token, str):
                continue
            state = old.get(token, {})
            malformed = not isinstance(state, dict)
            state = state if isinstance(state, dict) else {}
            legacy = state.get("state", "retry")
            ticket = state.get("ticket_id") if isinstance(state.get("ticket_id"), str) and state.get("ticket_id") else None
            status = {"accepted": "receipt_pending" if ticket else "terminal_failure", "delivered": "delivered",
                      "invalid": "terminal_failure", "failed": "terminal_failure", "retry": "retry"}.get(legacy, "terminal_failure")
            try:
                due = datetime.fromtimestamp(float(state.get("check_at" if ticket else "next_attempt_at", 0)), UTC)
                attempts = max(0, int(state.get("attempts", 0)))
            except (TypeError, ValueError, OverflowError, OSError):
                due, attempts = datetime.now(UTC), 0
            # The legacy retry format discarded receipt ticket IDs. Retrying such
            # entries could resend a message that Expo already accepted.
            if malformed or (legacy == "retry" and attempts > 0 and not ticket):
                status = "terminal_failure"
            if status == "retry" and not ticket and item.created_at < datetime.now(UTC) - timedelta(days=1):
                status = "suppressed"
            db.execute(insert(NotificationDelivery).values(id=uuid4(), event_id=None, user_id=item.user_id,
                notification_id=item.id, channel="push", device_hash=token_hash(token), status=status,
                ticket_id=ticket, attempts=attempts, available_at=due,
                last_error="legacy_outcome_unknown" if status == "terminal_failure" and (malformed or legacy in {"retry", "accepted"}) else None).on_conflict_do_nothing(
                    index_elements=[NotificationDelivery.notification_id, NotificationDelivery.device_hash],
                    index_where=(NotificationDelivery.channel == literal_column("'push'")) & NotificationDelivery.notification_id.is_not(None)))
        item.payload = {**item.payload, "push_pending": False, "push_migrated": True}
    db.commit()


def quiet_delay(preference, user, db, now):
    if not preference or preference.quiet_start is None or preference.quiet_end is None:
        return None
    gym = db.get(Gym, user.gym_id) if user.gym_id else None
    zone_name = preference.timezone or (gym.timezone if gym else "UTC")
    try:
        zone = ZoneInfo(zone_name)
    except (ZoneInfoNotFoundError, ValueError, TypeError):
        zone = ZoneInfo("UTC")
    local = now.astimezone(zone)
    start, end = preference.quiet_start, preference.quiet_end
    current = local.time().replace(tzinfo=None)
    quiet = start <= current < end if start < end else current >= start or current < end
    if not quiet:
        return None
    # Recheck periodically: this also handles DST transitions and preference changes.
    return now + timedelta(minutes=5)


def claim(db):
    now = datetime.now(UTC)
    delivery = db.scalar(select(NotificationDelivery).where(NotificationDelivery.channel == "push",
        or_((NotificationDelivery.status.in_(["pending", "retry", "accepted", "receipt_pending"])) &
            (NotificationDelivery.available_at <= now),
            (NotificationDelivery.status == "leased") & (NotificationDelivery.lease_until <= now)))
        .order_by(NotificationDelivery.available_at).limit(1).with_for_update(skip_locked=True))
    if not delivery:
        db.commit()
        return None
    if delivery.status == "leased" and delivery.lease_action == "send":
        # An interrupted request may have reached Expo. Never resend an unknown outcome.
        delivery.status, delivery.last_error = "terminal_failure", "unknown_send_outcome"
        delivery.lease_token, delivery.lease_until, delivery.lease_action = None, None, None
        db.commit()
        return None
    item, user = db.get(Notification, delivery.notification_id), db.get(User, delivery.user_id)
    if not item or not user or item.user_id != delivery.user_id or not user.is_active or (user.role != "super_admin" and item.gym_id != user.gym_id):
        delivery.status = "suppressed"
        db.commit()
        return None
    if not delivery.ticket_id and user.role == "trainer" and not db.scalar(select(Notification.id).where(
            Notification.id == item.id, trainer_notification_scope(user))):
        delivery.status = "suppressed"
        db.commit()
        return None
    # Receipt checks do not send content and must survive a read or token rotation.
    if not delivery.ticket_id and (item.read_at or not item.is_active):
        delivery.status = "suppressed"
        db.commit()
        return None
    category = (item.payload or {}).get("category", "general")
    pref = db.scalar(select(NotificationPreference).where(NotificationPreference.user_id == user.id,
        NotificationPreference.category == category, NotificationPreference.channel == "push"))
    if not delivery.ticket_id and ((pref and not pref.enabled) or (category == "promotion" and (not pref or not pref.enabled or not pref.consent_at or not pref.consent_version))):
        delivery.status = "suppressed"
        db.commit()
        return None
    tokens = (user.profile or {}).get("push_tokens", [])
    token = next((t for t in tokens if isinstance(t, str) and token_hash(t) == delivery.device_hash), None)
    if not token and not delivery.ticket_id:
        delivery.status = "suppressed"
        db.commit()
        return None
    delay = quiet_delay(pref, user, db, now)
    if delay and not delivery.ticket_id:
        delivery.available_at = delay
        db.commit()
        return None
    lease = uuid4()
    action = "receipt" if delivery.ticket_id else "send"
    delivery.status, delivery.lease_token, delivery.lease_until, delivery.lease_action = "leased", lease, now + timedelta(minutes=2), action
    if action == "send":
        delivery.attempts += 1
    data = {"notificationId": str(item.id), "receiverId": str(user.id),
            **{k: item.payload[k] for k in (("category", "important") if user.role == "trainer" else ("category", "route", "resource_id", "important")) if k in item.payload}}
    result = (delivery.id, lease, action, token, delivery.ticket_id, data)
    db.commit()
    return result


def retry(delivery, error, now):
    delivery.last_error = error[:120]
    delivery.status = "terminal_failure" if delivery.attempts >= MAX_ATTEMPTS else ("receipt_pending" if delivery.ticket_id else "retry")
    delivery.available_at = now + timedelta(seconds=min(3600, 2 ** min(delivery.attempts, 11)) + random.uniform(0, 2))


def deliver_one():
    with SessionLocal() as db:
        job = claim(db)
    if not job:
        return
    delivery_id, lease, action, token, ticket, data = job
    result, error = None, None
    try:
        access = get_settings().expo_push_access_token
        headers = {"Authorization": f"Bearer {access}"} if access else {}
        if action == "receipt":
            response = httpx.post("https://exp.host/--/api/v2/push/getReceipts", headers=headers, timeout=10, json={"ids": [ticket]})
            response.raise_for_status()
            result = response.json().get("data", {}).get(ticket)
        else:
            response = httpx.post("https://exp.host/--/api/v2/push/send", headers=headers, timeout=10,
                json=[{"to": token, "title": "PulseFit update", "body": "Open PulseFit to view your notification.",
                       "sound": "default", "priority": "high", "ttl": 86400, "channelId": "platform-alerts", "data": data}])
            response.raise_for_status()
            results = response.json().get("data")
            result = results[0] if isinstance(results, list) and len(results) == 1 else None
    except (httpx.HTTPError, ValueError, TypeError, AttributeError):
        error = "transport_error"
    with SessionLocal() as db:
        delivery = db.scalar(select(NotificationDelivery).where(NotificationDelivery.id == delivery_id,
            NotificationDelivery.status == "leased", NotificationDelivery.lease_token == lease).with_for_update())
        if not delivery:
            return
        now = datetime.now(UTC)
        delivery.lease_token, delivery.lease_until, delivery.lease_action = None, None, None
        if action == "receipt":
            delivery.attempts += 1
        if error or not isinstance(result, dict):
            if action == "send":
                delivery.status, delivery.last_error = "terminal_failure", "unknown_send_outcome"
            else:
                retry(delivery, error or "receipt_missing", now)
        elif result.get("status") == "ok":
            if action == "send" and isinstance(result.get("id"), str):
                delivery.ticket_id, delivery.status, delivery.available_at = result["id"], "accepted", now + timedelta(minutes=15)
            elif action == "receipt":
                delivery.status = "delivered"
            else:
                delivery.status, delivery.last_error = "terminal_failure", "unknown_send_outcome"
        else:
            reason = (result.get("details") or {}).get("error") or "provider_error"
            if reason in {"DeviceNotRegistered", "MessageTooBig", "InvalidCredentials"}:
                delivery.status, delivery.last_error = "terminal_failure", str(reason)[:120]
                if reason == "DeviceNotRegistered":
                    user = db.get(User, delivery.user_id)
                    if user:
                        user.profile = {**(user.profile or {}), "push_tokens": [t for t in (user.profile or {}).get("push_tokens", []) if t != token]}
            else:
                # A rejected ticket is safe to retry; receipt errors are retried as receipts.
                retry(delivery, str(reason), now)
        db.commit()
