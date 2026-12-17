from contextlib import contextmanager
from datetime import UTC, datetime, timedelta
from uuid import uuid4

from fastapi.testclient import TestClient

from app.auth.passwords import hash_password
from app.database.session import get_db
from app.dependencies.auth import get_current_user
from app.main import app
from app.models.enums import GymStatus, InvitationStatus, RoleName
from app.models.gym import Gym
from app.models.invitation import Invitation
from app.models.user import User


class FakeScalarResult:
    def __init__(self, values):
        self.values = values

    def all(self):
        return self.values


class FakeSession:
    def __init__(self, *, scalar_results=None, scalars_results=None):
        self.scalar_results = list(scalar_results or [])
        self.scalars_results = list(scalars_results or [])
        self.added = []
        self.committed = False

    def scalar(self, _statement):
        if self.scalar_results:
            return self.scalar_results.pop(0)
        return None

    def scalars(self, _statement):
        if self.scalars_results:
            return FakeScalarResult(self.scalars_results.pop(0))
        return FakeScalarResult([])

    def add(self, record):
        self._apply_defaults(record)
        self.added.append(record)

    def flush(self):
        for record in self.added:
            self._apply_defaults(record)

    def commit(self):
        self.flush()
        self.committed = True

    def refresh(self, record):
        self._apply_defaults(record)

    def _apply_defaults(self, record):
        now = datetime.now(UTC)
        if getattr(record, "id", None) is None:
            record.id = uuid4()
        if getattr(record, "status", None) is None:
            record.status = InvitationStatus.ACTIVE.value
        if getattr(record, "use_count", None) is None:
            record.use_count = 0
        if getattr(record, "max_uses", None) is None:
            record.max_uses = 1
        if getattr(record, "created_at", None) is None:
            record.created_at = now
        if getattr(record, "updated_at", None) is None:
            record.updated_at = now
        if getattr(record, "is_active", None) is None:
            record.is_active = True


@contextmanager
def client_as(user: User, db: FakeSession):
    app.dependency_overrides[get_db] = lambda: db
    app.dependency_overrides[get_current_user] = lambda: user
    try:
        with TestClient(app) as client:
            yield client
    finally:
        app.dependency_overrides.clear()


def _make_gym(name: str = "ZD Fitness") -> Gym:
    return Gym(
        id=uuid4(),
        name=name,
        status=GymStatus.ACTIVE.value,
        is_active=True,
    )


def _make_user(role: RoleName, gym_id) -> User:
    return User(
        id=uuid4(),
        gym_id=gym_id,
        full_name=f"Test {role.value}",
        email=f"{role.value}_{uuid4().hex[:6]}@pulsefit.example",
        phone="9876543210",
        hashed_password=hash_password("Secret123!"),
        role=role.value,
        is_email_verified=True,
        is_active=True,
    )


def _make_invitation(gym: Gym, role: RoleName, status: InvitationStatus = InvitationStatus.ACTIVE) -> Invitation:
    now = datetime.now(UTC)
    inv = Invitation(
        id=uuid4(),
        gym_id=gym.id,
        role=role.value,
        email="invitee@example.com",
        token_hash="sha256$test",
        status=status.value,
        expires_at=now + timedelta(hours=48),
        max_uses=1,
        use_count=0,
        created_at=now,
        updated_at=now,
        created_by=uuid4(),
        updated_by=uuid4(),
        is_active=status == InvitationStatus.ACTIVE,
    )
    inv.gym = gym
    return inv


def test_receptionist_can_create_list_revoke_and_reissue_gym_invitations() -> None:
    gym = _make_gym()
    receptionist = _make_user(RoleName.RECEPTIONIST, gym.id)

    for target_role in ("member", "trainer", "receptionist"):
        db = FakeSession(scalar_results=[gym])
        with client_as(receptionist, db) as client:
            res = client.post(
                "/api/v1/invitations",
                json={"role": target_role, "email": f"{target_role}@example.com", "expires_in_hours": 72},
            )
        assert res.status_code == 201
        body = res.json()
        assert body["role"] == target_role
        assert body["gym_id"] == str(gym.id)
        assert body["token"]

    inv_member = _make_invitation(gym, RoleName.MEMBER)
    inv_trainer = _make_invitation(gym, RoleName.TRAINER)
    db_list = FakeSession(scalars_results=[[inv_member, inv_trainer]])
    with client_as(receptionist, db_list) as client:
        res_list = client.get("/api/v1/invitations")
    assert res_list.status_code == 200
    assert len(res_list.json()) == 2

    db_revoke = FakeSession(scalar_results=[inv_member])
    with client_as(receptionist, db_revoke) as client:
        res_revoke = client.post(f"/api/v1/invitations/{inv_member.id}/revoke")
    assert res_revoke.status_code == 200
    assert res_revoke.json()["status"] == InvitationStatus.REVOKED.value

    inv_to_reissue = _make_invitation(gym, RoleName.TRAINER)
    db_reissue = FakeSession(scalar_results=[inv_to_reissue, gym])
    with client_as(receptionist, db_reissue) as client:
        res_reissue = client.post(
            f"/api/v1/invitations/{inv_to_reissue.id}/reissue",
            json={"expires_in_hours": 96},
        )
    assert res_reissue.status_code == 201
    assert res_reissue.json()["token"]
    assert res_reissue.json()["status"] == InvitationStatus.ACTIVE.value


def test_receptionist_cannot_escalate_roles_or_cross_gym_boundaries() -> None:
    gym_a = _make_gym("Gym A")
    gym_b = _make_gym("Gym B")
    receptionist_a = _make_user(RoleName.RECEPTIONIST, gym_a.id)

    for forbidden_role in ("gym_owner", "super_admin"):
        db = FakeSession(scalar_results=[gym_a])
        with client_as(receptionist_a, db) as client:
            res = client.post(
                "/api/v1/invitations",
                json={"role": forbidden_role, "email": "boss@example.com"},
            )
        assert res.status_code == 403

    other_gym_invite = _make_invitation(gym_b, RoleName.MEMBER)
    owner_invite_same_gym = _make_invitation(gym_a, RoleName.GYM_OWNER)

    for blocked_invite in (other_gym_invite, owner_invite_same_gym):
        with client_as(receptionist_a, FakeSession(scalar_results=[blocked_invite])) as client:
            assert client.post(f"/api/v1/invitations/{blocked_invite.id}/revoke").status_code == 403
        with client_as(receptionist_a, FakeSession(scalar_results=[blocked_invite])) as client:
            assert client.post(f"/api/v1/invitations/{blocked_invite.id}/reissue").status_code == 403

    for non_manager_role in (RoleName.TRAINER, RoleName.MEMBER):
        user = _make_user(non_manager_role, gym_a.id)
        with client_as(user, FakeSession(scalar_results=[gym_a])) as client:
            assert (
                client.post(
                    "/api/v1/invitations",
                    json={"role": "member", "email": "m@example.com"},
                ).status_code
                == 403
            )
            assert client.get("/api/v1/invitations").status_code == 403
