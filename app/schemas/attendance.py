from datetime import datetime
from typing import Literal
from uuid import UUID

from pydantic import AwareDatetime, BaseModel, Field

from app.models.enums import AttendanceSource, QrTokenMode
from app.schemas.common import EnterpriseRead

KeyProtectionLevel = Literal[
    "strongbox",
    "tee",
    "secure_enclave",
    "keychain_software",
    "software",
    "unknown",
]
DevicePlatform = Literal["android", "ios"]
ReaderPlatform = Literal["android", "ios", "web"]
ActionHint = Literal["auto", "check_in", "check_out"]


class AttendanceCreate(BaseModel):
    member_id: UUID
    trainer_id: UUID | None = None
    check_in_at: AwareDatetime
    check_out_at: AwareDatetime | None = None
    source: AttendanceSource = AttendanceSource.MANUAL
    notes: str | None = Field(default=None, max_length=600)
    device_payload: dict = Field(default_factory=dict)


class AttendanceUpdate(BaseModel):
    trainer_id: UUID | None = None
    check_out_at: AwareDatetime | None = None
    source: AttendanceSource | None = None
    notes: str | None = Field(default=None, max_length=600)
    device_payload: dict | None = None


class AttendanceQrScan(BaseModel):
    token: str = Field(min_length=20, max_length=4096)


class DailyAttendanceQr(BaseModel):
    token: str
    gym_id: UUID
    gym_name: str
    attendance_date: str
    expires_at: datetime


class AttendanceRead(EnterpriseRead):
    gym_id: UUID
    gym_name: str | None = None
    member_id: UUID
    member_name: str | None = None
    trainer_id: UUID | None
    trainer_name: str | None = None
    check_in_at: datetime
    check_out_at: datetime | None
    source: str
    verification_method: str | None = None
    credential_id: UUID | None = None
    reader_device_id: UUID | None = None
    notes: str | None
    device_payload: dict


class DailyAttendanceStats(BaseModel):
    attendance_date: str
    daily_visit_limit: int
    total_check_ins: int
    total_check_outs: int
    currently_checked_in: int
    members_at_limit: int = 0
    checked_in_members: list[AttendanceRead]


class AttendancePolicyRead(BaseModel):
    nfc_enabled: bool
    qr_enabled: bool
    qr_ttl_seconds: int
    nfc_challenge_ttl_seconds: int
    require_authorized_reader: bool
    notify_member_on_checkin: bool
    notify_staff_on_checkin: bool
    allow_legacy_daily_qr: bool
    allow_member_self_checkin: bool


class AttendancePolicyUpdate(BaseModel):
    nfc_enabled: bool | None = None
    qr_enabled: bool | None = None
    qr_ttl_seconds: int | None = Field(default=None, ge=15, le=120)
    nfc_challenge_ttl_seconds: int | None = Field(default=None, ge=15, le=60)
    require_authorized_reader: bool | None = None
    notify_member_on_checkin: bool | None = None
    notify_staff_on_checkin: bool | None = None
    allow_legacy_daily_qr: bool | None = None
    allow_member_self_checkin: bool | None = None


class AttendanceCapabilitiesRead(BaseModel):
    gym_id: UUID
    gym_name: str
    gym_timezone: str
    protocol_version: int = 1
    nfc_aid: str
    supported_key_algorithms: list[str]
    policy: AttendancePolicyRead
    caller_role: str
    can_manage_attendance: bool
    can_scan_attendance: bool
    can_configure_gym: bool
    can_enroll_own_credential: bool
    ios_hce_note: str


class DeviceCredentialEnrollRequest(BaseModel):
    device_identifier: str = Field(min_length=8, max_length=128)
    device_label: str = Field(min_length=1, max_length=120)
    platform: DevicePlatform
    os_version: str | None = Field(default=None, max_length=40)
    public_key_spki_b64: str = Field(min_length=60, max_length=512)
    key_protection_level: KeyProtectionLevel = "unknown"
    nfc_presentment_capable: bool = False
    replace_credential_id: UUID | None = None
    proof_nonce: str | None = Field(default=None, min_length=8, max_length=128)
    proof_signature_b64: str | None = Field(default=None, min_length=60, max_length=256)


class DeviceCredentialRead(EnterpriseRead):
    gym_id: UUID
    user_id: UUID
    member_id: UUID | None = None
    device_label: str
    platform: str
    os_version: str | None = None
    key_algorithm: str
    public_key_sha256: str
    key_protection_level: str
    nfc_presentment_capable: bool
    status: str
    last_counter: int
    enrolled_at: datetime
    last_used_at: datetime | None = None
    revoked_at: datetime | None = None
    revocation_reason: str | None = None


class RevokeDeviceRequest(BaseModel):
    reason: str | None = Field(default=None, max_length=240)


class ReaderDeviceRegisterRequest(BaseModel):
    device_identifier: str = Field(min_length=8, max_length=128)
    device_label: str = Field(min_length=1, max_length=120)
    platform: ReaderPlatform
    supports_nfc_reader: bool = False
    supports_qr_scanner: bool = True


class ReaderDeviceRead(EnterpriseRead):
    gym_id: UUID
    authorized_by_user_id: UUID | None = None
    assigned_user_id: UUID | None = None
    device_label: str
    platform: str
    supports_nfc_reader: bool
    supports_qr_scanner: bool
    status: str
    authorized_at: datetime | None = None
    last_seen_at: datetime | None = None
    revoked_at: datetime | None = None
    revocation_reason: str | None = None


class NfcChallengeCreateRequest(BaseModel):
    action_hint: ActionHint = "auto"
    reader_device_id: UUID | None = None
    device_identifier: str | None = Field(default=None, min_length=8, max_length=128)
    session_id: UUID | None = None


class NfcChallengeRead(BaseModel):
    challenge_id: UUID
    gym_id: UUID
    session_id: UUID
    reader_device_id: UUID | None = None
    protocol_version: int
    nfc_aid: str
    action_hint: str
    action_code: int
    nonce_b64: str
    reader_context_hash_hex: str
    expires_at: datetime
    expires_at_epoch_sec: int
    ttl_seconds: int


class NfcVerifyRequest(BaseModel):
    challenge_id: UUID
    credential_id: UUID
    protocol_version: int = Field(default=1, ge=1, le=255)
    action_code: int = Field(default=0, ge=0, le=2)
    counter: int = Field(ge=1, le=0xFFFFFFFF)
    signature_raw_b64: str = Field(min_length=80, max_length=128)
    reader_device_id: UUID | None = None
    device_identifier: str | None = Field(default=None, min_length=8, max_length=128)
    rf_exchange_ms: int | None = Field(default=None, ge=0, le=30_000)


class QrIssueRequest(BaseModel):
    mode: QrTokenMode = QrTokenMode.MEMBER_PASS
    action_hint: ActionHint = "auto"
    reader_device_id: UUID | None = None
    device_identifier: str | None = Field(default=None, min_length=8, max_length=128)


class QrIssueRead(BaseModel):
    token: str
    qr_token_id: UUID
    mode: str
    action_hint: str
    gym_id: UUID
    gym_name: str
    expires_at: datetime
    expires_in_seconds: int


class QrTokenStatusRead(BaseModel):
    qr_token_id: UUID
    status: str
    mode: str
    expires_at: datetime
    redeemed_at: datetime | None = None
    attendance_id: UUID | None = None
    member_name: str | None = None
    action: Literal["check_in", "check_out"] | None = None


class QrRedeemRequest(BaseModel):
    token: str = Field(min_length=20, max_length=4096)
    reader_device_id: UUID | None = None
    device_identifier: str | None = Field(default=None, min_length=8, max_length=128)


class AttendanceVerificationResult(BaseModel):
    attendance: AttendanceRead
    action: Literal["check_in", "check_out"]
    verification_method: str
    idempotent_replay: bool = False
    member_name: str | None = None
    membership_plan_name: str | None = None
    message: str


class VerificationAttemptRead(BaseModel):
    id: UUID
    method: str
    outcome: str
    failure_code: str | None = None
    rf_exchange_ms: int | None = None
    created_at: datetime
    details: dict = Field(default_factory=dict)


class AttendanceTransactionRead(BaseModel):
    attendance: AttendanceRead
    attempts: list[VerificationAttemptRead]
