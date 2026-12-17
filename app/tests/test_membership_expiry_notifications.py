from datetime import UTC, date, datetime, timedelta
from types import SimpleNamespace
from uuid import uuid4

import pytest
from sqlalchemy.dialects import postgresql

from app.api.v1 import member as member_endpoint
from app.services import membership_expiry_notifications as svc
from app.tests.test_rbac_endpoints import FakeScalarResult, make_member


class RecordingInsertResult:
    def __init__(self, inserted_id):
        self._inserted_id = inserted_id

    def scalar_one_or_none(self):
        return self._inserted_id


class InMemoryNotificationDB:
    """Minimal DB double enforcing Notification.id primary-key uniqueness for ON CONFLICT DO NOTHING."""

    def __init__(self, *, gym=None, prefs=None, payments=None, member_gym_rows=None):
        self.gym = gym
        self.prefs = list(prefs or [])
        self.payments = list(payments or [])
        self.member_gym_rows = list(member_gym_rows or [])
        self.inserted_ids: set = set()
        self.records: list[dict] = []
        self.statements: list = []
        self.commits = 0

    def get(self, model, pk):
        if self.gym is not None and getattr(self.gym, "id", None) == pk:
            return self.gym
        return None

    def scalars(self, stmt):
        sql = str(stmt.compile(dialect=postgresql.dialect()))
        if "notification_preferences" in sql:
            return FakeScalarResult(self.prefs)
        if "payments" in sql:
            return FakeScalarResult(self.payments)
        return FakeScalarResult([])

    def execute(self, stmt):
        compiled = stmt.compile(dialect=postgresql.dialect())
        sql = str(compiled)
        self.statements.append(stmt)
        if "INSERT INTO notifications" in sql:
            assert "ON CONFLICT" in sql, "Notification inserts must be conflict-safe"
            params = dict(compiled.params)
            notif_id = params["id"]
            if notif_id in self.inserted_ids:
                return RecordingInsertResult(None)
            self.inserted_ids.add(notif_id)
            self.records.append(params)
            return RecordingInsertResult(notif_id)
        return SimpleNamespace(all=lambda: self.member_gym_rows)

    def commit(self):
        self.commits += 1


def _make_active_member(*, gym_id, user_id, expiry_date, plan_name="Pro Annual", status="active", extra_data=None):
    member = make_member(gym_id=gym_id)
    member.user_id = user_id
    member.status = status
    plan = SimpleNamespace(id=uuid4(), gym_id=gym_id, name=plan_name, duration_days=30, price_cents=199900, currency="INR", features=[])
    member.membership_plan = plan
    member.membership_plan_id = plan.id
    member.membership_starts_at = expiry_date - timedelta(days=29) if expiry_date else None
    member.membership_ends_at = expiry_date
    member.extra_data = extra_data or {}
    return member


def test_days_remaining_inclusive_and_gym_timezone():
    today = date(2026, 12, 9)
    assert svc.days_remaining_inclusive(None, today) == 0
    assert svc.days_remaining_inclusive(date(2026, 12, 8), today) == 0   # expired yesterday
    assert svc.days_remaining_inclusive(date(2026, 12, 9), today) == 1   # expires today
    assert svc.days_remaining_inclusive(date(2026, 12, 15), today) == 7  # 7 days remaining
    assert svc.days_remaining_inclusive(date(2026, 12, 16), today) == 8  # outside 7-day window

    # 2026-12-09 20:00 UTC is already 2026-12-10 01:30 in Asia/Kolkata
    late_utc = datetime(2026, 12, 9, 20, 0, tzinfo=UTC)
    assert svc.gym_local_today(SimpleNamespace(timezone="UTC"), late_utc) == date(2026, 12, 9)
    assert svc.gym_local_today(SimpleNamespace(timezone="Asia/Kolkata"), late_utc) == date(2026, 12, 10)
    assert svc.gym_local_today(SimpleNamespace(timezone="Not/A_Zone"), late_utc) == date(2026, 12, 9)


def test_daily_notifications_fire_every_day_from_7_days_remaining_until_expiry_day_and_stop():
    gym_id = uuid4()
    user_id = uuid4()
    gym = SimpleNamespace(id=gym_id, name="Iron Pulse Gym", timezone="UTC", is_active=True)
    expiry = date(2026, 12, 15)
    member = _make_active_member(gym_id=gym_id, user_id=user_id, expiry_date=expiry, plan_name="Gold Monthly")
    db = InMemoryNotificationDB(gym=gym)

    # Day 8 remaining (Dec 8) -> should NOT notify yet
    assert svc.sync_member_expiry_notification_for_member(
        db, member, gym=gym, now=datetime(2026, 12, 8, 9, 0, tzinfo=UTC)
    ) is False
    assert len(db.records) == 0

    # Days 7, 6, 5, 4, 3, 2, 1 remaining (Dec 9 -> Dec 15) -> 1 notification EVERY day (7 total)
    expected_titles = [
        "Membership Expiring in 7 Days",
        "Membership Expiring in 6 Days",
        "Membership Expiring in 5 Days",
        "Membership Expiring in 4 Days",
        "Membership Expiring in 3 Days",
        "Membership Expiring in 2 Days",
        "Membership Expires Today",
    ]
    for offset, expected_title in enumerate(expected_titles):
        day_dt = datetime(2026, 12, 9 + offset, 8, 30, tzinfo=UTC)
        created = svc.sync_member_expiry_notification_for_member(db, member, gym=gym, now=day_dt)
        assert created is True, f"Expected daily notification on {day_dt.date()}"
        # Running again later the SAME day must NOT create a duplicate
        duplicate = svc.sync_member_expiry_notification_for_member(
            db, member, gym=gym, now=day_dt + timedelta(hours=6)
        )
        assert duplicate is False, f"Same-day re-run on {day_dt.date()} must be deduplicated"

        latest = db.records[-1]
        assert latest["title"] == expected_title
        assert "Gold Monthly" in latest["body"]
        assert "Iron Pulse Gym" in latest["body"]
        assert "Dec 15, 2026" in latest["body"]
        assert latest["user_id"] == user_id
        assert latest["gym_id"] == gym_id
        assert latest["payload"]["type"] == "membership_expiry"
        assert latest["payload"]["category"] == "membership_expiry"
        assert latest["payload"]["route"] == "MemberMembership"
        assert latest["payload"]["expiry_date"] == "2026-12-15"
        assert latest["payload"]["days_remaining"] == 7 - offset
        assert latest["payload"]["reminder_date"] == day_dt.date().isoformat()
        assert latest["payload"]["important"] is True
        assert latest["payload"]["push_pending"] is True

    assert len(db.records) == 7
    assert len({r["id"] for r in db.records}) == 7

    # Day after expiry (Dec 16) -> stop daily notifications once expired
    assert svc.sync_member_expiry_notification_for_member(
        db, member, gym=gym, now=datetime(2026, 12, 16, 9, 0, tzinfo=UTC)
    ) is False
    assert len(db.records) == 7


def test_renewed_membership_stops_reminders_until_new_7_day_window():
    gym_id = uuid4()
    user_id = uuid4()
    gym = SimpleNamespace(id=gym_id, name="PulseFit", timezone="UTC", is_active=True)
    member = _make_active_member(gym_id=gym_id, user_id=user_id, expiry_date=date(2026, 12, 15))
    db = InMemoryNotificationDB(gym=gym)

    # Day 7 of old cycle fires
    assert svc.sync_member_expiry_notification_for_member(
        db, member, gym=gym, now=datetime(2026, 12, 9, 10, 0, tzinfo=UTC)
    ) is True

    # Member renews until Jan 14, 2027 -> next day Dec 10 should NOT send a reminder
    member.membership_ends_at = date(2027, 1, 14)
    assert svc.sync_member_expiry_notification_for_member(
        db, member, gym=gym, now=datetime(2026, 12, 10, 10, 0, tzinfo=UTC)
    ) is False

    # When new cycle hits 7 days left (Jan 8, 2027) -> sends fresh reminder with new ID
    assert svc.sync_member_expiry_notification_for_member(
        db, member, gym=gym, now=datetime(2027, 1, 8, 10, 0, tzinfo=UTC)
    ) is True
    assert len(db.records) == 2
    assert db.records[0]["id"] != db.records[1]["id"]
    assert db.records[1]["payload"]["expiry_date"] == "2027-01-14"


def test_member_preferences_status_and_inactive_guards():
    gym_id = uuid4()
    user_id = uuid4()
    gym = SimpleNamespace(id=gym_id, name="PulseFit", timezone="UTC", is_active=True)
    now = datetime(2026, 12, 12, 9, 0, tzinfo=UTC)
    expiry = date(2026, 12, 15)  # 4 days left

    # 1. Health settings opted out of membership_expiry
    opted_out = _make_active_member(
        gym_id=gym_id,
        user_id=user_id,
        expiry_date=expiry,
        extra_data={"notification_activity_prefs": {"membership_expiry": False}},
    )
    db1 = InMemoryNotificationDB(gym=gym)
    assert svc.sync_member_expiry_notification_for_member(db1, opted_out, gym=gym, now=now) is False
    assert len(db1.records) == 0

    # 2. NotificationPreference disables in_app channel
    active_member = _make_active_member(gym_id=gym_id, user_id=user_id, expiry_date=expiry)
    db2 = InMemoryNotificationDB(
        gym=gym,
        prefs=[SimpleNamespace(channel="in_app", enabled=False)],
    )
    assert svc.sync_member_expiry_notification_for_member(db2, active_member, gym=gym, now=now) is False

    # 3. NotificationPreference disables push channel only -> in_app still created with push_pending=False
    db3 = InMemoryNotificationDB(
        gym=gym,
        prefs=[SimpleNamespace(channel="push", enabled=False)],
    )
    assert svc.sync_member_expiry_notification_for_member(db3, active_member, gym=gym, now=now) is True
    assert db3.records[0]["payload"]["push_pending"] is False

    # 4. Cancelled / suspended / no user_id / inactive gym -> skipped
    cancelled = _make_active_member(gym_id=gym_id, user_id=user_id, expiry_date=expiry, status="cancelled")
    no_user = _make_active_member(gym_id=gym_id, user_id=None, expiry_date=expiry)
    inactive_gym = SimpleNamespace(id=gym_id, name="Closed Gym", timezone="UTC", is_active=False)
    db4 = InMemoryNotificationDB(gym=gym)
    assert svc.sync_member_expiry_notification_for_member(db4, cancelled, gym=gym, now=now) is False
    assert svc.sync_member_expiry_notification_for_member(db4, no_user, gym=gym, now=now) is False
    assert svc.sync_member_expiry_notification_for_member(db4, active_member, gym=inactive_gym, now=now) is False
    assert len(db4.records) == 0


def test_legacy_paid_payment_fallback_triggers_daily_expiry_reminder():
    gym_id = uuid4()
    user_id = uuid4()
    gym = SimpleNamespace(id=gym_id, name="PulseFit", timezone="UTC", is_active=True)
    member = _make_active_member(gym_id=gym_id, user_id=user_id, expiry_date=None)
    member.membership_plan = None
    member.membership_plan_id = None

    plan = SimpleNamespace(id=uuid4(), gym_id=gym_id, name="Starter Pass", duration_days=30)
    payment = SimpleNamespace(
        id=uuid4(),
        membership_plan_id=plan.id,
        membership_plan=plan,
        membership_plan_name=plan.name,
        status="paid",
        extra_data={"start_date": "2026-11-16", "expiry_date": "2026-12-15", "plan_name": "Starter Pass"},
        paid_at=datetime(2026, 11, 16, 10, 0, tzinfo=UTC),
        created_at=datetime(2026, 11, 16, 10, 0, tzinfo=UTC),
    )
    db = InMemoryNotificationDB(gym=gym, payments=[payment])
    created = svc.sync_member_expiry_notification_for_member(
        db, member, gym=gym, now=datetime(2026, 12, 12, 10, 0, tzinfo=UTC)
    )
    assert created is True
    assert db.records[0]["title"] == "Membership Expiring in 4 Days"
    assert "Starter Pass" in db.records[0]["body"]
    assert db.records[0]["payload"]["expiry_date"] == "2026-12-15"


def test_sync_all_member_expiry_notifications_batch_processes_multiple_members():
    gym_a = SimpleNamespace(id=uuid4(), name="Gym A", timezone="UTC", is_active=True)
    gym_b = SimpleNamespace(id=uuid4(), name="Gym B", timezone="UTC", is_active=True)
    now = datetime(2026, 12, 9, 10, 0, tzinfo=UTC)

    m_expiring_7 = _make_active_member(gym_id=gym_a.id, user_id=uuid4(), expiry_date=date(2026, 12, 15))
    m_expiring_1 = _make_active_member(gym_id=gym_b.id, user_id=uuid4(), expiry_date=date(2026, 12, 9))
    m_safe_20 = _make_active_member(gym_id=gym_a.id, user_id=uuid4(), expiry_date=date(2026, 12, 28))

    db = InMemoryNotificationDB(
        member_gym_rows=[(m_expiring_7, gym_a), (m_expiring_1, gym_b), (m_safe_20, gym_a)]
    )
    count_first = svc.sync_all_member_expiry_notifications(db, now=now)
    assert count_first == 2
    assert len(db.records) == 2

    # Second tick same day creates 0 duplicates
    count_second = svc.sync_all_member_expiry_notifications(db, now=now + timedelta(minutes=1))
    assert count_second == 0
    assert len(db.records) == 2


def test_member_dashboard_returns_plan_expiry_and_triggers_daily_reminder(monkeypatch):
    gym_id = uuid4()
    user_id = uuid4()
    gym = SimpleNamespace(id=gym_id, name="PulseFit Studio", timezone="UTC", is_active=True, settings={})
    today = date.today()
    expiry = today + timedelta(days=5)  # 6 days inclusive remaining -> inside 7-day window
    member = _make_active_member(gym_id=gym_id, user_id=user_id, expiry_date=expiry, plan_name="Elite Quarterly")
    db = InMemoryNotificationDB(gym=gym)

    monkeypatch.setattr(member_endpoint, "_get_current_member", lambda db, user: member)
    monkeypatch.setattr(member_endpoint, "_get_gym", lambda db, user: gym)
    monkeypatch.setattr(member_endpoint, "_get_payments", lambda db, m: [])
    monkeypatch.setattr(member_endpoint, "_attendance_today", lambda db, m: None)
    monkeypatch.setattr(member_endpoint, "_get_workout_plans", lambda db, m, limit=1: [])
    monkeypatch.setattr(member_endpoint, "_get_meal_plans", lambda db, m, limit=1: [])

    summary = member_endpoint.get_member_dashboard(db=db, current_user=SimpleNamespace(id=user_id, gym_id=gym_id))
    assert summary.membership_plan_name == "Elite Quarterly"
    assert summary.membership_expiry_date == expiry
    assert summary.membership_start_date == expiry - timedelta(days=29)
    assert summary.days_remaining == 6
    assert summary.membership_status == "active"
    assert len(db.records) == 1
    assert db.records[0]["title"] == "Membership Expiring in 6 Days"
    assert db.records[0]["payload"]["route"] == "MemberMembership"
