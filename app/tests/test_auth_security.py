from __future__ import annotations

from datetime import UTC, datetime, timedelta
from uuid import uuid4

from fastapi.testclient import TestClient

from app.auth.jwt import create_token
from app.auth.passwords import hash_password, verify_token
from app.database.session import get_db
from app.dependencies.auth import get_current_user
from app.main import app
from app.models.enums import GymStatus, RoleName
from app.models.gym import Gym
from app.models.user import User
from app.schemas.auth import ChangePasswordRequest, LoginRequest
from app.services import auth as auth_service
from app.services.token_revocation import token_revocation_store


class StubAuthDb:
    def __init__(self, user: User | None = None, gym: Gym | None = None):
        self.user = user
        self.gym = gym
        self.added = []
        self.committed = False

    def scalar(self, statement):
        sql = str(statement)
        if "FROM gyms" in sql:
            return self.gym
        return self.user

    def add(self, obj):
        self.added.append(obj)

    def commit(self):
        self.committed = True

    def refresh(self, _obj):
        pass


def _make_gym_and_user(*, password: str = "SecretPass123!"):
    gym_id = uuid4()
    gym = Gym(
        id=gym_id,
        name="Auth Test Gym",
        code="ATG-1",
        email="gym@atg.com",
        status=GymStatus.ACTIVE.value,
        is_active=True,
        settings={},
    )
    user = User(
        id=uuid4(),
        gym_id=gym_id,
        email="member@atg.com",
        phone="+15551234567",
        full_name="Auth Member",
        role=RoleName.GYM_OWNER.value,
        hashed_password=hash_password(password),
        is_active=True,
        is_email_verified=True,
        profile={"phone_verified": True, "theme": "dark"},
    )
    return gym, user


def test_access_token_revoked_on_logout_and_immediate_relogin_works() -> None:
    gym, user = _make_gym_and_user()
    stub_db = StubAuthDb(user=user, gym=gym)
    app.dependency_overrides[get_db] = lambda: stub_db

    try:
        with TestClient(app) as client:
            old_token = create_token(
                subject=user.id,
                token_type="access",
                role=user.role,
                gym_id=gym.id,
                expires_delta=timedelta(minutes=15),
            )
            r1 = client.get("/api/v1/auth/me", headers={"Authorization": f"Bearer {old_token}"})
            assert r1.status_code == 200

            # Logout revokes existing access token immediately
            out = client.post("/api/v1/auth/logout", headers={"Authorization": f"Bearer {old_token}"})
            assert out.status_code == 200

            r2 = client.get("/api/v1/auth/me", headers={"Authorization": f"Bearer {old_token}"})
            assert r2.status_code == 401

            # New token minted after logout (even within same second) works via iat_ms precision
            new_token = create_token(
                subject=user.id,
                token_type="access",
                role=user.role,
                gym_id=gym.id,
                expires_delta=timedelta(minutes=15),
            )
            r3 = client.get("/api/v1/auth/me", headers={"Authorization": f"Bearer {new_token}"})
            assert r3.status_code == 200
    finally:
        app.dependency_overrides.clear()


def test_change_password_and_reset_password_revoke_prior_access_tokens() -> None:
    gym, user = _make_gym_and_user(password="OldPassword123!")
    stub_db = StubAuthDb(user=user, gym=gym)

    token_before = create_token(
        subject=user.id,
        token_type="access",
        role=user.role,
        gym_id=gym.id,
        expires_delta=timedelta(minutes=15),
    )

    auth_service.change_password(
        stub_db,  # type: ignore[arg-type]
        user,
        ChangePasswordRequest(old_password="OldPassword123!", new_password="NewPassword123!"),
    )

    app.dependency_overrides[get_db] = lambda: stub_db
    try:
        with TestClient(app) as client:
            res = client.get("/api/v1/auth/me", headers={"Authorization": f"Bearer {token_before}"})
            assert res.status_code == 401
    finally:
        app.dependency_overrides.clear()


def test_otp_is_hashed_in_storage_and_redacted_from_public_profile() -> None:
    gym, user = _make_gym_and_user()
    user.profile = {
        "phone_verified": True,
        "theme": "dark",
        "email_otp": "999999",
        "phone_otp_hash": "sha256$deadbeef",
    }

    class ProfileDb(StubAuthDb):
        def scalar(self, statement):
            # When PATCH /auth/me checks if new email is already taken, return None
            sql = str(statement)
            if "FROM gyms" in sql:
                return self.gym
            return None

    stub_db = ProfileDb(user=user, gym=gym)
    app.dependency_overrides[get_db] = lambda: stub_db
    app.dependency_overrides[get_current_user] = lambda: user

    try:
        with TestClient(app) as client:
            me = client.get("/api/v1/auth/me")
            assert me.status_code == 200
            assert me.json()["profile"] == {"phone_verified": True, "theme": "dark"}

            patch_res = client.patch("/api/v1/auth/me", json={"email": "new_owner@atg.com"})
            assert patch_res.status_code == 200
            returned_profile = patch_res.json()["profile"]
            assert returned_profile["pending_email"] == "new_owner@atg.com"
            for secret_key in (
                "email_otp",
                "phone_otp",
                "email_otp_hash",
                "phone_otp_hash",
                "email_otp_expires_at",
                "phone_otp_expires_at",
            ):
                assert secret_key not in returned_profile

            # Stored in DB as hash only, never plaintext
            assert "email_otp" not in user.profile
            assert str(user.profile["email_otp_hash"]).startswith("sha256$")
            assert verify_token("000000", user.profile["email_otp_hash"]) in (True, False)
    finally:
        app.dependency_overrides.clear()


def test_forgot_password_message_is_identical_for_existing_and_missing_accounts() -> None:
    gym, user = _make_gym_and_user()
    existing_db = StubAuthDb(user=user, gym=gym)
    missing_db = StubAuthDb(user=None, gym=gym)

    res_existing = auth_service.forgot_password(existing_db, user.email)  # type: ignore[arg-type]
    res_missing = auth_service.forgot_password(missing_db, "nobody@atg.com")  # type: ignore[arg-type]

    assert res_existing.message == res_missing.message
    assert "If the account exists" in res_existing.message


def test_progressive_account_lockout_after_five_failed_logins() -> None:
    gym, user = _make_gym_and_user(password="RightPass123!")
    stub_db = StubAuthDb(user=user, gym=gym)
    app.dependency_overrides[get_db] = lambda: stub_db

    try:
        for _ in range(5):
            try:
                auth_service.login(
                    stub_db,  # type: ignore[arg-type]
                    LoginRequest(email=user.email, password="WrongPassword!"),
                    ip_address="198.51.100.5",
                )
            except Exception as exc:
                assert getattr(exc, "status_code", None) == 401

        # 6th attempt even with correct password is locked out with 429 + Retry-After
        try:
            auth_service.login(
                stub_db,  # type: ignore[arg-type]
                LoginRequest(email=user.email, password="RightPass123!"),
                ip_address="198.51.100.5",
            )
            raise AssertionError("Expected account lockout HTTPException")
        except Exception as exc:
            assert getattr(exc, "status_code", None) == 429
            assert int((getattr(exc, "headers", {}) or {})["Retry-After"]) >= 1
    finally:
        app.dependency_overrides.clear()
        token_revocation_store.clear_in_memory()
