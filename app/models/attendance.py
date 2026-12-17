import uuid
from datetime import UTC, datetime

from sqlalchemy import (
    BigInteger,
    Boolean,
    DateTime,
    ForeignKey,
    Index,
    Integer,
    SmallInteger,
    String,
    Text,
    UniqueConstraint,
    text,
)
from sqlalchemy.dialects.postgresql import JSONB, UUID
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.models.base import Base, EnterpriseMixin, TenantMixin
from app.models.enums import (
    AttendanceSource,
    ChallengeStatus,
    CredentialStatus,
    QrTokenStatus,
    ReaderDeviceStatus,
)

MAX_DAILY_VISITS = 4


class AttendanceDeviceCredential(TenantMixin, EnterpriseMixin, Base):
    """Registered member/trainer ECDSA P-256 public key for NFC/device verification."""

    __tablename__ = "attendance_device_credentials"
    __table_args__ = (
        UniqueConstraint("gym_id", "public_key_sha256", name="uq_att_cred_gym_pubkey_sha256"),
        Index("ix_att_cred_gym_user_status", "gym_id", "user_id", "status"),
        Index("ix_att_cred_gym_member_status", "gym_id", "member_id", "status"),
    )

    user_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("users.id", ondelete="CASCADE"), nullable=False
    )
    member_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), ForeignKey("members.id", ondelete="CASCADE"), nullable=True
    )
    device_fingerprint_hash: Mapped[str] = mapped_column(String(64), nullable=False)
    device_label: Mapped[str] = mapped_column(String(120), nullable=False)
    platform: Mapped[str] = mapped_column(String(16), nullable=False)
    os_version: Mapped[str | None] = mapped_column(String(40), nullable=True)
    key_algorithm: Mapped[str] = mapped_column(
        String(32), default="ecdsa_p256_sha256", server_default="ecdsa_p256_sha256", nullable=False
    )
    public_key_spki_b64: Mapped[str] = mapped_column(Text, nullable=False)
    public_key_sha256: Mapped[str] = mapped_column(String(64), nullable=False)
    key_protection_level: Mapped[str] = mapped_column(
        String(32), default="unknown", server_default="unknown", nullable=False
    )
    nfc_presentment_capable: Mapped[bool] = mapped_column(
        Boolean, default=False, server_default=text("false"), nullable=False
    )
    status: Mapped[str] = mapped_column(
        String(24), default=CredentialStatus.ACTIVE.value, server_default="active", nullable=False
    )
    last_counter: Mapped[int] = mapped_column(
        BigInteger, default=0, server_default="0", nullable=False
    )
    enrolled_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    last_used_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    revoked_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    revoked_by: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), ForeignKey("users.id", ondelete="SET NULL"), nullable=True
    )
    revocation_reason: Mapped[str | None] = mapped_column(String(240), nullable=True)


class AttendanceReaderDevice(TenantMixin, EnterpriseMixin, Base):
    """Gym owner / receptionist / authorized staff attendance reader phone registry."""

    __tablename__ = "attendance_reader_devices"
    __table_args__ = (
        UniqueConstraint("gym_id", "device_identifier_hash", name="uq_att_reader_gym_dev_hash"),
        Index("ix_att_reader_gym_status", "gym_id", "status"),
    )

    authorized_by_user_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), ForeignKey("users.id", ondelete="SET NULL"), nullable=True
    )
    assigned_user_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), ForeignKey("users.id", ondelete="SET NULL"), nullable=True
    )
    device_identifier_hash: Mapped[str] = mapped_column(String(64), nullable=False)
    device_label: Mapped[str] = mapped_column(String(120), nullable=False)
    platform: Mapped[str] = mapped_column(String(16), nullable=False)
    supports_nfc_reader: Mapped[bool] = mapped_column(
        Boolean, default=False, server_default=text("false"), nullable=False
    )
    supports_qr_scanner: Mapped[bool] = mapped_column(
        Boolean, default=True, server_default=text("true"), nullable=False
    )
    status: Mapped[str] = mapped_column(
        String(24), default=ReaderDeviceStatus.PENDING.value, server_default="pending", nullable=False
    )
    authorized_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    last_seen_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    revoked_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    revoked_by: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), ForeignKey("users.id", ondelete="SET NULL"), nullable=True
    )
    revocation_reason: Mapped[str | None] = mapped_column(String(240), nullable=True)


class Attendance(TenantMixin, EnterpriseMixin, Base):
    __tablename__ = "attendance"
    __table_args__ = (
        Index("ix_attendance_gym_member_checkin", "gym_id", "member_id", "check_in_at"),
        Index(
            "uq_attendance_gym_idempotency",
            "gym_id",
            "idempotency_key",
            unique=True,
            postgresql_where=text("idempotency_key IS NOT NULL"),
        ),
    )

    member_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), ForeignKey("members.id"), nullable=False)
    trainer_id: Mapped[uuid.UUID | None] = mapped_column(UUID(as_uuid=True), ForeignKey("trainers.id"), nullable=True)
    check_in_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    check_out_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    source: Mapped[str] = mapped_column(String(40), default=AttendanceSource.MANUAL.value, nullable=False)
    verification_method: Mapped[str | None] = mapped_column(String(40), nullable=True)
    credential_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), ForeignKey("attendance_device_credentials.id", ondelete="SET NULL"), nullable=True
    )
    reader_device_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), ForeignKey("attendance_reader_devices.id", ondelete="SET NULL"), nullable=True
    )
    idempotency_key: Mapped[str | None] = mapped_column(String(128), nullable=True)
    notes: Mapped[str | None] = mapped_column(String(600), nullable=True)
    device_payload: Mapped[dict] = mapped_column(JSONB, default=dict, nullable=False)

    member = relationship("Member", foreign_keys=[member_id])
    trainer = relationship("Trainer", foreign_keys=[trainer_id])

    @property
    def member_name(self) -> str | None:
        member = getattr(self, "member", None)
        if member is None or member.gym_id != self.gym_id:
            return None
        return member.member_name

    @property
    def trainer_name(self) -> str | None:
        trainer = getattr(self, "trainer", None)
        if trainer is None or trainer.gym_id != self.gym_id:
            return None
        return trainer.full_name


class AttendanceChallenge(TenantMixin, EnterpriseMixin, Base):
    """Short-lived single-use cryptographic challenge for ISO 7816-4 NFC verification."""

    __tablename__ = "attendance_challenges"
    __table_args__ = (
        Index("ix_att_chal_gym_status_exp", "gym_id", "status", "expires_at"),
        Index("ix_att_chal_expires_at", "expires_at"),
        Index(
            "uq_att_chal_gym_idempotency",
            "gym_id",
            "idempotency_key",
            unique=True,
            postgresql_where=text("idempotency_key IS NOT NULL"),
        ),
    )

    reader_user_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("users.id", ondelete="CASCADE"), nullable=False
    )
    reader_device_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), ForeignKey("attendance_reader_devices.id", ondelete="SET NULL"), nullable=True
    )
    session_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), nullable=False)
    protocol_version: Mapped[int] = mapped_column(SmallInteger, default=1, server_default="1", nullable=False)
    action_hint: Mapped[str] = mapped_column(String(16), default="auto", server_default="auto", nullable=False)
    nonce_b64: Mapped[str] = mapped_column(String(64), nullable=False)
    nonce_sha256: Mapped[str] = mapped_column(String(64), unique=True, nullable=False)
    reader_context_hash_hex: Mapped[str] = mapped_column(String(16), nullable=False)
    status: Mapped[str] = mapped_column(
        String(24), default=ChallengeStatus.PENDING.value, server_default="pending", nullable=False
    )
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    consumed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    consumed_credential_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), ForeignKey("attendance_device_credentials.id", ondelete="SET NULL"), nullable=True
    )
    attendance_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), ForeignKey("attendance.id", ondelete="SET NULL"), nullable=True
    )
    idempotency_key: Mapped[str | None] = mapped_column(String(128), nullable=True)


class AttendanceQrToken(TenantMixin, EnterpriseMixin, Base):
    """Short-lived single-use opaque QR token stored strictly as keyed HMAC-SHA256 hash."""

    __tablename__ = "attendance_qr_tokens"
    __table_args__ = (
        Index("ix_att_qr_gym_status_exp", "gym_id", "status", "expires_at"),
        Index("ix_att_qr_gym_member_status", "gym_id", "member_id", "status"),
        Index("ix_att_qr_expires_at", "expires_at"),
        Index(
            "uq_att_qr_gym_idempotency",
            "gym_id",
            "idempotency_key",
            unique=True,
            postgresql_where=text("idempotency_key IS NOT NULL"),
        ),
    )

    mode: Mapped[str] = mapped_column(String(24), nullable=False)
    action_hint: Mapped[str] = mapped_column(String(16), default="auto", server_default="auto", nullable=False)
    token_hash: Mapped[str] = mapped_column(String(64), unique=True, nullable=False)
    issued_by_user_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("users.id", ondelete="CASCADE"), nullable=False
    )
    member_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), ForeignKey("members.id", ondelete="CASCADE"), nullable=True
    )
    reader_device_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), ForeignKey("attendance_reader_devices.id", ondelete="SET NULL"), nullable=True
    )
    status: Mapped[str] = mapped_column(
        String(24), default=QrTokenStatus.ACTIVE.value, server_default="active", nullable=False
    )
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    redeemed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    redeemed_by_user_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), ForeignKey("users.id", ondelete="SET NULL"), nullable=True
    )
    attendance_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), ForeignKey("attendance.id", ondelete="SET NULL"), nullable=True
    )
    idempotency_key: Mapped[str | None] = mapped_column(String(128), nullable=True)


class AttendanceVerificationAttempt(TenantMixin, EnterpriseMixin, Base):
    """Forensic log of accepted, rejected, and idempotently replayed attendance attempts."""

    __tablename__ = "attendance_verification_attempts"
    __table_args__ = (
        Index("ix_att_attempt_gym_created", "gym_id", "created_at"),
        Index("ix_att_attempt_gym_outcome_created", "gym_id", "outcome", "created_at"),
        Index("ix_att_attempt_gym_member_created", "gym_id", "member_id", "created_at"),
    )

    method: Mapped[str] = mapped_column(String(32), nullable=False)
    outcome: Mapped[str] = mapped_column(String(24), nullable=False)
    failure_code: Mapped[str | None] = mapped_column(String(64), nullable=True)
    actor_user_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), ForeignKey("users.id", ondelete="SET NULL"), nullable=True
    )
    member_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), ForeignKey("members.id", ondelete="SET NULL"), nullable=True
    )
    credential_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), ForeignKey("attendance_device_credentials.id", ondelete="SET NULL"), nullable=True
    )
    reader_device_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), ForeignKey("attendance_reader_devices.id", ondelete="SET NULL"), nullable=True
    )
    challenge_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), ForeignKey("attendance_challenges.id", ondelete="SET NULL"), nullable=True
    )
    qr_token_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), ForeignKey("attendance_qr_tokens.id", ondelete="SET NULL"), nullable=True
    )
    attendance_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), ForeignKey("attendance.id", ondelete="SET NULL"), nullable=True
    )
    rf_exchange_ms: Mapped[int | None] = mapped_column(Integer, nullable=True)
    request_id: Mapped[str | None] = mapped_column(String(80), nullable=True)
    client_ip_hash: Mapped[str | None] = mapped_column(String(64), nullable=True)
    details: Mapped[dict] = mapped_column(JSONB, default=dict, nullable=False)


def daily_visit_limit(db, member):
    from app.models.plans import MembershipPlan

    plan = db.get(MembershipPlan, member.membership_plan_id) if member.membership_plan_id else None
    return plan.daily_visit_limit if plan and plan.gym_id == member.gym_id else MAX_DAILY_VISITS


def _as_utc(value: datetime) -> datetime:
    if value.tzinfo is None:
        return value.replace(tzinfo=UTC)
    return value.astimezone(UTC)


def checkout_ready(record):
    return (datetime.now(UTC) - _as_utc(record.check_in_at)).total_seconds() >= 1800


def require_checkout_ready(record):
    from fastapi import HTTPException

    if not checkout_ready(record):
        raise HTTPException(409, "Checkout becomes available 30 minutes after check-in.")
