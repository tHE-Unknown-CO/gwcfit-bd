"""Unified authoritative attendance verification, credential, reader, and QR service.

NFC challenge-response, opaque QR Mode A, opaque QR Mode B, legacy QR routes,
and shared manual attendance rules all run through this module.
"""
from __future__ import annotations

import base64
import logging
from dataclasses import dataclass
from datetime import UTC, date, datetime, time, timedelta
from typing import Literal
from uuid import UUID, uuid4
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from fastapi import HTTPException, status
from sqlalchemy import delete, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.core.config import get_settings
from app.models.attendance import (
    Attendance,
    AttendanceChallenge,
    AttendanceDeviceCredential,
    AttendanceQrToken,
    AttendanceReaderDevice,
    AttendanceVerificationAttempt,
    _as_utc,
    daily_visit_limit,
)
from app.models.audit import AuditLog
from app.models.enums import (
    AttendanceSource,
    AttendanceVerificationMethod,
    ChallengeStatus,
    CredentialStatus,
    GymStatus,
    PermissionCode,
    QrTokenMode,
    QrTokenStatus,
    ReaderDeviceStatus,
    RoleName,
)
from app.models.gym import Gym
from app.models.member import Member
from app.models.trainer import Trainer
from app.models.user import User
from app.permissions.rbac import has_permission
from app.services.attendance_crypto import (
    ACTION_CODES,
    PROTOCOL_VERSION_V1,
    build_enrollment_proof_message,
    build_nfc_transcript_v1,
    compute_reader_context_hash8,
    generate_nfc_nonce,
    generate_opaque_qr_token,
    hash_client_ip,
    hash_device_identifier,
    hash_qr_token,
    is_opaque_qr_token,
    parse_and_normalize_p256_spki,
    verify_p256_raw_signature,
)
from app.services.notification_service import enqueue_event

logger = logging.getLogger("pulsefit.attendance")

CHECKOUT_MIN_WAIT_SECONDS = 1800
POLICY_SETTINGS_KEY = "attendance_policy"


@dataclass(frozen=True)
class RequestAuditContext:
    request_id: str | None = None
    client_ip: str | None = None
    user_agent: str | None = None
    idempotency_key: str | None = None


@dataclass(frozen=True)
class AttendancePolicy:
    nfc_enabled: bool = True
    qr_enabled: bool = True
    qr_ttl_seconds: int = 45
    nfc_challenge_ttl_seconds: int = 30
    require_authorized_reader: bool = False
    notify_member_on_checkin: bool = True
    notify_staff_on_checkin: bool = False
    # Approved transition defaults: keep legacy 24h daily QR & self check-in enabled temporarily,
    # toggleable per gym by Gym Owner / CONFIGURE_GYM.
    allow_legacy_daily_qr: bool = True
    allow_member_self_checkin: bool = True

    def to_dict(self) -> dict:
        return {
            "nfc_enabled": self.nfc_enabled,
            "qr_enabled": self.qr_enabled,
            "qr_ttl_seconds": self.qr_ttl_seconds,
            "nfc_challenge_ttl_seconds": self.nfc_challenge_ttl_seconds,
            "require_authorized_reader": self.require_authorized_reader,
            "notify_member_on_checkin": self.notify_member_on_checkin,
            "notify_staff_on_checkin": self.notify_staff_on_checkin,
            "allow_legacy_daily_qr": self.allow_legacy_daily_qr,
            "allow_member_self_checkin": self.allow_member_self_checkin,
        }


def _qr_secret_material() -> str:
    settings = get_settings()
    return settings.attendance_token_pepper or settings.jwt_secret_key


def _normalize_idempotency_key(raw: str | None) -> str | None:
    if raw is None:
        return None
    cleaned = raw.strip()
    if not cleaned:
        return None
    return cleaned[:128]


def _raise_coded(status_code: int, code: str, detail: str) -> None:
    raise HTTPException(
        status_code=status_code,
        detail=detail,
        headers={"X-Attendance-Error-Code": code},
    )


def _record_rejection_and_raise(
    db: Session,
    *,
    gym_id: UUID,
    method: str,
    status_code: int,
    failure_code: str,
    detail: str,
    actor_user_id: UUID | None = None,
    member_id: UUID | None = None,
    credential_id: UUID | None = None,
    reader_device_id: UUID | None = None,
    challenge_id: UUID | None = None,
    qr_token_id: UUID | None = None,
    rf_exchange_ms: int | None = None,
    audit_ctx: RequestAuditContext | None = None,
    details: dict | None = None,
) -> None:
    """Persist forensic rejection row safely even after rolling back uncommitted changes."""
    try:
        db.add(
            AttendanceVerificationAttempt(
                gym_id=gym_id,
                method=method,
                outcome="rejected",
                failure_code=failure_code,
                actor_user_id=actor_user_id,
                member_id=member_id,
                credential_id=credential_id,
                reader_device_id=reader_device_id,
                challenge_id=challenge_id,
                qr_token_id=qr_token_id,
                rf_exchange_ms=rf_exchange_ms,
                request_id=audit_ctx.request_id if audit_ctx else None,
                client_ip_hash=hash_client_ip(audit_ctx.client_ip if audit_ctx else None),
                details=details or {},
                created_by=actor_user_id,
                updated_by=actor_user_id,
            )
        )
        db.commit()
    except Exception:
        db.rollback()
        logger.exception("Failed to persist rejected attendance attempt failure_code=%s", failure_code)
    _raise_coded(status_code, failure_code, detail)


def gym_day_window(gym: Gym, reference_utc: datetime | None = None) -> tuple[datetime, datetime, str, date]:
    """Return (day_start_utc, day_end_utc, iso_date, local_date) using the gym's IANA timezone."""
    try:
        zone = ZoneInfo(gym.timezone or "UTC")
    except ZoneInfoNotFoundError:
        zone = UTC
    now_local = (reference_utc.astimezone(zone) if reference_utc else datetime.now(zone))
    local_date = now_local.date()
    start = datetime.combine(local_date, time.min, tzinfo=zone)
    end = start + timedelta(days=1)
    return start.astimezone(UTC), end.astimezone(UTC), local_date.isoformat(), local_date


def is_membership_active(member: Member, local_date: date) -> bool:
    return (
        bool(member.is_active)
        and (member.status or "").strip().lower() == "active"
        and (member.membership_starts_at is None or member.membership_starts_at <= local_date)
        and (member.membership_ends_at is None or member.membership_ends_at >= local_date)
    )


def get_gym_attendance_policy(gym: Gym) -> AttendancePolicy:
    settings = get_settings()
    raw = (gym.settings or {}).get(POLICY_SETTINGS_KEY)
    if not isinstance(raw, dict):
        return AttendancePolicy(
            qr_ttl_seconds=settings.attendance_qr_ttl_seconds,
            nfc_challenge_ttl_seconds=settings.attendance_nfc_challenge_ttl_seconds,
        )

    def _int_bounded(key: str, default: int, lo: int, hi: int) -> int:
        val = raw.get(key, default)
        try:
            num = int(val)
        except (TypeError, ValueError):
            return default
        return max(lo, min(hi, num))

    return AttendancePolicy(
        nfc_enabled=bool(raw.get("nfc_enabled", True)),
        qr_enabled=bool(raw.get("qr_enabled", True)),
        qr_ttl_seconds=_int_bounded("qr_ttl_seconds", settings.attendance_qr_ttl_seconds, 15, 120),
        nfc_challenge_ttl_seconds=_int_bounded(
            "nfc_challenge_ttl_seconds", settings.attendance_nfc_challenge_ttl_seconds, 15, 60
        ),
        require_authorized_reader=bool(raw.get("require_authorized_reader", False)),
        notify_member_on_checkin=bool(raw.get("notify_member_on_checkin", True)),
        notify_staff_on_checkin=bool(raw.get("notify_staff_on_checkin", False)),
        allow_legacy_daily_qr=bool(raw.get("allow_legacy_daily_qr", True)),
        allow_member_self_checkin=bool(raw.get("allow_member_self_checkin", True)),
    )


def update_gym_attendance_policy(
    db: Session,
    *,
    gym_id: UUID,
    actor: User,
    updates: dict,
    audit_ctx: RequestAuditContext | None = None,
) -> AttendancePolicy:
    if not has_permission(actor, PermissionCode.CONFIGURE_GYM):
        _raise_coded(status.HTTP_403_FORBIDDEN, "ACCESS_DENIED", "Gym configuration permission is required.")

    gym = db.scalar(select(Gym).where(Gym.id == gym_id, Gym.is_active.is_(True)).with_for_update())
    if gym is None or gym.status != GymStatus.ACTIVE.value:
        _raise_coded(status.HTTP_404_NOT_FOUND, "GYM_NOT_FOUND", "Active gym was not found.")

    current = get_gym_attendance_policy(gym).to_dict()
    merged = {**current, **{k: v for k, v in updates.items() if v is not None}}
    gym.settings = {**(gym.settings or {}), POLICY_SETTINGS_KEY: merged}
    gym.updated_by = actor.id

    write_audit_log(
        db,
        gym_id=gym_id,
        actor=actor,
        action="attendance.policy.updated",
        resource_type="gym",
        resource_id=gym.id,
        extra_data={"before": current, "after": merged},
        audit_ctx=audit_ctx,
    )
    db.commit()
    db.refresh(gym)
    return get_gym_attendance_policy(gym)


def write_audit_log(
    db: Session,
    *,
    gym_id: UUID | None,
    actor: User | None,
    action: str,
    resource_type: str,
    resource_id: UUID | None = None,
    extra_data: dict | None = None,
    audit_ctx: RequestAuditContext | None = None,
) -> None:
    actor_id = actor.id if actor is not None else None
    db.add(
        AuditLog(
            gym_id=gym_id,
            actor_user_id=actor_id,
            action=action,
            resource_type=resource_type,
            resource_id=resource_id,
            ip_address=audit_ctx.client_ip if audit_ctx else None,
            user_agent=(audit_ctx.user_agent or "")[:600] if audit_ctx and audit_ctx.user_agent else None,
            extra_data=extra_data or {},
            created_by=actor_id,
            updated_by=actor_id,
        )
    )


def get_active_gym_or_raise(db: Session, gym_id: UUID) -> Gym:
    gym = db.scalar(select(Gym).where(Gym.id == gym_id))
    if gym is None or not gym.is_active or gym.status != GymStatus.ACTIVE.value:
        _raise_coded(status.HTTP_403_FORBIDDEN, "GYM_INACTIVE", "Gym is inactive or unavailable.")
    return gym


def get_current_trainer(db: Session, user: User) -> Trainer | None:
    if user.role != RoleName.TRAINER.value or user.gym_id is None:
        return None
    return db.scalar(
        select(Trainer).where(
            Trainer.user_id == user.id,
            Trainer.gym_id == user.gym_id,
            Trainer.is_active.is_(True),
        )
    )


def can_user_scan_members(user: User) -> bool:
    """Enforce the 16th RBAC PermissionCode (scan_attendance).

    Owners & receptionists hold scan_attendance by default; trainers
    require an explicit UserPermission override granting scan_attendance.
    """
    return has_permission(user, PermissionCode.SCAN_ATTENDANCE)


def _require_scanner_permission(user: User) -> None:
    if not can_user_scan_members(user):
        _raise_coded(
            status.HTTP_403_FORBIDDEN,
            "SCAN_PERMISSION_REQUIRED",
            "Attendance scanning permission (scan_attendance) is required.",
        )


def _check_trainer_member_scope(db: Session, actor: User, member: Member) -> bool:
    if actor.role != RoleName.TRAINER.value:
        return True
    trainer = get_current_trainer(db, actor)
    return trainer is not None and member.trainer_id == trainer.id


def _infer_reader_platform(user_agent: str | None) -> str:
    ua = (user_agent or "").lower()
    if "android" in ua:
        return "android"
    if "iphone" in ua or "ipad" in ua or "ios" in ua or "cfnetwork" in ua:
        return "ios"
    return "web"


def _resolve_reader_device(
    db: Session,
    *,
    gym_id: UUID,
    policy: AttendancePolicy,
    reader_device_id: UUID | None,
    device_identifier: str | None = None,
    actor: User | None = None,
    audit_ctx: RequestAuditContext | None = None,
) -> tuple[AttendanceReaderDevice | None, str | None, str | None]:
    """Return (reader_device, failure_code, failure_message)."""
    reader: AttendanceReaderDevice | None = None
    dev_hash: str | None = None
    if reader_device_id is not None:
        reader = db.scalar(
            select(AttendanceReaderDevice).where(
                AttendanceReaderDevice.id == reader_device_id,
                AttendanceReaderDevice.gym_id == gym_id,
                AttendanceReaderDevice.is_active.is_(True),
            )
        )
        if reader is None:
            return None, "READER_NOT_FOUND", "Registered reader device was not found for this gym."
    elif device_identifier and device_identifier.strip():
        dev_hash = hash_device_identifier(device_identifier.strip())
        reader = db.scalar(
            select(AttendanceReaderDevice).where(
                AttendanceReaderDevice.gym_id == gym_id,
                AttendanceReaderDevice.device_identifier_hash == dev_hash,
                AttendanceReaderDevice.is_active.is_(True),
            )
        )

    is_owner_authorizer = bool(
        actor is not None
        and actor.role == RoleName.GYM_OWNER.value
        and has_permission(actor, PermissionCode.CONFIGURE_GYM)
    )
    now = datetime.now(UTC)

    if reader is not None:
        if reader.status == ReaderDeviceStatus.REVOKED.value:
            return reader, "READER_REVOKED", "This reception reader device has been revoked by the gym owner."
        if policy.require_authorized_reader and reader.status != ReaderDeviceStatus.ACTIVE.value:
            if is_owner_authorizer and actor is not None:
                reader.status = ReaderDeviceStatus.ACTIVE.value
                reader.authorized_at = now
                reader.authorized_by_user_id = actor.id
                reader.last_seen_at = now
                reader.updated_by = actor.id
                write_audit_log(
                    db,
                    gym_id=gym_id,
                    actor=actor,
                    action="attendance.reader.auto_authorized_owner",
                    resource_type="attendance_reader_device",
                    resource_id=reader.id,
                    extra_data={"mode": "pending_upgrade"},
                    audit_ctx=audit_ctx,
                )
                db.flush()
                return reader, None, None
            return (
                reader,
                "READER_NOT_AUTHORIZED",
                "This reader device is awaiting approval from your gym owner.",
            )
        reader.last_seen_at = now
        return reader, None, None

    if policy.require_authorized_reader:
        if is_owner_authorizer and actor is not None and reader_device_id is None and dev_hash is not None:
            # Check for any soft-deleted row matching the unique (gym_id, device_identifier_hash) constraint.
            any_existing = db.scalar(
                select(AttendanceReaderDevice).where(
                    AttendanceReaderDevice.gym_id == gym_id,
                    AttendanceReaderDevice.device_identifier_hash == dev_hash,
                )
            )
            if any_existing is not None:
                if any_existing.status == ReaderDeviceStatus.REVOKED.value:
                    return (
                        any_existing,
                        "READER_REVOKED",
                        "This reception reader device has been revoked by the gym owner.",
                    )
                any_existing.is_active = True
                any_existing.status = ReaderDeviceStatus.ACTIVE.value
                any_existing.authorized_at = now
                any_existing.authorized_by_user_id = actor.id
                any_existing.assigned_user_id = actor.id
                any_existing.last_seen_at = now
                any_existing.updated_by = actor.id
                write_audit_log(
                    db,
                    gym_id=gym_id,
                    actor=actor,
                    action="attendance.reader.auto_authorized_owner",
                    resource_type="attendance_reader_device",
                    resource_id=any_existing.id,
                    extra_data={"mode": "reactivated"},
                    audit_ctx=audit_ctx,
                )
                db.flush()
                return any_existing, None, None

            platform = _infer_reader_platform(audit_ctx.user_agent if audit_ctx else None)
            auto_reader = AttendanceReaderDevice(
                gym_id=gym_id,
                authorized_by_user_id=actor.id,
                assigned_user_id=actor.id,
                device_identifier_hash=dev_hash,
                device_label="Gym Owner Device (Auto-Authorized)",
                platform=platform,
                supports_nfc_reader=platform in {"android", "ios"},
                supports_qr_scanner=True,
                status=ReaderDeviceStatus.ACTIVE.value,
                authorized_at=now,
                last_seen_at=now,
                created_by=actor.id,
                updated_by=actor.id,
            )
            db.add(auto_reader)
            db.flush()
            write_audit_log(
                db,
                gym_id=gym_id,
                actor=actor,
                action="attendance.reader.auto_authorized_owner",
                resource_type="attendance_reader_device",
                resource_id=auto_reader.id,
                extra_data={"mode": "auto_registered", "platform": platform},
                audit_ctx=audit_ctx,
            )
            return auto_reader, None, None

        return (
            None,
            "READER_NOT_AUTHORIZED",
            "This gym requires an owner-authorized reader device to scan attendance.",
        )
    return None, None, None


def _emit_attendance_notifications(
    db: Session,
    *,
    policy: AttendancePolicy,
    gym: Gym,
    member: Member,
    attendance: Attendance,
    action: Literal["check_in", "check_out"],
    method_label: str,
) -> None:
    """Enqueue deduplicated transactional outbox events inside the caller's DB transaction.

    Member and staff events MUST stay separate because notification_service.resolve_recipients
    filters all roles in a single event by the event's `permission` field.
    """
    event_type = "attendance.checked_in" if action == "check_in" else "attendance.checked_out"
    verb = "Checked in" if action == "check_in" else "Checked out"
    if policy.notify_member_on_checkin and member.user_id is not None:
        enqueue_event(
            db,
            event_key=f"{event_type}:member:{attendance.id}",
            event_type=event_type,
            gym_id=gym.id,
            roles=[RoleName.MEMBER.value],
            title=f"{verb} at {gym.name}",
            body=f"Your gym {verb.lower()} via {method_label} was confirmed.",
            category="attendance",
            member_id=member.id,
            permission=None,
        )
    if policy.notify_staff_on_checkin:
        enqueue_event(
            db,
            event_key=f"{event_type}:staff:{attendance.id}",
            event_type=event_type,
            gym_id=gym.id,
            roles=[
                RoleName.GYM_OWNER.value,
                RoleName.RECEPTIONIST.value,
                RoleName.TRAINER.value,
            ],
            title=f"{member.member_name} {verb.lower()}",
            body=f"Verified via {method_label}.",
            category="attendance",
            member_id=member.id,
            permission=PermissionCode.MANAGE_ATTENDANCE.value,
        )


def _method_display_label(method: str) -> str:
    return {
        AttendanceVerificationMethod.NFC_HCE_APDU.value: "NFC tap",
        AttendanceVerificationMethod.QR_MEMBER_PASS.value: "Dynamic Member QR",
        AttendanceVerificationMethod.QR_GYM_SESSION.value: "Gym Session QR",
        AttendanceVerificationMethod.LEGACY_DAILY_QR.value: "Daily Gym QR",
        AttendanceVerificationMethod.LEGACY_MEMBER_QR.value: "Member QR",
        AttendanceVerificationMethod.MANUAL_DESK.value: "Manual desk entry",
        AttendanceVerificationMethod.MEMBER_SELF.value: "Member self entry",
    }.get(method, method)


def _apply_attendance_mutation_locked(
    db: Session,
    *,
    gym: Gym,
    member: Member,
    actor: User,
    policy: AttendancePolicy,
    action_hint: str,
    source: AttendanceSource,
    verification_method: AttendanceVerificationMethod,
    credential_id: UUID | None = None,
    reader_device_id: UUID | None = None,
    idempotency_key: str | None = None,
    notes: str | None = None,
    extra_payload: dict | None = None,
) -> tuple[Attendance | None, Literal["check_in", "check_out"] | None, int | None, str | None, str | None]:
    """Core atomic attendance check-in/out rule evaluation. Caller MUST hold FOR UPDATE on `member`."""
    start, end, day_iso, local_date = gym_day_window(gym)
    if not is_membership_active(member, local_date):
        return (
            None,
            None,
            status.HTTP_403_FORBIDDEN,
            "MEMBERSHIP_INACTIVE",
            "An active membership is required to record attendance.",
        )

    records = list(
        db.scalars(
            select(Attendance)
            .where(
                Attendance.gym_id == gym.id,
                Attendance.member_id == member.id,
                Attendance.is_active.is_(True),
                Attendance.check_in_at >= start,
                Attendance.check_in_at < end,
            )
            .order_by(Attendance.check_in_at.desc())
        ).all()
    )
    active = next((r for r in records if r.check_out_at is None), None)
    now = datetime.now(UTC)

    resolved_action: Literal["check_in", "check_out"]
    if action_hint == "auto":
        resolved_action = "check_out" if active is not None else "check_in"
    elif action_hint == "check_in":
        resolved_action = "check_in"
    else:
        resolved_action = "check_out"

    if resolved_action == "check_in":
        if active is not None:
            return (
                None,
                None,
                status.HTTP_409_CONFLICT,
                "ALREADY_CHECKED_IN",
                "You are already checked in. This QR code remains active for other members.",
            )
        limit = daily_visit_limit(db, member)
        if len(records) >= limit:
            return (
                None,
                None,
                status.HTTP_409_CONFLICT,
                "DAILY_LIMIT_REACHED",
                "Your membership plan daily visit limit has been reached.",
            )
        payload = {
            "attendance_date": day_iso,
            "actor_user_id": str(actor.id),
            "verification_method": verification_method.value,
            **(extra_payload or {}),
        }
        attendance = Attendance(
            gym_id=gym.id,
            member_id=member.id,
            trainer_id=member.trainer_id,
            check_in_at=now,
            source=source.value,
            verification_method=verification_method.value,
            credential_id=credential_id,
            reader_device_id=reader_device_id,
            idempotency_key=idempotency_key,
            notes=notes or f"{_method_display_label(verification_method.value)} check-in",
            device_payload=payload,
            created_by=actor.id,
            updated_by=actor.id,
        )
        db.add(attendance)
        db.flush()
    else:
        if active is None:
            return (
                None,
                None,
                status.HTTP_409_CONFLICT,
                "NO_ACTIVE_CHECKIN",
                "No active check-in was found.",
            )
        elapsed = (now - _as_utc(active.check_in_at)).total_seconds()
        if elapsed < CHECKOUT_MIN_WAIT_SECONDS:
            remaining_min = max(1, int((CHECKOUT_MIN_WAIT_SECONDS - elapsed + 59) // 60))
            return (
                None,
                None,
                status.HTTP_409_CONFLICT,
                "CHECKOUT_TOO_EARLY",
                f"You are already checked in. Checkout becomes available 30 minutes after check-in ({remaining_min} min remaining). This QR code remains active for other members.",
            )
        active.check_out_at = now
        active.updated_by = actor.id
        existing_payload = dict(active.device_payload or {})
        existing_payload.update(
            {
                "checkout_actor_user_id": str(actor.id),
                "checkout_verification_method": verification_method.value,
                "checkout_source": source.value,
                **(extra_payload or {}),
            }
        )
        active.device_payload = existing_payload
        attendance = active
        db.flush()

    _emit_attendance_notifications(
        db,
        policy=policy,
        gym=gym,
        member=member,
        attendance=attendance,
        action=resolved_action,
        method_label=_method_display_label(verification_method.value),
    )
    return attendance, resolved_action, None, None, None


# ---------------------------------------------------------------------------
# Device Credentials (Member & Trainer)
# ---------------------------------------------------------------------------

def enroll_device_credential(
    db: Session,
    *,
    gym_id: UUID,
    actor: User,
    device_identifier: str,
    device_label: str,
    platform: str,
    os_version: str | None,
    public_key_spki_b64: str,
    key_protection_level: str,
    nfc_presentment_capable: bool,
    replace_credential_id: UUID | None = None,
    proof_nonce: str | None = None,
    proof_signature_b64: str | None = None,
    audit_ctx: RequestAuditContext | None = None,
) -> AttendanceDeviceCredential:
    get_active_gym_or_raise(db, gym_id)
    try:
        pub_key, norm_b64, pub_sha256 = parse_and_normalize_p256_spki(public_key_spki_b64)
    except ValueError as exc:
        _raise_coded(status.HTTP_422_UNPROCESSABLE_ENTITY, "INVALID_PUBLIC_KEY", str(exc))

    fp_hash = hash_device_identifier(device_identifier)
    if proof_nonce or proof_signature_b64:
        if not proof_nonce or not proof_signature_b64:
            _raise_coded(
                status.HTTP_422_UNPROCESSABLE_ENTITY,
                "INVALID_ENROLLMENT_PROOF",
                "Both proof_nonce and proof_signature_b64 are required when supplying proof of possession.",
            )
        proof_msg = build_enrollment_proof_message(
            user_id=actor.id,
            gym_id=gym_id,
            device_fingerprint_hash=fp_hash,
            proof_nonce=proof_nonce,
        )
        if not verify_p256_raw_signature(pub_key, proof_signature_b64, proof_msg):
            _raise_coded(
                status.HTTP_400_BAD_REQUEST,
                "INVALID_ENROLLMENT_PROOF",
                "Device key proof-of-possession signature verification failed.",
            )

    member = db.scalar(
        select(Member).where(
            Member.gym_id == gym_id,
            Member.user_id == actor.id,
            Member.is_active.is_(True),
        )
    )
    if actor.role == RoleName.MEMBER.value and member is None:
        _raise_coded(status.HTTP_404_NOT_FOUND, "MEMBER_NOT_FOUND", "Member profile was not found.")

    existing_same_key = db.scalar(
        select(AttendanceDeviceCredential).where(
            AttendanceDeviceCredential.gym_id == gym_id,
            AttendanceDeviceCredential.public_key_sha256 == pub_sha256,
        )
    )
    if existing_same_key is not None:
        if existing_same_key.user_id == actor.id and existing_same_key.status == CredentialStatus.ACTIVE.value:
            return existing_same_key
        _raise_coded(
            status.HTTP_409_CONFLICT,
            "DUPLICATE_PUBLIC_KEY",
            "This cryptographic key is already registered or was previously revoked. Generate a new key pair.",
        )

    now = datetime.now(UTC)
    if replace_credential_id is not None:
        old = db.scalar(
            select(AttendanceDeviceCredential)
            .where(
                AttendanceDeviceCredential.id == replace_credential_id,
                AttendanceDeviceCredential.gym_id == gym_id,
                AttendanceDeviceCredential.user_id == actor.id,
                AttendanceDeviceCredential.status == CredentialStatus.ACTIVE.value,
            )
            .with_for_update()
        )
        if old is not None:
            old.status = CredentialStatus.REPLACED.value
            old.revoked_at = now
            old.revoked_by = actor.id
            old.revocation_reason = "Replaced by new device enrollment"
            old.updated_by = actor.id

    credential = AttendanceDeviceCredential(
        gym_id=gym_id,
        user_id=actor.id,
        member_id=member.id if member is not None else None,
        device_fingerprint_hash=fp_hash,
        device_label=device_label.strip(),
        platform=platform,
        os_version=os_version.strip() if os_version else None,
        key_algorithm="ecdsa_p256_sha256",
        public_key_spki_b64=norm_b64,
        public_key_sha256=pub_sha256,
        key_protection_level=key_protection_level,
        nfc_presentment_capable=nfc_presentment_capable,
        status=CredentialStatus.ACTIVE.value,
        last_counter=0,
        enrolled_at=now,
        created_by=actor.id,
        updated_by=actor.id,
    )
    db.add(credential)
    db.flush()

    write_audit_log(
        db,
        gym_id=gym_id,
        actor=actor,
        action="attendance.credential.enrolled",
        resource_type="attendance_device_credential",
        resource_id=credential.id,
        extra_data={
            "platform": platform,
            "key_protection_level": key_protection_level,
            "nfc_presentment_capable": nfc_presentment_capable,
            "replaced_credential_id": str(replace_credential_id) if replace_credential_id else None,
        },
        audit_ctx=audit_ctx,
    )
    try:
        db.commit()
    except IntegrityError as exc:
        db.rollback()
        _raise_coded(status.HTTP_409_CONFLICT, "DUPLICATE_PUBLIC_KEY", "Credential key conflict.")
        raise exc
    db.refresh(credential)
    return credential


def list_device_credentials(
    db: Session,
    *,
    gym_id: UUID,
    actor: User,
    member_id: UUID | None = None,
    include_revoked: bool = True,
) -> list[AttendanceDeviceCredential]:
    stmt = select(AttendanceDeviceCredential).where(
        AttendanceDeviceCredential.gym_id == gym_id,
        AttendanceDeviceCredential.is_active.is_(True),
    )
    if member_id is not None and has_permission(actor, PermissionCode.CONFIGURE_GYM):
        stmt = stmt.where(AttendanceDeviceCredential.member_id == member_id)
    elif member_id is not None:
        _raise_coded(status.HTTP_403_FORBIDDEN, "ACCESS_DENIED", "Only gym admins may query another member's credentials.")
    else:
        stmt = stmt.where(AttendanceDeviceCredential.user_id == actor.id)

    if not include_revoked:
        stmt = stmt.where(AttendanceDeviceCredential.status == CredentialStatus.ACTIVE.value)
    return list(db.scalars(stmt.order_by(AttendanceDeviceCredential.enrolled_at.desc()).limit(50)).all())


def revoke_device_credential(
    db: Session,
    *,
    gym_id: UUID,
    actor: User,
    credential_id: UUID,
    reason: str | None = None,
    audit_ctx: RequestAuditContext | None = None,
) -> AttendanceDeviceCredential:
    credential = db.scalar(
        select(AttendanceDeviceCredential)
        .where(
            AttendanceDeviceCredential.id == credential_id,
            AttendanceDeviceCredential.gym_id == gym_id,
            AttendanceDeviceCredential.is_active.is_(True),
        )
        .with_for_update()
    )
    if credential is None:
        _raise_coded(status.HTTP_404_NOT_FOUND, "CREDENTIAL_NOT_FOUND", "Device credential was not found.")

    if credential.user_id != actor.id and not has_permission(actor, PermissionCode.CONFIGURE_GYM):
        _raise_coded(status.HTTP_403_FORBIDDEN, "ACCESS_DENIED", "You can only revoke your own device credentials.")

    if credential.status == CredentialStatus.REVOKED.value:
        return credential

    credential.status = CredentialStatus.REVOKED.value
    credential.revoked_at = datetime.now(UTC)
    credential.revoked_by = actor.id
    credential.revocation_reason = (reason or "Revoked by user").strip()[:240]
    credential.updated_by = actor.id

    write_audit_log(
        db,
        gym_id=gym_id,
        actor=actor,
        action="attendance.credential.revoked",
        resource_type="attendance_device_credential",
        resource_id=credential.id,
        extra_data={"owner_user_id": str(credential.user_id), "reason": credential.revocation_reason},
        audit_ctx=audit_ctx,
    )
    db.commit()
    db.refresh(credential)
    return credential


# ---------------------------------------------------------------------------
# Reader Devices (Owner / Receptionist / Authorized Staff)
# ---------------------------------------------------------------------------

def register_reader_device(
    db: Session,
    *,
    gym_id: UUID,
    actor: User,
    device_identifier: str,
    device_label: str,
    platform: str,
    supports_nfc_reader: bool,
    supports_qr_scanner: bool,
    audit_ctx: RequestAuditContext | None = None,
) -> AttendanceReaderDevice:
    if not (has_permission(actor, PermissionCode.MANAGE_ATTENDANCE) or has_permission(actor, PermissionCode.SCAN_ATTENDANCE)):
        _raise_coded(status.HTTP_403_FORBIDDEN, "ACCESS_DENIED", "Attendance staff access is required.")

    dev_hash = hash_device_identifier(device_identifier)
    now = datetime.now(UTC)
    can_auto_authorize = has_permission(actor, PermissionCode.CONFIGURE_GYM)

    existing = db.scalar(
        select(AttendanceReaderDevice)
        .where(
            AttendanceReaderDevice.gym_id == gym_id,
            AttendanceReaderDevice.device_identifier_hash == dev_hash,
        )
        .with_for_update()
    )
    if existing is not None:
        if existing.status == ReaderDeviceStatus.REVOKED.value and not can_auto_authorize:
            _raise_coded(
                status.HTTP_403_FORBIDDEN,
                "READER_REVOKED",
                "This reader device was revoked. Ask the gym owner to re-authorize it.",
            )
        existing.device_label = device_label.strip()
        existing.platform = platform
        existing.supports_nfc_reader = supports_nfc_reader
        existing.supports_qr_scanner = supports_qr_scanner
        existing.assigned_user_id = actor.id
        existing.last_seen_at = now
        existing.is_active = True
        if can_auto_authorize and existing.status != ReaderDeviceStatus.ACTIVE.value:
            existing.status = ReaderDeviceStatus.ACTIVE.value
            existing.authorized_at = now
            existing.authorized_by_user_id = actor.id
            existing.revoked_at = None
            existing.revoked_by = None
            existing.revocation_reason = None
        existing.updated_by = actor.id
        db.commit()
        db.refresh(existing)
        return existing

    reader = AttendanceReaderDevice(
        gym_id=gym_id,
        authorized_by_user_id=actor.id if can_auto_authorize else None,
        assigned_user_id=actor.id,
        device_identifier_hash=dev_hash,
        device_label=device_label.strip(),
        platform=platform,
        supports_nfc_reader=supports_nfc_reader,
        supports_qr_scanner=supports_qr_scanner,
        status=ReaderDeviceStatus.ACTIVE.value if can_auto_authorize else ReaderDeviceStatus.PENDING.value,
        authorized_at=now if can_auto_authorize else None,
        last_seen_at=now,
        created_by=actor.id,
        updated_by=actor.id,
    )
    db.add(reader)
    db.flush()

    write_audit_log(
        db,
        gym_id=gym_id,
        actor=actor,
        action="attendance.reader.registered",
        resource_type="attendance_reader_device",
        resource_id=reader.id,
        extra_data={"platform": platform, "status": reader.status, "supports_nfc_reader": supports_nfc_reader},
        audit_ctx=audit_ctx,
    )
    db.commit()
    db.refresh(reader)
    return reader


def list_reader_devices(db: Session, *, gym_id: UUID, actor: User) -> list[AttendanceReaderDevice]:
    if not (has_permission(actor, PermissionCode.MANAGE_ATTENDANCE) or has_permission(actor, PermissionCode.CONFIGURE_GYM)):
        _raise_coded(status.HTTP_403_FORBIDDEN, "ACCESS_DENIED", "Attendance staff access is required.")
    return list(
        db.scalars(
            select(AttendanceReaderDevice)
            .where(AttendanceReaderDevice.gym_id == gym_id, AttendanceReaderDevice.is_active.is_(True))
            .order_by(AttendanceReaderDevice.created_at.desc())
            .limit(100)
        ).all()
    )


def set_reader_device_status(
    db: Session,
    *,
    gym_id: UUID,
    actor: User,
    reader_id: UUID,
    authorize: bool,
    reason: str | None = None,
    audit_ctx: RequestAuditContext | None = None,
) -> AttendanceReaderDevice:
    if not has_permission(actor, PermissionCode.CONFIGURE_GYM):
        _raise_coded(status.HTTP_403_FORBIDDEN, "ACCESS_DENIED", "Gym configuration permission is required.")

    reader = db.scalar(
        select(AttendanceReaderDevice)
        .where(
            AttendanceReaderDevice.id == reader_id,
            AttendanceReaderDevice.gym_id == gym_id,
            AttendanceReaderDevice.is_active.is_(True),
        )
        .with_for_update()
    )
    if reader is None:
        _raise_coded(status.HTTP_404_NOT_FOUND, "READER_NOT_FOUND", "Reader device was not found.")

    now = datetime.now(UTC)
    if authorize:
        reader.status = ReaderDeviceStatus.ACTIVE.value
        reader.authorized_at = now
        reader.authorized_by_user_id = actor.id
        reader.revoked_at = None
        reader.revoked_by = None
        reader.revocation_reason = None
        action_name = "attendance.reader.authorized"
    else:
        reader.status = ReaderDeviceStatus.REVOKED.value
        reader.revoked_at = now
        reader.revoked_by = actor.id
        reader.revocation_reason = (reason or "Revoked by gym administrator").strip()[:240]
        action_name = "attendance.reader.revoked"
    reader.updated_by = actor.id

    write_audit_log(
        db,
        gym_id=gym_id,
        actor=actor,
        action=action_name,
        resource_type="attendance_reader_device",
        resource_id=reader.id,
        extra_data={"reason": reader.revocation_reason},
        audit_ctx=audit_ctx,
    )
    db.commit()
    db.refresh(reader)
    return reader


# ---------------------------------------------------------------------------
# NFC Challenge-Response (ISO 7816-4 APDU v1)
# ---------------------------------------------------------------------------

def issue_nfc_challenge(
    db: Session,
    *,
    gym_id: UUID,
    actor: User,
    action_hint: str = "auto",
    reader_device_id: UUID | None = None,
    device_identifier: str | None = None,
    session_id: UUID | None = None,
    audit_ctx: RequestAuditContext | None = None,
) -> AttendanceChallenge:
    _require_scanner_permission(actor)
    gym = get_active_gym_or_raise(db, gym_id)
    policy = get_gym_attendance_policy(gym)
    if not policy.nfc_enabled:
        _raise_coded(status.HTTP_403_FORBIDDEN, "NFC_DISABLED_BY_POLICY", "NFC attendance is disabled for this gym.")

    reader, err_code, err_msg = _resolve_reader_device(
        db,
        gym_id=gym_id,
        policy=policy,
        reader_device_id=reader_device_id,
        device_identifier=device_identifier,
        actor=actor,
        audit_ctx=audit_ctx,
    )
    if err_code:
        _record_rejection_and_raise(
            db,
            gym_id=gym_id,
            method=AttendanceVerificationMethod.NFC_HCE_APDU.value,
            status_code=status.HTTP_403_FORBIDDEN,
            failure_code=err_code,
            detail=err_msg or "Reader device error.",
            actor_user_id=actor.id,
            reader_device_id=reader.id if reader else reader_device_id,
            audit_ctx=audit_ctx,
        )

    resolved_session = session_id or uuid4()
    _, nonce_b64, nonce_sha256 = generate_nfc_nonce()
    ctx_hash8 = compute_reader_context_hash8(gym_id, reader.id if reader else None, resolved_session)
    now = datetime.now(UTC)
    expires_at = (now + timedelta(seconds=policy.nfc_challenge_ttl_seconds)).replace(microsecond=0)

    challenge = AttendanceChallenge(
        gym_id=gym_id,
        reader_user_id=actor.id,
        reader_device_id=reader.id if reader else None,
        session_id=resolved_session,
        protocol_version=PROTOCOL_VERSION_V1,
        action_hint=action_hint if action_hint in ACTION_CODES else "auto",
        nonce_b64=nonce_b64,
        nonce_sha256=nonce_sha256,
        reader_context_hash_hex=ctx_hash8.hex(),
        status=ChallengeStatus.PENDING.value,
        expires_at=expires_at,
        created_by=actor.id,
        updated_by=actor.id,
    )
    db.add(challenge)
    db.commit()
    db.refresh(challenge)
    return challenge


def verify_nfc_challenge(
    db: Session,
    *,
    gym_id: UUID,
    actor: User,
    challenge_id: UUID,
    credential_id: UUID,
    protocol_version: int,
    action_code: int,
    counter: int,
    signature_raw_b64: str,
    reader_device_id: UUID | None = None,
    device_identifier: str | None = None,
    rf_exchange_ms: int | None = None,
    audit_ctx: RequestAuditContext | None = None,
) -> tuple[Attendance, Literal["check_in", "check_out"], bool]:
    """Verify an ISO 7816-4 signed NFC challenge atomically and record attendance."""
    _require_scanner_permission(actor)
    gym = get_active_gym_or_raise(db, gym_id)
    policy = get_gym_attendance_policy(gym)
    idem_key = _normalize_idempotency_key(audit_ctx.idempotency_key if audit_ctx else None)
    method = AttendanceVerificationMethod.NFC_HCE_APDU.value

    if idem_key:
        prev_chal = db.scalar(
            select(AttendanceChallenge).where(
                AttendanceChallenge.gym_id == gym_id,
                AttendanceChallenge.idempotency_key == idem_key,
                AttendanceChallenge.attendance_id.is_not(None),
            )
        )
        if prev_chal and prev_chal.attendance_id:
            prev_att = db.get(Attendance, prev_chal.attendance_id)
            if prev_att is not None and prev_att.gym_id == gym_id:
                action_out: Literal["check_in", "check_out"] = "check_out" if prev_att.check_out_at else "check_in"
                db.add(
                    AttendanceVerificationAttempt(
                        gym_id=gym_id,
                        method=method,
                        outcome="idempotent_replay",
                        actor_user_id=actor.id,
                        member_id=prev_att.member_id,
                        credential_id=prev_chal.consumed_credential_id,
                        reader_device_id=prev_chal.reader_device_id,
                        challenge_id=prev_chal.id,
                        attendance_id=prev_att.id,
                        rf_exchange_ms=rf_exchange_ms,
                        request_id=audit_ctx.request_id if audit_ctx else None,
                        client_ip_hash=hash_client_ip(audit_ctx.client_ip if audit_ctx else None),
                        created_by=actor.id,
                        updated_by=actor.id,
                    )
                )
                db.commit()
                return prev_att, action_out, True

    if not policy.nfc_enabled:
        _record_rejection_and_raise(
            db,
            gym_id=gym_id,
            method=method,
            status_code=status.HTTP_403_FORBIDDEN,
            failure_code="NFC_DISABLED_BY_POLICY",
            detail="NFC attendance is disabled for this gym.",
            actor_user_id=actor.id,
            audit_ctx=audit_ctx,
        )

    if protocol_version != PROTOCOL_VERSION_V1:
        _record_rejection_and_raise(
            db,
            gym_id=gym_id,
            method=method,
            status_code=status.HTTP_400_BAD_REQUEST,
            failure_code="PROTOCOL_VERSION_UNSUPPORTED",
            detail="Unsupported NFC attendance protocol version.",
            actor_user_id=actor.id,
            challenge_id=challenge_id,
            audit_ctx=audit_ctx,
        )

    reader, r_code, r_msg = _resolve_reader_device(
        db,
        gym_id=gym_id,
        policy=policy,
        reader_device_id=reader_device_id,
        device_identifier=device_identifier,
        actor=actor,
        audit_ctx=audit_ctx,
    )
    if r_code:
        _record_rejection_and_raise(
            db,
            gym_id=gym_id,
            method=method,
            status_code=status.HTTP_403_FORBIDDEN,
            failure_code=r_code,
            detail=r_msg or "Reader device error.",
            actor_user_id=actor.id,
            reader_device_id=reader.id if reader else reader_device_id,
            challenge_id=challenge_id,
            rf_exchange_ms=rf_exchange_ms,
            audit_ctx=audit_ctx,
        )

    challenge = db.scalar(
        select(AttendanceChallenge).where(AttendanceChallenge.id == challenge_id).with_for_update()
    )
    if challenge is None:
        _record_rejection_and_raise(
            db,
            gym_id=gym_id,
            method=method,
            status_code=status.HTTP_404_NOT_FOUND,
            failure_code="CHALLENGE_NOT_FOUND",
            detail="NFC challenge was not found.",
            actor_user_id=actor.id,
            reader_device_id=reader.id if reader else None,
            rf_exchange_ms=rf_exchange_ms,
            audit_ctx=audit_ctx,
        )
    if challenge.gym_id != gym_id:
        _record_rejection_and_raise(
            db,
            gym_id=gym_id,
            method=method,
            status_code=status.HTTP_403_FORBIDDEN,
            failure_code="WRONG_GYM",
            detail="This challenge belongs to another gym.",
            actor_user_id=actor.id,
            reader_device_id=reader.id if reader else None,
            rf_exchange_ms=rf_exchange_ms,
            audit_ctx=audit_ctx,
        )
    if challenge.reader_user_id != actor.id:
        _record_rejection_and_raise(
            db,
            gym_id=gym_id,
            method=method,
            status_code=status.HTTP_403_FORBIDDEN,
            failure_code="CHALLENGE_READER_MISMATCH",
            detail="Challenge was issued for a different reader session.",
            actor_user_id=actor.id,
            challenge_id=challenge.id,
            rf_exchange_ms=rf_exchange_ms,
            audit_ctx=audit_ctx,
        )
    if challenge.reader_device_id is not None and reader is not None and challenge.reader_device_id != reader.id:
        _record_rejection_and_raise(
            db,
            gym_id=gym_id,
            method=method,
            status_code=status.HTTP_403_FORBIDDEN,
            failure_code="CHALLENGE_READER_MISMATCH",
            detail="Challenge was issued for a different reader device.",
            actor_user_id=actor.id,
            reader_device_id=reader.id,
            challenge_id=challenge.id,
            rf_exchange_ms=rf_exchange_ms,
            audit_ctx=audit_ctx,
        )
    if challenge.status != ChallengeStatus.PENDING.value:
        _record_rejection_and_raise(
            db,
            gym_id=gym_id,
            method=method,
            status_code=status.HTTP_409_CONFLICT,
            failure_code="CHALLENGE_REPLAYED",
            detail="This NFC challenge has already been used or cancelled.",
            actor_user_id=actor.id,
            challenge_id=challenge.id,
            rf_exchange_ms=rf_exchange_ms,
            audit_ctx=audit_ctx,
        )

    now = datetime.now(UTC)
    if _as_utc(challenge.expires_at) <= now:
        challenge.status = ChallengeStatus.EXPIRED.value
        challenge.updated_by = actor.id
        _record_rejection_and_raise(
            db,
            gym_id=gym_id,
            method=method,
            status_code=status.HTTP_410_GONE,
            failure_code="CHALLENGE_EXPIRED",
            detail="NFC challenge expired. Tap again to verify with a fresh challenge.",
            actor_user_id=actor.id,
            challenge_id=challenge.id,
            rf_exchange_ms=rf_exchange_ms,
            audit_ctx=audit_ctx,
        )

    expected_action_code = ACTION_CODES.get(challenge.action_hint, 0)
    if action_code != expected_action_code:
        _record_rejection_and_raise(
            db,
            gym_id=gym_id,
            method=method,
            status_code=status.HTTP_400_BAD_REQUEST,
            failure_code="ACTION_MISMATCH",
            detail="Signed action code does not match the issued challenge.",
            actor_user_id=actor.id,
            challenge_id=challenge.id,
            rf_exchange_ms=rf_exchange_ms,
            audit_ctx=audit_ctx,
        )

    credential = db.scalar(
        select(AttendanceDeviceCredential)
        .where(AttendanceDeviceCredential.id == credential_id)
        .with_for_update()
    )
    if credential is None:
        _record_rejection_and_raise(
            db,
            gym_id=gym_id,
            method=method,
            status_code=status.HTTP_404_NOT_FOUND,
            failure_code="CREDENTIAL_NOT_FOUND",
            detail="Unrecognized member NFC credential.",
            actor_user_id=actor.id,
            challenge_id=challenge.id,
            rf_exchange_ms=rf_exchange_ms,
            audit_ctx=audit_ctx,
        )
    if credential.gym_id != gym_id:
        _record_rejection_and_raise(
            db,
            gym_id=gym_id,
            method=method,
            status_code=status.HTTP_403_FORBIDDEN,
            failure_code="WRONG_GYM",
            detail="This member pass belongs to another gym.",
            actor_user_id=actor.id,
            challenge_id=challenge.id,
            rf_exchange_ms=rf_exchange_ms,
            audit_ctx=audit_ctx,
        )
    if not credential.is_active or credential.status != CredentialStatus.ACTIVE.value:
        _record_rejection_and_raise(
            db,
            gym_id=gym_id,
            method=method,
            status_code=status.HTTP_403_FORBIDDEN,
            failure_code="CREDENTIAL_REVOKED",
            detail="This NFC device credential has been revoked. Please re-enroll or use dynamic QR.",
            actor_user_id=actor.id,
            member_id=credential.member_id,
            credential_id=credential.id,
            challenge_id=challenge.id,
            rf_exchange_ms=rf_exchange_ms,
            audit_ctx=audit_ctx,
        )
    if counter <= credential.last_counter:
        _record_rejection_and_raise(
            db,
            gym_id=gym_id,
            method=method,
            status_code=status.HTTP_409_CONFLICT,
            failure_code="COUNTER_ANOMALY",
            detail="Credential counter did not advance. Re-enroll the device or use dynamic QR.",
            actor_user_id=actor.id,
            member_id=credential.member_id,
            credential_id=credential.id,
            challenge_id=challenge.id,
            rf_exchange_ms=rf_exchange_ms,
            audit_ctx=audit_ctx,
            details={"received_counter": counter, "last_counter": credential.last_counter},
        )

    nonce_bytes = base64.b64decode(challenge.nonce_b64)
    expires_epoch = int(_as_utc(challenge.expires_at).timestamp())
    transcript = build_nfc_transcript_v1(
        version=protocol_version,
        credential_id=credential.id,
        challenge_id=challenge.id,
        nonce_bytes=nonce_bytes,
        expires_at_epoch_sec=expires_epoch,
        reader_context_hash8=bytes.fromhex(challenge.reader_context_hash_hex),
        action_code=action_code,
        counter=counter,
    )
    pub_key, _, _ = parse_and_normalize_p256_spki(credential.public_key_spki_b64)
    if not verify_p256_raw_signature(pub_key, signature_raw_b64, transcript):
        _record_rejection_and_raise(
            db,
            gym_id=gym_id,
            method=method,
            status_code=status.HTTP_401_UNAUTHORIZED,
            failure_code="INVALID_SIGNATURE",
            detail="Cryptographic NFC credential signature verification failed.",
            actor_user_id=actor.id,
            member_id=credential.member_id,
            credential_id=credential.id,
            challenge_id=challenge.id,
            rf_exchange_ms=rf_exchange_ms,
            audit_ctx=audit_ctx,
        )

    if credential.member_id is None:
        _record_rejection_and_raise(
            db,
            gym_id=gym_id,
            method=method,
            status_code=status.HTTP_409_CONFLICT,
            failure_code="NO_MEMBER_PROFILE",
            detail="This device credential is not linked to a gym member profile.",
            actor_user_id=actor.id,
            credential_id=credential.id,
            challenge_id=challenge.id,
            rf_exchange_ms=rf_exchange_ms,
            audit_ctx=audit_ctx,
        )

    member = db.scalar(
        select(Member)
        .where(Member.id == credential.member_id, Member.gym_id == gym_id, Member.is_active.is_(True))
        .with_for_update()
    )
    if member is None:
        _record_rejection_and_raise(
            db,
            gym_id=gym_id,
            method=method,
            status_code=status.HTTP_404_NOT_FOUND,
            failure_code="MEMBER_NOT_FOUND",
            detail="Member profile was not found.",
            actor_user_id=actor.id,
            credential_id=credential.id,
            challenge_id=challenge.id,
            rf_exchange_ms=rf_exchange_ms,
            audit_ctx=audit_ctx,
        )

    if not _check_trainer_member_scope(db, actor, member):
        _record_rejection_and_raise(
            db,
            gym_id=gym_id,
            method=method,
            status_code=status.HTTP_403_FORBIDDEN,
            failure_code="TRAINER_SCOPE_DENIED",
            detail="Trainers may only scan attendance for their assigned members.",
            actor_user_id=actor.id,
            member_id=member.id,
            credential_id=credential.id,
            challenge_id=challenge.id,
            rf_exchange_ms=rf_exchange_ms,
            audit_ctx=audit_ctx,
        )

    # Consume the valid challenge & advance counter so it can never be replayed even if policy denies entry.
    challenge.status = ChallengeStatus.CONSUMED.value
    challenge.consumed_at = now
    challenge.consumed_credential_id = credential.id
    challenge.updated_by = actor.id
    credential.last_counter = counter
    credential.last_used_at = now
    credential.updated_by = actor.id

    attendance, resolved_action, err_status, err_code, err_detail = _apply_attendance_mutation_locked(
        db,
        gym=gym,
        member=member,
        actor=actor,
        policy=policy,
        action_hint=challenge.action_hint,
        source=AttendanceSource.NFC,
        verification_method=AttendanceVerificationMethod.NFC_HCE_APDU,
        credential_id=credential.id,
        reader_device_id=reader.id if reader else challenge.reader_device_id,
        idempotency_key=idem_key,
        extra_payload={
            "challenge_id": str(challenge.id),
            "credential_id": str(credential.id),
            "key_protection_level": credential.key_protection_level,
            "counter": counter,
            "rf_exchange_ms": rf_exchange_ms,
        },
    )
    if err_code or attendance is None or resolved_action is None:
        _record_rejection_and_raise(
            db,
            gym_id=gym_id,
            method=method,
            status_code=err_status or status.HTTP_409_CONFLICT,
            failure_code=err_code or "VERIFICATION_FAILED",
            detail=err_detail or "Attendance could not be recorded.",
            actor_user_id=actor.id,
            member_id=member.id,
            credential_id=credential.id,
            reader_device_id=reader.id if reader else challenge.reader_device_id,
            challenge_id=challenge.id,
            rf_exchange_ms=rf_exchange_ms,
            audit_ctx=audit_ctx,
        )

    challenge.attendance_id = attendance.id
    if idem_key:
        challenge.idempotency_key = idem_key

    db.add(
        AttendanceVerificationAttempt(
            gym_id=gym_id,
            method=method,
            outcome="success",
            actor_user_id=actor.id,
            member_id=member.id,
            credential_id=credential.id,
            reader_device_id=reader.id if reader else challenge.reader_device_id,
            challenge_id=challenge.id,
            attendance_id=attendance.id,
            rf_exchange_ms=rf_exchange_ms,
            request_id=audit_ctx.request_id if audit_ctx else None,
            client_ip_hash=hash_client_ip(audit_ctx.client_ip if audit_ctx else None),
            details={
                "action": resolved_action,
                "key_protection_level": credential.key_protection_level,
                "relay_latency_flag": bool(rf_exchange_ms is not None and rf_exchange_ms > 1200),
            },
            created_by=actor.id,
            updated_by=actor.id,
        )
    )
    db.commit()
    db.refresh(attendance)
    return attendance, resolved_action, False


# ---------------------------------------------------------------------------
# Opaque Single-Use QR (Mode A: member_pass, Mode B: gym_session)
# ---------------------------------------------------------------------------

def issue_opaque_qr_token(
    db: Session,
    *,
    gym_id: UUID,
    actor: User,
    mode: QrTokenMode,
    action_hint: str = "auto",
    reader_device_id: UUID | None = None,
    device_identifier: str | None = None,
    audit_ctx: RequestAuditContext | None = None,
) -> tuple[str, AttendanceQrToken, int]:
    """Issue a short-lived opaque QR token storing ONLY its HMAC-SHA256 digest."""
    gym = get_active_gym_or_raise(db, gym_id)
    policy = get_gym_attendance_policy(gym)
    if not policy.qr_enabled:
        _raise_coded(status.HTTP_403_FORBIDDEN, "QR_DISABLED_BY_POLICY", "QR attendance is disabled for this gym.")

    member_id: UUID | None = None
    resolved_reader_id: UUID | None = None
    now = datetime.now(UTC)

    if mode == QrTokenMode.MEMBER_PASS:
        if actor.role != RoleName.MEMBER.value:
            _raise_coded(status.HTTP_403_FORBIDDEN, "MEMBER_ONLY", "Only gym members can issue a member QR pass.")
        member = db.scalar(
            select(Member).where(Member.gym_id == gym_id, Member.user_id == actor.id, Member.is_active.is_(True))
        )
        if member is None:
            _raise_coded(status.HTTP_404_NOT_FOUND, "MEMBER_NOT_FOUND", "Member profile was not found.")
        _, _, _, local_date = gym_day_window(gym)
        if not is_membership_active(member, local_date):
            _raise_coded(status.HTTP_403_FORBIDDEN, "MEMBERSHIP_INACTIVE", "An active membership is required.")
        member_id = member.id

        # Revoke member's previous active unredeemed pass tokens so only the newest QR is live.
        prior_tokens = db.scalars(
            select(AttendanceQrToken).where(
                AttendanceQrToken.gym_id == gym_id,
                AttendanceQrToken.member_id == member.id,
                AttendanceQrToken.mode == QrTokenMode.MEMBER_PASS.value,
                AttendanceQrToken.status == QrTokenStatus.ACTIVE.value,
            )
        ).all()
        for prev in prior_tokens:
            prev.status = QrTokenStatus.REVOKED.value
            prev.updated_by = actor.id
    else:
        _require_scanner_permission(actor)
        reader, r_code, r_msg = _resolve_reader_device(
            db,
            gym_id=gym_id,
            policy=policy,
            reader_device_id=reader_device_id,
            device_identifier=device_identifier,
            actor=actor,
            audit_ctx=audit_ctx,
        )
        if r_code:
            _record_rejection_and_raise(
                db,
                gym_id=gym_id,
                method=AttendanceVerificationMethod.QR_GYM_SESSION.value,
                status_code=status.HTTP_403_FORBIDDEN,
                failure_code=r_code,
                detail=r_msg or "Reader device error.",
                actor_user_id=actor.id,
                reader_device_id=reader.id if reader else reader_device_id,
                audit_ctx=audit_ctx,
            )
        resolved_reader_id = reader.id if reader else None

    raw_token = generate_opaque_qr_token()
    token_hash = hash_qr_token(raw_token, _qr_secret_material())
    ttl = policy.qr_ttl_seconds
    expires_at = now + timedelta(seconds=ttl)

    row = AttendanceQrToken(
        gym_id=gym_id,
        mode=mode.value,
        action_hint=action_hint if action_hint in ACTION_CODES else "auto",
        token_hash=token_hash,
        issued_by_user_id=actor.id,
        member_id=member_id,
        reader_device_id=resolved_reader_id,
        status=QrTokenStatus.ACTIVE.value,
        expires_at=expires_at,
        created_by=actor.id,
        updated_by=actor.id,
    )
    db.add(row)
    db.commit()
    db.refresh(row)
    return raw_token, row, ttl


def redeem_opaque_qr_token(
    db: Session,
    *,
    gym_id: UUID,
    actor: User,
    raw_token: str,
    reader_device_id: UUID | None = None,
    device_identifier: str | None = None,
    audit_ctx: RequestAuditContext | None = None,
) -> tuple[Attendance, Literal["check_in", "check_out"], str, bool]:
    """Redeem a single-use opaque QR token (Mode A or Mode B) atomically."""
    cleaned = raw_token.strip()
    gym = get_active_gym_or_raise(db, gym_id)
    policy = get_gym_attendance_policy(gym)
    idem_key = _normalize_idempotency_key(audit_ctx.idempotency_key if audit_ctx else None)

    if idem_key:
        prev_qr = db.scalar(
            select(AttendanceQrToken).where(
                AttendanceQrToken.gym_id == gym_id,
                AttendanceQrToken.idempotency_key == idem_key,
                AttendanceQrToken.attendance_id.is_not(None),
            )
        )
        if prev_qr and prev_qr.attendance_id:
            prev_att = db.get(Attendance, prev_qr.attendance_id)
            if prev_att is not None and prev_att.gym_id == gym_id:
                action_out: Literal["check_in", "check_out"] = "check_out" if prev_att.check_out_at else "check_in"
                method_out = (
                    AttendanceVerificationMethod.QR_MEMBER_PASS.value
                    if prev_qr.mode == QrTokenMode.MEMBER_PASS.value
                    else AttendanceVerificationMethod.QR_GYM_SESSION.value
                )
                db.add(
                    AttendanceVerificationAttempt(
                        gym_id=gym_id,
                        method=method_out,
                        outcome="idempotent_replay",
                        actor_user_id=actor.id,
                        member_id=prev_att.member_id,
                        reader_device_id=prev_qr.reader_device_id,
                        qr_token_id=prev_qr.id,
                        attendance_id=prev_att.id,
                        request_id=audit_ctx.request_id if audit_ctx else None,
                        client_ip_hash=hash_client_ip(audit_ctx.client_ip if audit_ctx else None),
                        created_by=actor.id,
                        updated_by=actor.id,
                    )
                )
                db.commit()
                return prev_att, action_out, prev_qr.mode, True

    if not policy.qr_enabled:
        _record_rejection_and_raise(
            db,
            gym_id=gym_id,
            method=AttendanceVerificationMethod.QR_MEMBER_PASS.value,
            status_code=status.HTTP_403_FORBIDDEN,
            failure_code="QR_DISABLED_BY_POLICY",
            detail="QR attendance is disabled for this gym.",
            actor_user_id=actor.id,
            audit_ctx=audit_ctx,
        )

    if not is_opaque_qr_token(cleaned):
        _record_rejection_and_raise(
            db,
            gym_id=gym_id,
            method=AttendanceVerificationMethod.QR_MEMBER_PASS.value,
            status_code=status.HTTP_400_BAD_REQUEST,
            failure_code="QR_INVALID",
            detail="Unrecognized attendance QR format.",
            actor_user_id=actor.id,
            audit_ctx=audit_ctx,
        )

    token_hash = hash_qr_token(cleaned, _qr_secret_material())
    qr_row = db.scalar(
        select(AttendanceQrToken).where(AttendanceQrToken.token_hash == token_hash).with_for_update()
    )
    if qr_row is None:
        _record_rejection_and_raise(
            db,
            gym_id=gym_id,
            method=AttendanceVerificationMethod.QR_MEMBER_PASS.value,
            status_code=status.HTTP_404_NOT_FOUND,
            failure_code="QR_INVALID",
            detail="This attendance QR code is invalid or expired.",
            actor_user_id=actor.id,
            audit_ctx=audit_ctx,
        )

    method_enum = (
        AttendanceVerificationMethod.QR_MEMBER_PASS
        if qr_row.mode == QrTokenMode.MEMBER_PASS.value
        else AttendanceVerificationMethod.QR_GYM_SESSION
    )
    if qr_row.gym_id != gym_id:
        _record_rejection_and_raise(
            db,
            gym_id=gym_id,
            method=method_enum.value,
            status_code=status.HTTP_403_FORBIDDEN,
            failure_code="WRONG_GYM",
            detail="This QR code belongs to another gym.",
            actor_user_id=actor.id,
            audit_ctx=audit_ctx,
        )

    if qr_row.status == QrTokenStatus.REDEEMED.value:
        _record_rejection_and_raise(
            db,
            gym_id=gym_id,
            method=method_enum.value,
            status_code=status.HTTP_409_CONFLICT,
            failure_code="QR_ALREADY_USED",
            detail="This QR code has already been redeemed. Generate a fresh QR code.",
            actor_user_id=actor.id,
            member_id=qr_row.member_id,
            qr_token_id=qr_row.id,
            audit_ctx=audit_ctx,
        )
    if qr_row.status == QrTokenStatus.REVOKED.value:
        _record_rejection_and_raise(
            db,
            gym_id=gym_id,
            method=method_enum.value,
            status_code=status.HTTP_410_GONE,
            failure_code="QR_SUPERSEDED",
            detail="This QR code was replaced by a newer code.",
            actor_user_id=actor.id,
            member_id=qr_row.member_id,
            qr_token_id=qr_row.id,
            audit_ctx=audit_ctx,
        )

    now = datetime.now(UTC)
    if qr_row.status != QrTokenStatus.ACTIVE.value or _as_utc(qr_row.expires_at) <= now:
        qr_row.status = QrTokenStatus.EXPIRED.value
        qr_row.updated_by = actor.id
        _record_rejection_and_raise(
            db,
            gym_id=gym_id,
            method=method_enum.value,
            status_code=status.HTTP_410_GONE,
            failure_code="QR_EXPIRED",
            detail="This QR code has expired. Refresh and scan again.",
            actor_user_id=actor.id,
            member_id=qr_row.member_id,
            qr_token_id=qr_row.id,
            audit_ctx=audit_ctx,
        )

    resolved_reader_id: UUID | None = qr_row.reader_device_id
    if qr_row.mode == QrTokenMode.MEMBER_PASS.value:
        # Mode A: staff scans member's dynamic QR
        if not can_user_scan_members(actor):
            _record_rejection_and_raise(
                db,
                gym_id=gym_id,
                method=method_enum.value,
                status_code=status.HTTP_403_FORBIDDEN,
                failure_code="SCAN_PERMISSION_REQUIRED",
                detail="Attendance scanning permission (scan_attendance) is required.",
                actor_user_id=actor.id,
                member_id=qr_row.member_id,
                qr_token_id=qr_row.id,
                audit_ctx=audit_ctx,
            )
        reader, r_code, r_msg = _resolve_reader_device(
            db,
            gym_id=gym_id,
            policy=policy,
            reader_device_id=reader_device_id,
            device_identifier=device_identifier,
            actor=actor,
            audit_ctx=audit_ctx,
        )
        if r_code:
            _record_rejection_and_raise(
                db,
                gym_id=gym_id,
                method=method_enum.value,
                status_code=status.HTTP_403_FORBIDDEN,
                failure_code=r_code,
                detail=r_msg or "Reader device error.",
                actor_user_id=actor.id,
                member_id=qr_row.member_id,
                reader_device_id=reader.id if reader else reader_device_id,
                qr_token_id=qr_row.id,
                audit_ctx=audit_ctx,
            )
        resolved_reader_id = reader.id if reader else None
        member = db.scalar(
            select(Member)
            .where(Member.id == qr_row.member_id, Member.gym_id == gym_id, Member.is_active.is_(True))
            .with_for_update()
        )
        if member is None:
            _record_rejection_and_raise(
                db,
                gym_id=gym_id,
                method=method_enum.value,
                status_code=status.HTTP_404_NOT_FOUND,
                failure_code="MEMBER_NOT_FOUND",
                detail="Member profile was not found.",
                actor_user_id=actor.id,
                qr_token_id=qr_row.id,
                audit_ctx=audit_ctx,
            )
        if not _check_trainer_member_scope(db, actor, member):
            _record_rejection_and_raise(
                db,
                gym_id=gym_id,
                method=method_enum.value,
                status_code=status.HTTP_403_FORBIDDEN,
                failure_code="TRAINER_SCOPE_DENIED",
                detail="Trainers may only scan attendance for their assigned members.",
                actor_user_id=actor.id,
                member_id=member.id,
                qr_token_id=qr_row.id,
                audit_ctx=audit_ctx,
            )
    else:
        # Mode B: member scans gym's rotating temporary session QR
        if actor.role != RoleName.MEMBER.value:
            _record_rejection_and_raise(
                db,
                gym_id=gym_id,
                method=method_enum.value,
                status_code=status.HTTP_403_FORBIDDEN,
                failure_code="MEMBER_ONLY",
                detail="Only members can redeem a gym session QR code.",
                actor_user_id=actor.id,
                qr_token_id=qr_row.id,
                audit_ctx=audit_ctx,
            )
        member = db.scalar(
            select(Member)
            .where(Member.user_id == actor.id, Member.gym_id == gym_id, Member.is_active.is_(True))
            .with_for_update()
        )
        if member is None:
            _record_rejection_and_raise(
                db,
                gym_id=gym_id,
                method=method_enum.value,
                status_code=status.HTTP_404_NOT_FOUND,
                failure_code="MEMBER_NOT_FOUND",
                detail="Member profile was not found.",
                actor_user_id=actor.id,
                qr_token_id=qr_row.id,
                audit_ctx=audit_ctx,
            )

    attendance, resolved_action, err_status, err_code, err_detail = _apply_attendance_mutation_locked(
        db,
        gym=gym,
        member=member,
        actor=actor,
        policy=policy,
        action_hint=qr_row.action_hint,
        source=AttendanceSource.QR_CODE,
        verification_method=method_enum,
        reader_device_id=resolved_reader_id,
        idempotency_key=idem_key,
        extra_payload={"qr_token_id": str(qr_row.id), "qr_mode": qr_row.mode},
    )
    if err_code or attendance is None or resolved_action is None:
        _record_rejection_and_raise(
            db,
            gym_id=gym_id,
            method=method_enum.value,
            status_code=err_status or status.HTTP_409_CONFLICT,
            failure_code=err_code or "VERIFICATION_FAILED",
            detail=err_detail or "Attendance could not be recorded.",
            actor_user_id=actor.id,
            member_id=member.id,
            reader_device_id=resolved_reader_id,
            qr_token_id=qr_row.id,
            audit_ctx=audit_ctx,
        )

    qr_row.status = QrTokenStatus.REDEEMED.value
    qr_row.redeemed_at = now
    qr_row.redeemed_by_user_id = actor.id
    qr_row.attendance_id = attendance.id
    qr_row.updated_by = actor.id
    if idem_key:
        qr_row.idempotency_key = idem_key

    db.add(
        AttendanceVerificationAttempt(
            gym_id=gym_id,
            method=method_enum.value,
            outcome="success",
            actor_user_id=actor.id,
            member_id=member.id,
            reader_device_id=resolved_reader_id,
            qr_token_id=qr_row.id,
            attendance_id=attendance.id,
            request_id=audit_ctx.request_id if audit_ctx else None,
            client_ip_hash=hash_client_ip(audit_ctx.client_ip if audit_ctx else None),
            details={"action": resolved_action, "mode": qr_row.mode},
            created_by=actor.id,
            updated_by=actor.id,
        )
    )
    db.commit()
    db.refresh(attendance)
    return attendance, resolved_action, qr_row.mode, False


def get_opaque_qr_token_status(
    db: Session,
    *,
    gym_id: UUID,
    actor: User,
    qr_token_id: UUID,
) -> dict:
    """Return live redemption status of an issued opaque QR token for instant rotation & toast feedback."""
    qr_row = db.scalar(
        select(AttendanceQrToken).where(
            AttendanceQrToken.id == qr_token_id,
            AttendanceQrToken.gym_id == gym_id,
            AttendanceQrToken.is_active.is_(True),
        )
    )
    if qr_row is None:
        _raise_coded(status.HTTP_404_NOT_FOUND, "QR_NOT_FOUND", "Attendance QR session was not found.")

    if qr_row.mode == QrTokenMode.MEMBER_PASS.value:
        if qr_row.issued_by_user_id != actor.id and not has_permission(actor, PermissionCode.MANAGE_ATTENDANCE):
            _raise_coded(status.HTTP_403_FORBIDDEN, "ACCESS_DENIED", "Not authorized to inspect this QR pass.")
    else:
        if not has_permission(actor, PermissionCode.MANAGE_ATTENDANCE):
            _raise_coded(status.HTTP_403_FORBIDDEN, "ACCESS_DENIED", "Attendance permission is required.")

    now = datetime.now(UTC)
    effective_status = qr_row.status
    if effective_status == QrTokenStatus.ACTIVE.value and _as_utc(qr_row.expires_at) <= now:
        effective_status = QrTokenStatus.EXPIRED.value

    member_name: str | None = None
    action: Literal["check_in", "check_out"] | None = None
    if qr_row.attendance_id is not None:
        att = db.scalar(
            select(Attendance).where(
                Attendance.id == qr_row.attendance_id,
                Attendance.gym_id == gym_id,
            )
        )
        if att is not None:
            action = "check_out" if att.check_out_at is not None else "check_in"
            member = db.scalar(
                select(Member).where(
                    Member.id == att.member_id,
                    Member.gym_id == gym_id,
                )
            )
            if member is not None:
                member_name = f"{member.first_name} {member.last_name}".strip() or member.email

    return {
        "qr_token_id": qr_row.id,
        "status": effective_status,
        "mode": qr_row.mode,
        "expires_at": _as_utc(qr_row.expires_at),
        "redeemed_at": _as_utc(qr_row.redeemed_at) if qr_row.redeemed_at is not None else None,
        "attendance_id": qr_row.attendance_id,
        "member_name": member_name,
        "action": action,
    }


# ---------------------------------------------------------------------------
# Hardened Legacy Entrypoints (Reuse Unified Engine)
# ---------------------------------------------------------------------------

def record_legacy_verified_attendance(
    db: Session,
    *,
    gym: Gym,
    member: Member,
    actor: User,
    action_hint: str,
    source: AttendanceSource,
    verification_method: AttendanceVerificationMethod,
    notes: str | None = None,
    extra_payload: dict | None = None,
    audit_ctx: RequestAuditContext | None = None,
) -> tuple[Attendance, Literal["check_in", "check_out"]]:
    policy = get_gym_attendance_policy(gym)
    attendance, resolved_action, err_status, err_code, err_detail = _apply_attendance_mutation_locked(
        db,
        gym=gym,
        member=member,
        actor=actor,
        policy=policy,
        action_hint=action_hint,
        source=source,
        verification_method=verification_method,
        notes=notes,
        extra_payload=extra_payload,
    )
    if err_code or attendance is None or resolved_action is None:
        _record_rejection_and_raise(
            db,
            gym_id=gym.id,
            method=verification_method.value,
            status_code=err_status or status.HTTP_409_CONFLICT,
            failure_code=err_code or "VERIFICATION_FAILED",
            detail=err_detail or "Attendance could not be recorded.",
            actor_user_id=actor.id,
            member_id=member.id,
            audit_ctx=audit_ctx,
        )
    db.add(
        AttendanceVerificationAttempt(
            gym_id=gym.id,
            method=verification_method.value,
            outcome="success",
            actor_user_id=actor.id,
            member_id=member.id,
            attendance_id=attendance.id,
            request_id=audit_ctx.request_id if audit_ctx else None,
            client_ip_hash=hash_client_ip(audit_ctx.client_ip if audit_ctx else None),
            details={"action": resolved_action, "legacy": True},
            created_by=actor.id,
            updated_by=actor.id,
        )
    )
    db.commit()
    db.refresh(attendance)
    return attendance, resolved_action


# ---------------------------------------------------------------------------
# Hourly Bounded-Batch Expiration Cleanup (Called by notification-worker)
# ---------------------------------------------------------------------------

def cleanup_expired_attendance_artifacts(
    db: Session,
    *,
    attempt_retention_days: int | None = None,
    batch_size: int = 1000,
) -> dict[str, int]:
    """Delete expired short-lived challenges/QR tokens (>24h) and old audit attempts in bounded batches."""
    settings = get_settings()
    now = datetime.now(UTC)
    short_cutoff = now - timedelta(hours=24)
    retention = (
        settings.attendance_attempt_retention_days
        if attempt_retention_days is None
        else attempt_retention_days
    )

    chal_ids = list(
        db.scalars(
            select(AttendanceChallenge.id)
            .where(
                AttendanceChallenge.expires_at < short_cutoff,
                AttendanceChallenge.attendance_id.is_(None),
            )
            .limit(batch_size)
        ).all()
    )
    deleted_challenges = 0
    if chal_ids:
        deleted_challenges = db.execute(
            delete(AttendanceChallenge).where(AttendanceChallenge.id.in_(chal_ids))
        ).rowcount or 0

    qr_ids = list(
        db.scalars(
            select(AttendanceQrToken.id)
            .where(
                AttendanceQrToken.expires_at < short_cutoff,
                AttendanceQrToken.attendance_id.is_(None),
            )
            .limit(batch_size)
        ).all()
    )
    deleted_qr = 0
    if qr_ids:
        deleted_qr = db.execute(
            delete(AttendanceQrToken).where(AttendanceQrToken.id.in_(qr_ids))
        ).rowcount or 0

    deleted_attempts = 0
    if retention > 0:
        attempt_cutoff = now - timedelta(days=retention)
        att_ids = list(
            db.scalars(
                select(AttendanceVerificationAttempt.id)
                .where(AttendanceVerificationAttempt.created_at < attempt_cutoff)
                .limit(batch_size)
            ).all()
        )
        if att_ids:
            deleted_attempts = db.execute(
                delete(AttendanceVerificationAttempt).where(AttendanceVerificationAttempt.id.in_(att_ids))
            ).rowcount or 0

    db.commit()
    return {
        "challenges_deleted": deleted_challenges,
        "qr_tokens_deleted": deleted_qr,
        "attempts_deleted": deleted_attempts,
    }
