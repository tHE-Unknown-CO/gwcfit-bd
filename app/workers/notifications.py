"""Dedicated notification outbox worker."""
import logging
import time

from app.database.session import SessionLocal
from app.core.config import get_settings
from app.services.attendance_verification import cleanup_expired_attendance_artifacts
from app.services.membership_expiry_notifications import sync_all_member_expiry_notifications
from app.services.notification_service import process_events, expire_history
from app.services.notification_push import import_pending, deliver_one

logger = logging.getLogger(__name__)


def main():
    next_expiry_sync = 0.0
    next_cleanup = 0.0
    while True:
        try:
            if time.monotonic() >= next_expiry_sync:
                with SessionLocal() as db:
                    sync_all_member_expiry_notifications(db)
                next_expiry_sync = time.monotonic() + 300
            with SessionLocal() as db:
                process_events(db)
                import_pending(db)
            for _ in range(25):
                deliver_one()
            if time.monotonic() >= next_cleanup:
                with SessionLocal() as db:
                    expire_history(db, get_settings().notification_retention_days)
                    cleanup_expired_attendance_artifacts(db)
                next_cleanup = time.monotonic() + 3600
        except Exception:
            logger.exception("Notification outbox worker failed")
        time.sleep(5)


if __name__ == "__main__":
    main()
