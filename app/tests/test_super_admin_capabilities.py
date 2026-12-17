from contextlib import contextmanager
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient
from pydantic import ValidationError
from sqlalchemy.dialects import postgresql

from app.auth.passwords import hash_password
from app.database.session import get_db
from app.dependencies.auth import get_current_user
from app.main import app
from app.models.audit import AuditLog
from app.models.billing import Payment, Subscription
from app.models.enums import GymStatus, PermissionCode, RoleName
from app.models.gym import Gym
from app.models.gym_feedback import GymFeedback
from app.models.member import Member
from app.models.notification import Notification
from app.models.platform_setting import PlatformSetting
from app.models.plans import MembershipPlan
from app.models.trainer import Trainer
from app.models.trainer_feedback import TrainerFeedback
from app.models.user import User, UserPermission
from app.schemas.developer_portal import (
    DeletionRequestReviewPayload,
    GymInvoiceCreate,
    PlatformSettingsPayload,
    ReviewModerationPayload,
    SupportTicketAdminUpdate,
)
from app.schemas.gym import GymAdminUpdate
from app.schemas.notifications import BroadcastNotificationRequest
from app.services.platform_notifications import (
    enqueue_deletion_request_notifications,
    enqueue_support_ticket_notifications,
)
from app.services.reports import get_platform_report


class FakeScalarResult:
    def __init__(self, items):
        self._items = list(items)

    def all(self):
        return list(self._items)


class FakeExecuteResult:
    def __init__(self, rows):
        self._rows = list(rows)

    def all(self):
        return list(self._rows)


class FakeSession:
    def __init__(
        self,
        *,
        scalar_results=None,
        scalars_results=None,
        execute_results=None,
        get_map=None,
    ):
        self._scalar_results = list(scalar_results or [])
        self._scalars_results = list(scalars_results or [])
        self._execute_results = list(execute_results or [])
        self._get_map = dict(get_map or {})
        self.scalar_statements = []
        self.scalars_statements = []
        self.execute_statements = []
        self.added = []
        self.deleted = []
        self.commits = 0
        self.rollbacks = 0

    def get(self, _model, key):
        return self._get_map.get(key)

    def scalar(self, statement):
        self.scalar_statements.append(statement)
        return self._scalar_results.pop(0) if self._scalar_results else None

    def scalars(self, statement):
        self.scalars_statements.append(statement)
        items = self._scalars_results.pop(0) if self._scalars_results else []
        return FakeScalarResult(items)

    def execute(self, statement):
        self.execute_statements.append(statement)
        rows = self._execute_results.pop(0) if self._execute_results else []
        return FakeExecuteResult(rows)

    def add(self, instance):
        self._apply_defaults(instance)
        self.added.append(instance)

    def delete(self, instance):
        self.deleted.append(instance)

    def flush(self):
        for item in self.added:
            self._apply_defaults(item)

    def commit(self):
        self.flush()
        self.commits += 1

    def rollback(self):
        self.rollbacks += 1

    def refresh(self, instance):
        self._apply_defaults(instance)

    def _apply_defaults(self, instance):
        now = datetime.now(UTC)
        if getattr(instance, "id", None) is None:
            instance.id = uuid4()
        if hasattr(instance, "created_at") and getattr(instance, "created_at", None) is None:
            instance.created_at = now
        if hasattr(instance, "updated_at") and getattr(instance, "updated_at", None) is None:
            instance.updated_at = now
        if hasattr(instance, "is_active") and getattr(instance, "is_active", None) is None:
            instance.is_active = True
        if isinstance(instance, Gym):
            if getattr(instance, "status", None) is None:
                instance.status = GymStatus.ACTIVE.value
            if getattr(instance, "settings", None) is None:
                instance.settings = {}
            if getattr(instance, "timezone", None) is None:
                instance.timezone = "Asia/Kolkata"


def make_user(
    role: RoleName,
    *,
    gym_id=None,
    email=None,
    password="SecurePassword123!",
    is_email_verified=False,
    overrides=None,
) -> User:
    now = datetime.now(UTC)
    return User(
        id=uuid4(),
        gym_id=gym_id,
        email=(email or f"{role.value}-{uuid4().hex[:6]}@example.com").lower(),
        hashed_password=hash_password(password),
        full_name=f"{role.value.replace('_', ' ').title()} User",
        role=role.value,
        is_email_verified=is_email_verified,
        refresh_token_hash="existing-refresh-hash",
        profile={},
        permission_overrides=list(overrides or []),
        is_active=True,
        created_at=now,
        updated_at=now,
    )


def make_gym(*, name="Iron Peak Gym", code="IRON-01", settings=None, status=GymStatus.ACTIVE.value) -> Gym:
    now = datetime.now(UTC)
    return Gym(
        id=uuid4(),
        name=name,
        code=code,
        status=status,
        email="owner@ironpeak.in",
        phone="+919876543210",
        address="Pune, MH",
        timezone="Asia/Kolkata",
        settings=dict(settings or {}),
        is_active=status != GymStatus.DELETED.value,
        created_at=now,
        updated_at=now,
    )


@contextmanager
def client_as(user: User, db: FakeSession):
    app.dependency_overrides[get_db] = lambda: db
    app.dependency_overrides[get_current_user] = lambda: user
    try:
        with TestClient(app) as client:
            yield client
    finally:
        app.dependency_overrides.clear()


# =====================================================================
# 1. UNIT TESTS — SCHEMAS, HELPERS & REPORT CALCULATIONS
# =====================================================================


def test_unit_schema_validations_for_new_super_admin_payloads():
    inv = GymInvoiceCreate(period="Nov 2026", amount_cents=399900, currency="inr", status="unpaid")
    assert inv.currency == "INR"
    with pytest.raises(ValidationError):
        GymInvoiceCreate(period="Nov 2026", amount_cents=-50)

    with pytest.raises(ValidationError):
        BroadcastNotificationRequest(title="Hi", body="Valid message body", audience="gym", gym_id=None)

    valid_broadcast = BroadcastNotificationRequest(
        title="  Maintenance Window  ",
        body="  Brief update tonight at 2 AM IST.  ",
        audience="all_owners",
    )
    assert valid_broadcast.title == "Maintenance Window"

    with pytest.raises(ValidationError):
        PlatformSettingsPayload(default_trial_days=400)

    with pytest.raises(ValidationError):
        PlatformSettingsPayload(default_payment_grace_days=0)

    assert GymAdminUpdate(verified=True, trial_available=False).verified is True
    assert SupportTicketAdminUpdate(status="Resolved", admin_reply="Fixed").status == "Resolved"
    assert DeletionRequestReviewPayload(decision="approve").decision == "approve"
    assert ReviewModerationPayload(action="hide", reason="Spam review").action == "hide"


def test_unit_enqueue_support_and_deletion_notifications():
    admin_id = uuid4()
    gym = make_gym(name="Apex Fitness")
    db = FakeSession(scalars_results=[[admin_id], [admin_id]])

    enqueue_support_ticket_notifications(db, gym, "TKT-4242", "Printer setup help")
    enqueue_deletion_request_notifications(db, gym, "Closing branch")

    assert len(db.execute_statements) == 2
    ticket_params = db.execute_statements[0].compile(dialect=postgresql.dialect()).params
    deletion_params = db.execute_statements[1].compile(dialect=postgresql.dialect()).params
    assert ticket_params["payload"]["category"] == "support"
    assert ticket_params["payload"]["route"] == "Support"
    assert deletion_params["payload"]["category"] == "deletion"
    assert deletion_params["payload"]["important"] is True


def test_unit_platform_report_separates_saas_mrr_from_tenant_gmv():
    now = datetime.now(UTC)
    gym_a = make_gym(
        name="Alpha Gym",
        settings={
            "software_invoices": [
                {"invoice_number": "INV-1", "period": "Oct", "issued_at": now.isoformat(), "amount_cents": 399900, "currency": "INR", "status": "paid"},
                {"invoice_number": "INV-2", "period": "Nov", "issued_at": now.isoformat(), "amount_cents": 399900, "currency": "INR", "status": "unpaid"},
            ]
        },
    )
    gym_b = make_gym(name="Beta Trial Gym")

    owner_a = make_user(RoleName.GYM_OWNER, gym_id=gym_a.id)
    member_a = make_user(RoleName.MEMBER, gym_id=gym_a.id)
    payment_a = SimpleNamespace(gym_id=gym_a.id, amount_cents=150000, paid_at=now, status="paid", is_active=True)

    sub_a = SimpleNamespace(
        gym_id=gym_a.id,
        plan_name="Grow",
        status="active",
        amount_cents=399900,
        current_period_ends_at=now + timedelta(days=5),
    )
    sub_b = SimpleNamespace(
        gym_id=gym_b.id,
        plan_name="Launch",
        status="trialing",
        amount_cents=199900,
        current_period_ends_at=now + timedelta(days=20),
    )
    review_a = SimpleNamespace(gym_id=gym_a.id, rating=5, is_active=True)
    review_b = SimpleNamespace(gym_id=gym_b.id, rating=3, is_active=True)

    db = FakeSession(
        scalars_results=[
            [gym_a, gym_b],
            [owner_a, member_a],
            [payment_a],
            [sub_a, sub_b],
            [review_a, review_b],
        ]
    )

    report = get_platform_report(db, months=3)
    assert len(report.revenue_by_month) == 3
    assert report.revenue_cents_total == 150000  # Tenant Member GMV
    assert report.saas_mrr_cents == 399900  # Active SaaS MRR only (not trial)
    assert report.saas_collected_cents_total == 399900
    assert report.saas_dues_cents_total == 399900
    assert report.trial_conversion_rate == 50.0  # 1 active out of 2 subscriptions
    assert report.expiring_soon_gyms == 1  # sub_a ends in 5 days
    assert report.average_platform_rating == 4.0
    assert report.total_reviews == 2
    assert report.gyms[0].saas_plan_name == "Grow"
    assert report.gyms[0].average_rating == 5.0


# =====================================================================
# 2. INTEGRATION TESTS — BUG FIXES & FULL END-TO-END WORKFLOWS
# =====================================================================


def test_integration_super_admin_gym_id_filter_on_payments_plans_and_trainers():
    super_admin = make_user(RoleName.SUPER_ADMIN)
    target_gym_id = uuid4()
    db = FakeSession(scalars_results=[[], [], []])

    with client_as(super_admin, db) as client:
        r_pay = client.get(f"/api/v1/payments?gym_id={target_gym_id}")
        r_plan = client.get(f"/api/v1/membership-plans?gym_id={target_gym_id}")
        r_tr = client.get(f"/api/v1/trainers?gym_id={target_gym_id}")

    assert r_pay.status_code == 200
    assert r_plan.status_code == 200
    assert r_tr.status_code == 200

    assert len(db.scalars_statements) == 3
    for stmt in db.scalars_statements:
        compiled = stmt.compile(dialect=postgresql.dialect())
        assert target_gym_id in compiled.params.values()


def test_integration_super_admin_update_gym_profile_and_verified_badge():
    super_admin = make_user(RoleName.SUPER_ADMIN)
    gym = make_gym(name="Old Gym Name", settings={"existing": "keep"})
    db = FakeSession(scalar_results=[gym])

    with client_as(super_admin, db) as client:
        res = client.patch(
            f"/api/v1/gyms/{gym.id}",
            json={
                "name": "Verified Elite Gym",
                "phone": "+919999999999",
                "verified": True,
                "trial_available": True,
            },
        )

    assert res.status_code == 200
    body = res.json()
    assert body["name"] == "Verified Elite Gym"
    assert body["settings"]["verified"] is True
    assert body["settings"]["trial_available"] is True
    assert body["settings"]["existing"] == "keep"
    assert any(isinstance(a, AuditLog) and a.action == "gym.updated_by_super_admin" for a in db.added)


def test_integration_gym_health_summary_reads_all_operational_queues():
    super_admin = make_user(RoleName.SUPER_ADMIN)
    gym = make_gym(
        settings={
            "verified": True,
            "trial_available": True,
            "membership_payment_qr": {"enabled": True, "payee_name": "Iron Peak UPI"},
            "support_tickets": [
                {"id": "TKT-1", "status": "Pending"},
                {"id": "TKT-2", "status": "Resolved"},
            ],
            "deletion_request": {"status": "pending_compliance_review", "reason": "Relocating"},
        }
    )
    member = SimpleNamespace(
        extra_data={"support_tickets": [{"status": "open"}, {"status": "closed"}]}
    )
    fb1 = SimpleNamespace(rating=5)
    fb2 = SimpleNamespace(rating=4)

    db = FakeSession(
        scalar_results=[gym, 3, 2, 4],
        scalars_results=[[member], [fb1, fb2]],
    )
    with client_as(super_admin, db) as client:
        res = client.get(f"/api/v1/developer/gyms/{gym.id}/health")

    assert res.status_code == 200
    data = res.json()
    assert data["verified"] is True
    assert data["qr_payments_enabled"] is True
    assert data["qr_payee_name"] == "Iron Peak UPI"
    assert data["pending_qr_reviews"] == 3
    assert data["pending_member_claims"] == 2
    assert data["open_member_inquiries"] == 4
    assert data["open_gym_support_tickets"] == 1
    assert data["open_member_support_tickets"] == 1
    assert data["average_rating"] == 4.5
    assert data["total_reviews"] == 2
    assert data["deletion_request"]["status"] == "pending_compliance_review"


def test_integration_support_ticket_full_lifecycle_owner_to_super_admin_to_owner():
    gym = make_gym(settings={"support_tickets": []})
    owner = make_user(RoleName.GYM_OWNER, gym_id=gym.id, email="owner@alpha.in")
    super_admin = make_user(RoleName.SUPER_ADMIN)

    # Step 1: Owner creates ticket via /gyms/me/support-tickets
    db_create = FakeSession(scalar_results=[gym], scalars_results=[[super_admin.id]])
    with client_as(owner, db_create) as client:
        created_res = client.post(
            "/api/v1/gyms/me/support-tickets",
            json={
                "category": "Billing",
                "summary": "Need GST invoice",
                "description": "Please include our GSTIN on monthly invoices.",
            },
        )
    assert created_res.status_code == 201
    ticket_id = created_res.json()["id"]
    assert len(gym.settings["support_tickets"]) == 1

    # Step 2: Super Admin lists tickets & sees it
    db_list = FakeSession(scalars_results=[[gym], [owner]])
    with client_as(super_admin, db_list) as client:
        list_res = client.get("/api/v1/developer/support-tickets?status=Pending")
    assert list_res.status_code == 200
    tickets = list_res.json()
    assert len(tickets) == 1
    assert tickets[0]["id"] == ticket_id
    assert tickets[0]["gym_name"] == gym.name

    # Step 3: Super Admin replies & resolves ticket
    db_reply = FakeSession(scalar_results=[gym], scalars_results=[[owner], [owner]])
    with client_as(super_admin, db_reply) as client:
        reply_res = client.patch(
            f"/api/v1/developer/gyms/{gym.id}/support-tickets/{ticket_id}",
            json={"status": "Resolved", "admin_reply": "GSTIN added to your next invoice."},
        )
    assert reply_res.status_code == 200
    assert reply_res.json()["status"] == "Resolved"
    assert reply_res.json()["admin_reply"] == "GSTIN added to your next invoice."
    assert any(isinstance(item, Notification) and item.user_id == owner.id for item in db_reply.added)
    assert any(isinstance(item, AuditLog) and item.action == "gym.support_ticket_updated" for item in db_reply.added)

    # Step 4: Owner fetches /gyms/me/support-tickets and sees Super Admin's reply
    db_owner_read = FakeSession(scalar_results=[gym])
    with client_as(owner, db_owner_read) as client:
        owner_tickets = client.get("/api/v1/gyms/me/support-tickets")
    assert owner_tickets.status_code == 200
    assert owner_tickets.json()[0]["status"] == "Resolved"
    assert owner_tickets.json()[0]["admin_reply"] == "GSTIN added to your next invoice."


def test_integration_deletion_request_reject_and_approve_lifecycle():
    gym = make_gym(settings={})
    owner = make_user(RoleName.GYM_OWNER, gym_id=gym.id, password="OwnerPassword123!")
    super_admin = make_user(RoleName.SUPER_ADMIN)

    # Step 1: Owner requests deletion
    db_req = FakeSession(scalar_results=[gym], scalars_results=[[super_admin.id]])
    with client_as(owner, db_req) as client:
        res = client.post(
            "/api/v1/gyms/me/deletion-request",
            json={"reason": "Seasonal pause", "confirmation_text": "REQUEST DELETION", "password": "OwnerPassword123!"},
        )
    assert res.status_code == 200
    assert gym.is_active is True

    # Step 2: Super Admin sees it in compliance queue
    db_list = FakeSession(scalars_results=[[gym], [owner]])
    with client_as(super_admin, db_list) as client:
        q_res = client.get("/api/v1/developer/deletion-requests?status=pending_compliance_review")
    assert q_res.status_code == 200
    assert len(q_res.json()) == 1
    assert q_res.json()[0]["gym_id"] == str(gym.id)

    # Step 3a: Super Admin declines request -> gym stays active + owner notified
    db_reject = FakeSession(scalar_results=[gym], scalars_results=[[owner], [owner]])
    with client_as(super_admin, db_reject) as client:
        rej_res = client.post(
            f"/api/v1/developer/gyms/{gym.id}/deletion-request/review",
            json={"decision": "reject", "review_note": "Pause subscription instead."},
        )
    assert rej_res.status_code == 200
    assert rej_res.json()["status"] == "rejected"
    assert gym.is_active is True
    assert any(isinstance(i, AuditLog) and i.action == "gym.deletion_rejected" for i in db_reject.added)

    # Step 3b: Super Admin approves deletion -> gym soft-deleted
    db_approve = FakeSession(scalar_results=[gym], scalars_results=[[owner]])
    with client_as(super_admin, db_approve) as client:
        app_res = client.post(
            f"/api/v1/developer/gyms/{gym.id}/deletion-request/review",
            json={"decision": "approve", "review_note": "Verified compliance closure."},
        )
    assert app_res.status_code == 200
    assert app_res.json()["status"] == "approved"
    assert gym.is_active is False
    assert gym.status == GymStatus.DELETED.value
    assert any(isinstance(i, AuditLog) and i.action == "gym.deletion_approved" for i in db_approve.added)


def test_integration_saas_invoices_update_gym_owner_dues():
    gym = make_gym(settings={})
    owner = make_user(RoleName.GYM_OWNER, gym_id=gym.id)
    super_admin = make_user(RoleName.SUPER_ADMIN)

    # Step 1: Super Admin creates unpaid invoice
    db_create = FakeSession(scalar_results=[gym], scalars_results=[[owner]])
    with client_as(super_admin, db_create) as client:
        inv_res = client.post(
            f"/api/v1/developer/gyms/{gym.id}/invoices",
            json={"period": "Nov 2026", "amount_cents": 399900, "currency": "INR", "status": "unpaid"},
        )
    assert inv_res.status_code == 201
    invoice_number = inv_res.json()["invoice_number"]
    assert inv_res.json()["status"] == "unpaid"

    # Step 2: Gym Owner checks /gyms/me/subscription -> sees real dues_cents == 399900
    db_sub_unpaid = FakeSession(scalar_results=[None, gym])
    with client_as(owner, db_sub_unpaid) as client:
        sub_res = client.get("/api/v1/gyms/me/subscription")
    assert sub_res.status_code == 200
    assert sub_res.json()["dues_cents"] == 399900

    # Step 3: Super Admin marks invoice paid -> dues drop to 0
    db_mark_paid = FakeSession(scalar_results=[gym])
    with client_as(super_admin, db_mark_paid) as client:
        upd_res = client.patch(
            f"/api/v1/developer/gyms/{gym.id}/invoices/{invoice_number}",
            json={"status": "paid", "notes": "Received via UPI"},
        )
    assert upd_res.status_code == 200
    assert upd_res.json()["status"] == "paid"

    db_sub_paid = FakeSession(scalar_results=[None, gym])
    with client_as(owner, db_sub_paid) as client:
        sub_res2 = client.get("/api/v1/gyms/me/subscription")
    assert sub_res2.status_code == 200
    assert sub_res2.json()["dues_cents"] == 0


def test_integration_rbac_permission_overrides_and_super_admin_protection():
    gym = make_gym()
    super_admin = make_user(RoleName.SUPER_ADMIN)
    trainer = make_user(RoleName.TRAINER, gym_id=gym.id)
    other_super_admin = make_user(RoleName.SUPER_ADMIN)

    db = FakeSession(get_map={trainer.id: trainer, other_super_admin.id: other_super_admin})
    with client_as(super_admin, db) as client:
        # Read default trainer permissions
        r_get = client.get(f"/api/v1/users/{trainer.id}/permissions")
        assert r_get.status_code == 200
        assert "view_own_profile" in r_get.json()["effective_permissions"]

        # Reject platform-only permission on gym user
        r_bad = client.put(
            f"/api/v1/users/{trainer.id}/permissions",
            json={"overrides": [{"permission": "manage_gyms", "allowed": True}]},
        )
        assert r_bad.status_code == 400

        # Reject mutating super_admin permissions
        r_sa = client.put(
            f"/api/v1/users/{other_super_admin.id}/permissions",
            json={"overrides": [{"permission": "manage_members", "allowed": False}]},
        )
        assert r_sa.status_code == 403

        # Grant manage_members + manage_payments to trainer
        r_ok = client.put(
            f"/api/v1/users/{trainer.id}/permissions",
            json={
                "overrides": [
                    {"permission": "manage_members", "allowed": True},
                    {"permission": "manage_payments", "allowed": True},
                ]
            },
        )
        assert r_ok.status_code == 200
        eff = set(r_ok.json()["effective_permissions"])
        assert {"manage_members", "manage_payments", "view_own_profile"}.issubset(eff)
        assert any(isinstance(i, AuditLog) and i.action == "user.permissions_updated" for i in db.added)


def test_integration_user_revoke_sessions_and_verify_email_actions():
    gym = make_gym()
    super_admin = make_user(RoleName.SUPER_ADMIN)
    target_user = make_user(RoleName.RECEPTIONIST, gym_id=gym.id, is_email_verified=False)
    other_sa = make_user(RoleName.SUPER_ADMIN)

    db = FakeSession(get_map={target_user.id: target_user, other_sa.id: other_sa})
    with client_as(super_admin, db) as client:
        r_revoke = client.post(f"/api/v1/users/{target_user.id}/revoke-sessions")
        assert r_revoke.status_code == 200
        assert target_user.refresh_token_hash is None

        r_verify = client.post(f"/api/v1/users/{target_user.id}/verify-email")
        assert r_verify.status_code == 200
        assert target_user.is_email_verified is True
        assert r_verify.json()["is_email_verified"] is True

        # Protected super_admin cannot be mutated via these actions
        assert client.post(f"/api/v1/users/{other_sa.id}/revoke-sessions").status_code == 403
        assert client.post(f"/api/v1/users/{other_sa.id}/verify-email").status_code == 403


def test_integration_cross_gym_reviews_and_moderation():
    gym = make_gym(name="Pulse Arena")
    super_admin = make_user(RoleName.SUPER_ADMIN)
    member_id = uuid4()
    now = datetime.now(UTC)
    review = GymFeedback(
        id=uuid4(),
        gym_id=gym.id,
        member_id=member_id,
        review_month=now.date(),
        rating=1,
        feedback_text="Spam promotional link!",
        is_active=True,
        created_at=now,
        updated_at=now,
    )
    member_stub = SimpleNamespace(id=member_id, member_name="Rohan Verma")

    db_list = FakeSession(scalars_results=[[review], [], [gym], [member_stub]])
    with client_as(super_admin, db_list) as client:
        res_list = client.get("/api/v1/developer/reviews")
    assert res_list.status_code == 200
    assert len(res_list.json()) == 1
    assert res_list.json()[0]["gym_name"] == "Pulse Arena"

    db_mod = FakeSession(scalar_results=[review, gym, member_stub])
    with client_as(super_admin, db_mod) as client:
        res_hide = client.patch(
            f"/api/v1/developer/reviews/gym/{review.id}/moderate",
            json={"action": "hide", "reason": "Confirmed spam content"},
        )
    assert res_hide.status_code == 200
    assert res_hide.json()["is_active"] is False
    assert review.is_active is False
    assert any(isinstance(a, AuditLog) and a.action == "review.moderated" for a in db_mod.added)


def test_integration_platform_broadcast_and_global_settings():
    gym = make_gym()
    owner1 = make_user(RoleName.GYM_OWNER, gym_id=gym.id)
    owner2 = make_user(RoleName.GYM_OWNER, gym_id=uuid4())
    super_admin = make_user(RoleName.SUPER_ADMIN)

    # Broadcast to all owners
    db_bc = FakeSession(scalars_results=[[owner1, owner2]])
    with client_as(super_admin, db_bc) as client:
        res_bc = client.post(
            "/api/v1/notifications/broadcast",
            json={
                "title": "New Analytics Live",
                "body": "Check out the new member retention dashboard.",
                "audience": "all_owners",
                "important": True,
            },
        )
    assert res_bc.status_code == 201
    assert res_bc.json()["recipients_count"] == 2
    sent_notifs = [item for item in db_bc.added if isinstance(item, Notification)]
    assert len(sent_notifs) == 2

    # Platform settings GET default + PUT persist
    db_settings = FakeSession(scalar_results=[None, None])
    with client_as(super_admin, db_settings) as client:
        r_get = client.get("/api/v1/developer/platform-settings")
        assert r_get.status_code == 200
        assert r_get.json()["default_trial_days"] == 30

        r_put = client.put(
            "/api/v1/developer/platform-settings",
            json={
                "default_trial_days": 14,
                "default_payment_grace_days": 5,
                "maintenance_mode": True,
                "maintenance_message": "Upgrading database at 02:00 IST",
                "support_email": "help@pulsefit.app",
                "support_phone": "+919000011111",
                "enable_public_directory": True,
                "enable_upi_checkout": True,
                "enable_ai_workout": False,
            },
        )
        assert r_put.status_code == 200
        assert r_put.json()["default_trial_days"] == 14
        assert r_put.json()["maintenance_mode"] is True
        assert any(isinstance(i, PlatformSetting) for i in db_settings.added)
        assert any(isinstance(i, AuditLog) and i.action == "platform_settings.updated" for i in db_settings.added)


@pytest.mark.parametrize("role", [RoleName.GYM_OWNER, RoleName.TRAINER, RoleName.MEMBER])
def test_integration_non_super_admin_roles_blocked_from_all_new_endpoints(role: RoleName):
    gym_id = uuid4()
    user = make_user(role, gym_id=gym_id)
    db = FakeSession()

    with client_as(user, db) as client:
        assert client.patch(f"/api/v1/gyms/{gym_id}", json={"verified": True}).status_code == 403
        assert client.get(f"/api/v1/developer/gyms/{gym_id}/health").status_code == 403
        assert client.get("/api/v1/developer/support-tickets").status_code == 403
        assert client.get("/api/v1/developer/deletion-requests").status_code == 403
        assert client.get(f"/api/v1/developer/gyms/{gym_id}/invoices").status_code == 403
        assert client.get("/api/v1/developer/reviews").status_code == 403
        assert client.get("/api/v1/developer/platform-settings").status_code == 403
        assert client.post(
            "/api/v1/notifications/broadcast",
            json={"title": "Hi", "body": "Body text", "audience": "all_owners"},
        ).status_code == 403
        assert client.post(f"/api/v1/users/{uuid4()}/revoke-sessions").status_code == 403
        assert client.post(f"/api/v1/users/{uuid4()}/verify-email").status_code == 403
