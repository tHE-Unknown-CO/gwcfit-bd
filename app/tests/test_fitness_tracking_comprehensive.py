"""Comprehensive tests for PulseFit real fitness tracking, MET energy, goals, notifications, and privacy."""
from datetime import UTC, date, datetime, timedelta
from uuid import uuid4

import pytest
from pydantic import ValidationError

from app.models.enums import PermissionCode, RoleName
from app.schemas.member_dashboard import (
    ActivityGoalSettingsUpdate,
    ActivitySessionInput,
    MemberActivitySync,
)
from app.services.member_activity import (
    activity_day,
    clear_activity_history,
    compute_activity_aggregates,
    disconnect_activity_source,
    merge_activity,
    redact_member_extra_data_for_staff,
    resolve_stride_length_m,
    update_activity_goal_settings,
)
from app.tests.test_rbac_endpoints import FakeSession, client_as, make_member, make_user

NOW = datetime(2026, 11, 20, 14, 0, tzinfo=UTC)


def make_sync(day=date(2026, 11, 20), steps=2000, hour=10, **kwargs):
    hours = [0] * 24
    hours[hour] = steps
    return MemberActivitySync(
        activity_date=day,
        utc_offset_minutes=330,
        device_id=kwargs.pop("device_id", "ios-phone-1"),
        hourly_steps=hours,
        **kwargs,
    )


def test_personalized_stride_and_measured_vs_estimated_distance():
    # Without height -> preserves exact 0.75m default
    assert resolve_stride_length_m({}) == 0.75
    # With height=180cm -> personalized stride 0.747m; female 160cm -> 0.6608m
    assert resolve_stride_length_m({"height": 180}) == 0.747
    assert resolve_stride_length_m({"height": 160, "gender": "female"}) == 0.6608

    # Estimated stride distance (not measured)
    extra, est = merge_activity({"height": 160, "gender": "female"}, make_sync(steps=5000, source="android_foreground"), NOW)
    assert est.distance_is_measured is False
    assert est.distance_source == "estimated_stride"
    assert est.steps_is_measured is True
    assert est.distance_km == round(5000 * 0.6608 / 1000, 4)

    # Authorized measured GPS/HealthKit distance overrides stride estimate and marks measured=True
    extra, measured = merge_activity(
        extra,
        make_sync(
            steps=5000,
            source="health_kit",
            measured_distance_km=3.85,
            distance_source="health_kit",
        ),
        NOW,
    )
    assert measured.distance_is_measured is True
    assert measured.distance_source == "health_kit"
    assert measured.distance_km == 3.85


def test_multi_activity_met_calories_and_separate_resting_bmr():
    session = ActivitySessionInput(
        session_id="run-001",
        activity_type="running",
        started_at=NOW - timedelta(minutes=40),
        ended_at=NOW - timedelta(minutes=10),
        duration_minutes=30,
        distance_km=5.0,
        intensity="moderate",
        source="gps",
        is_measured=True,
    )
    extra = {"weight": 80, "height": 180, "gender": "male"}
    extra, result = merge_activity(
        extra,
        make_sync(steps=1000, source="gps", sessions=[session], active_minutes=30),
        NOW,
    )
    # Net running active energy = 5.0 * 80 * 0.95 = 380 kcal (strictly active, excludes resting BMR!)
    assert result.calories_source == "sessions"
    assert result.calories_completed == 380
    assert result.active_minutes == 30
    assert result.resting_calories_estimated >= 1500
    assert result.calories_completed < result.resting_calories_estimated


def test_rejects_unrealistic_step_spikes_and_prevents_duplicate_client_sync():
    # Rejects impossible hourly spike (> 30,000 steps/hour)
    with pytest.raises(ValidationError):
        MemberActivitySync(
            activity_date=date(2026, 11, 20),
            utc_offset_minutes=0,
            device_id="phone-x",
            hourly_steps=[35000] + [0] * 23,
        )

    # Idempotent client_sync_id & multi-device deduplication
    extra, first = merge_activity({}, make_sync(steps=4000, client_sync_id="sync-1"), NOW)
    extra, dup = merge_activity(extra, make_sync(steps=4000, client_sync_id="sync-1"), NOW)
    extra, second_device = merge_activity(
        extra,
        make_sync(steps=3500, device_id="health-connect", source="health_connect", client_sync_id="sync-2"),
        NOW,
    )
    assert first.steps == dup.steps == second_device.steps == 4000


def test_goal_changes_sync_without_altering_historical_days_and_compute_streaks():
    day1 = date(2026, 11, 18)
    day2 = date(2026, 11, 19)
    day3 = date(2026, 11, 20)
    extra, _ = merge_activity({}, make_sync(day=day1, steps=6000), NOW - timedelta(days=2))
    extra, _ = merge_activity(extra, make_sync(day=day2, steps=11000), NOW - timedelta(days=1))
    extra, _ = merge_activity(extra, make_sync(day=day3, steps=8000), NOW)

    # Change daily & weekly goals on day3
    extra, goals = update_activity_goal_settings(
        extra,
        ActivityGoalSettingsUpdate(steps_goal=12000, distance_goal_km=8.0, calories_goal=450, weekly_active_days_goal=6),
        NOW,
    )
    assert goals.steps_goal == 12000
    assert goals.calories_goal == 450
    assert goals.weekly_active_days_goal == 6

    # Past days preserve original recorded steps and prior goals
    hist_day1 = activity_day(extra, day1, 330, day3)
    today_day3 = activity_day(extra, day3, 330, day3)
    assert hist_day1.steps == 6000
    assert hist_day1.steps_goal == 10000
    assert today_day3.steps_goal == 12000
    assert today_day3.calories_target == 450

    weekly, monthly, streaks = compute_activity_aggregates(extra, 330, day3)
    assert weekly.total_steps == 25000
    assert monthly.total_steps == 25000
    assert streaks.current_streak_days == 3
    assert streaks.longest_streak_days == 3
    assert streaks.best_steps_day == 11000
    assert streaks.best_steps_date == day2.isoformat()


def test_goal_achievement_notifications_are_deduplicated_and_respect_preferences():
    user = make_user(RoleName.MEMBER, gym_id=uuid4())
    member = make_member(gym_id=user.gym_id, user_id=user.id)
    member.extra_data = {
        "daily_goal_settings": {"steps_goal": 5000, "distance_goal_km": 3.0, "calories_goal": 100},
        "notification_activity_prefs": {
            "step_goal_achieved": True,
            "distance_goal_achieved": False,  # Disabled by member -> must NOT fire
            "calorie_goal_achieved": True,
        },
    }
    today = datetime.now(UTC).date().isoformat()
    db = FakeSession(scalar_results=[member, member])
    with client_as(user, db) as client:
        res = client.put(
            "/api/v1/member/activity",
            json={"activity_date": today, "utc_offset_minutes": 0, "device_id": "phone-1", "hourly_steps": [5000] + [0] * 23},
        )
    assert res.status_code == 200
    # Steps (5000 >= 5000) & Calories (131 >= 100) fire; Distance disabled -> only 2 notifications added
    added_categories = [n.payload["category"] for n in db.added if hasattr(n, "payload")]
    assert set(added_categories) == {"step_goal_achieved", "calorie_goal_achieved"}

    # Re-syncing same day must NOT emit duplicate notifications
    db2 = FakeSession(scalar_results=[member, member])
    with client_as(user, db2) as client:
        res2 = client.put(
            "/api/v1/member/activity",
            json={"activity_date": today, "utc_offset_minutes": 0, "device_id": "phone-1", "hourly_steps": [5500] + [0] * 23},
        )
    assert res2.status_code == 200
    assert len(db2.added) == 0


def test_member_goals_health_settings_disconnect_and_delete_history_endpoints():
    user = make_user(RoleName.MEMBER, gym_id=uuid4())
    member = make_member(gym_id=user.gym_id, user_id=user.id)
    member.extra_data = {
        "daily_activity": {"2026-11-20": {"steps": 4200, "hourly_steps": [4200] + [0] * 23}},
        "activity_sources": {"health_connect": {"connected": True, "permission_status": "granted"}},
    }

    # Update goals
    db1 = FakeSession(scalar_results=[member])
    with client_as(user, db1) as client:
        r = client.put("/api/v1/member/activity/goals", json={"steps_goal": 8500, "calories_goal": 400})
    assert r.status_code == 200
    assert r.json()["steps_goal"] == 8500
    assert r.json()["calories_goal"] == 400

    # Update health settings
    db2 = FakeSession(scalar_results=[member])
    with client_as(user, db2) as client:
        r = client.put(
            "/api/v1/member/health-settings",
            json={"background_sync_enabled": False, "share_activity_with_trainer": False},
        )
    assert r.status_code == 200
    assert r.json()["background_sync_enabled"] is False

    # Disconnect source
    db3 = FakeSession(scalar_results=[member])
    with client_as(user, db3) as client:
        r = client.delete("/api/v1/member/activity/sources/health_connect")
    assert r.status_code == 200
    hc = next(s for s in r.json()["data_sources"] if s["source_id"] == "health_connect")
    assert hc["connected"] is False

    # Delete activity history
    db4 = FakeSession(scalar_results=[member])
    with client_as(user, db4) as client:
        r = client.delete("/api/v1/member/activity/history")
    assert r.status_code == 200
    assert r.json()["deleted_days"] == 1
    assert member.extra_data["daily_activity"] == {}


def test_staff_cannot_access_private_member_health_data_without_consent():
    gym_id = uuid4()
    member_extra = {
        "daily_activity": {"2026-11-20": {"steps": 9500}},
        "medical_conditions": "Asthma",
        "weight": 76.5,
        "height": 175,
        "fitness_goals": [{"goal_name": "Cut", "calories_goal": 400}],
        "health_settings": {"share_activity_with_trainer": False},
        "membership_note": "Prefers morning slot",
    }

    # Gym admin/receptionist never receives private health/activity keys
    admin_view = redact_member_extra_data_for_staff(member_extra, is_assigned_trainer=False)
    assert "daily_activity" not in admin_view
    assert "medical_conditions" not in admin_view
    assert "weight" not in admin_view
    assert "fitness_goals" not in admin_view
    assert admin_view["membership_note"] == "Prefers morning slot"

    # Assigned trainer without consent cannot see fitness_goals or daily_activity
    trainer_no_consent = redact_member_extra_data_for_staff(member_extra, is_assigned_trainer=True)
    assert "daily_activity" not in trainer_no_consent
    assert "fitness_goals" not in trainer_no_consent

    # Assigned trainer WITH explicit member consent sees summary fitness_goals, still never raw medical/sensor dumps
    consented = {**member_extra, "health_settings": {"share_activity_with_trainer": True}}
    trainer_consented = redact_member_extra_data_for_staff(consented, is_assigned_trainer=True)
    assert "fitness_goals" in trainer_consented
    assert "daily_activity" not in trainer_consented
    assert "medical_conditions" not in trainer_consented

    # Verify HTTP GET /api/v1/members/{member_id} redacts private data for gym_owner
    owner = make_user(RoleName.GYM_OWNER, gym_id=gym_id)
    member = make_member(gym_id=gym_id, user_id=uuid4())
    member.extra_data = member_extra
    with client_as(owner, FakeSession(scalar_results=[member])) as client:
        res = client.get(f"/api/v1/members/{member.id}")
    assert res.status_code == 200
    returned_extra = res.json()["extra_data"]
    assert "daily_activity" not in returned_extra
    assert "medical_conditions" not in returned_extra
    assert returned_extra["membership_note"] == "Prefers morning slot"
