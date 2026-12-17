from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from uuid import uuid4

from app.models.enums import InvitationStatus, RoleName
from app.services.invitations import _read


def test_invitation_read_never_re_exposes_the_bearer_token():
    now = datetime.now(UTC)
    invitation = SimpleNamespace(
        id=uuid4(),
        gym_id=uuid4(),
        gym=None,
        role=RoleName.MEMBER.value,
        email="member@example.com",
        status=InvitationStatus.ACTIVE.value,
        expires_at=now + timedelta(hours=1),
        use_count=0,
        max_uses=1,
        created_at=now,
        created_by=uuid4(),
        used_at=None,
        used_by=None,
    )

    result = _read(invitation)  # type: ignore[arg-type]
    assert result.token is None


def test_invitation_read_includes_member_phone_name_and_type_without_exposing_token():
    now = datetime.now(UTC)
    member_id = uuid4()
    invitation = SimpleNamespace(
        id=uuid4(),
        gym_id=uuid4(),
        gym=SimpleNamespace(name="ZD Fitness"),
        role=RoleName.MEMBER.value,
        email=None,
        phone="+91 9876543210",
        invited_name="Aarav Sharma",
        invitation_type="existing_member",
        existing_member_id=member_id,
        status=InvitationStatus.ACTIVE.value,
        expires_at=now + timedelta(hours=24),
        use_count=0,
        max_uses=1,
        created_at=now,
        created_by=uuid4(),
        used_at=None,
        used_by=None,
    )

    result = _read(invitation)  # type: ignore[arg-type]
    assert result.token is None
    assert result.gym_name == "ZD Fitness"
    assert result.phone == "+91 9876543210"
    assert result.invited_name == "Aarav Sharma"
    assert result.invitation_type == "existing_member"
    assert result.existing_member_id == member_id
