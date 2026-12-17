from __future__ import annotations

from datetime import UTC, datetime
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Query, Request, status
from jose import jwt
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.api.v1._crud import get_or_404
from app.auth.jwt import decode_token
from app.core.config import get_settings
from app.database.session import get_db
from app.dependencies.auth import get_current_user
from app.dependencies.tenant import get_current_gym_id
from app.middleware.request_context import get_request_id
from app.models.attendance import (
    Attendance,
    AttendanceVerificationAttempt,
    MAX_DAILY_VISITS,
    _as_utc,
    daily_visit_limit,
    require_checkout_ready,
)
from app.models.enums import (
    AttendanceSource,
    AttendanceVerificationMethod,
    PermissionCode,
    QrTokenMode,
    RoleName,
)
from app.models.gym import Gym
from app.models.member import Member
from app.models.trainer import Trainer
from app.models.user import User
from app.permissions.rbac import has_permission
from app.repositories.base import TenantRepository
from app.schemas.attendance import (
    AttendanceCapabilitiesRead,
    AttendanceCreate,
    AttendancePolicyRead,
    AttendancePolicyUpdate,
    AttendanceQrScan,
    AttendanceRead,
    AttendanceTransactionRead,
    AttendanceUpdate,
    AttendanceVerificationResult,
    DailyAttendanceQr,
    DailyAttendanceStats,
    DeviceCredentialEnrollRequest,
    DeviceCredentialRead,
    NfcChallengeCreateRequest,
    NfcChallengeRead,
    NfcVerifyRequest,
    QrIssueRead,
    QrIssueRequest,
    QrRedeemRequest,
    QrTokenStatusRead,
    ReaderDeviceRead,
    ReaderDeviceRegisterRequest,
    RevokeDeviceRequest,
    VerificationAttemptRead,
)
from app.schemas.common import MessageResponse
from app.services.attendance_crypto import ACTION_CODES, PROTOCOL_VERSION_V1, is_opaque_qr_token
from app.services.cache import cache_service
from app.services.attendance_verification import (
    RequestAuditContext,
    can_user_scan_members,
    enroll_device_credential,
    get_active_gym_or_raise,
    get_current_trainer,
    get_gym_attendance_policy,
    get_opaque_qr_token_status,
    gym_day_window,
    issue_nfc_challenge,
    issue_opaque_qr_token,
    list_device_credentials,
    list_reader_devices,
    record_legacy_verified_attendance,
    redeem_opaque_qr_token,
    register_reader_device,
    revoke_device_credential,
    set_reader_device_status,
    update_gym_attendance_policy,
    verify_nfc_challenge,
    write_audit_log,
)

router = APIRouter(prefix="/attendance", tags=["attendance"])
settings = get_settings()

_IOS_HCE_NOTE = (
    "iPhone Core NFC can read Android HCE credentials. iPhone NFC card emulation "
    "(CoreNFC.CardSession) requires Apple's restricted com.apple.developer.nfc.hce "
    "entitlement and regional approval; iPhone members automatically use dynamic single-use QR."
)


def _audit_ctx(request: Request) -> RequestAuditContext:
    client_ip = getattr(request.state, "client_ip", None)
    if not client_ip and request.client is not None:
        client_ip = request.client.host
    return RequestAuditContext(
        request_id=get_request_id(request),
        client_ip=client_ip,
        user_agent=request.headers.get("user-agent"),
        idempotency_key=request.headers.get("idempotency-key"),
    )


def _coded_error(status_code: int, code: str, detail: str) -> HTTPException:
    return HTTPException(
        status_code=status_code,
        detail=detail,
        headers={"X-Attendance-Error-Code": code},
    )


def _build_verification_result(
    db: Session,
    *,
    attendance: Attendance,
    action: str,
    verification_method: str,
    idempotent_replay: bool,
) -> AttendanceVerificationResult:
    member = db.scalar(
        select(Member).where(Member.id == attendance.member_id, Member.gym_id == attendance.gym_id)
    )
    member_name = attendance.member_name or (member.member_name if member else None)
    plan_name = member.membership_plan_name if member else None
    verb = "Checked in" if action == "check_in" else "Checked out"
    suffix = " (duplicate request confirmed)" if idempotent_replay else ""
    label = f"{verb} — {member_name}{suffix}" if member_name else f"{verb}{suffix}"
    return AttendanceVerificationResult(
        attendance=AttendanceRead.model_validate(attendance),
        action="check_out" if action == "check_out" else "check_in",
        verification_method=verification_method,
        idempotent_replay=idempotent_replay,
        member_name=member_name,
        membership_plan_name=plan_name,
        message=label,
    )


def _ensure_trainer_member(db: Session, trainer: Trainer | None, member_id: UUID, gym_id: UUID) -> None:
    if trainer is None:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Trainer profile is not configured.")

    member = db.scalar(
        select(Member).where(
            Member.id == member_id,
            Member.gym_id == gym_id,
            Member.trainer_id == trainer.id,
            Member.is_active.is_(True),
        )
    )
    if member is None:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Trainer may only manage attendance for assigned members.",
        )


# ---------------------------------------------------------------------------
# Capabilities & Policy
# ---------------------------------------------------------------------------

@router.get("/capabilities", response_model=AttendanceCapabilitiesRead)
def get_attendance_capabilities(
    db: Session = Depends(get_db),
    gym_id: UUID = Depends(get_current_gym_id),
    current_user: User = Depends(get_current_user),
) -> AttendanceCapabilitiesRead:
    cache_key = f"pulsefit:cache:att_caps:{gym_id}:{current_user.id}:{current_user.role}"
    cached = cache_service.get_json(cache_key)
    if isinstance(cached, dict):
        return AttendanceCapabilitiesRead(**cached)

    gym = get_active_gym_or_raise(db, gym_id)
    policy = get_gym_attendance_policy(gym)
    result = AttendanceCapabilitiesRead(
        gym_id=gym.id,
        gym_name=gym.name,
        gym_timezone=gym.timezone or "UTC",
        protocol_version=PROTOCOL_VERSION_V1,
        nfc_aid=settings.attendance_nfc_aid,
        supported_key_algorithms=["ecdsa_p256_sha256"],
        policy=AttendancePolicyRead(**policy.to_dict()),
        caller_role=current_user.role,
        can_manage_attendance=has_permission(current_user, PermissionCode.MANAGE_ATTENDANCE),
        can_scan_attendance=can_user_scan_members(current_user),
        can_configure_gym=has_permission(current_user, PermissionCode.CONFIGURE_GYM),
        can_enroll_own_credential=current_user.role in {RoleName.MEMBER.value, RoleName.TRAINER.value},
        ios_hce_note=_IOS_HCE_NOTE,
    )
    cache_service.set_json(
        cache_key,
        result.model_dump(mode="json"),
        settings.cache_attendance_capabilities_ttl_seconds,
    )
    return result


@router.get("/policy", response_model=AttendancePolicyRead)
def read_attendance_policy(
    db: Session = Depends(get_db),
    gym_id: UUID = Depends(get_current_gym_id),
    current_user: User = Depends(get_current_user),
) -> AttendancePolicyRead:
    if not (
        has_permission(current_user, PermissionCode.MANAGE_ATTENDANCE)
        or has_permission(current_user, PermissionCode.CONFIGURE_GYM)
    ):
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Attendance access is required.")
    cache_key = f"pulsefit:cache:att_policy:{gym_id}"
    cached = cache_service.get_json(cache_key)
    if isinstance(cached, dict):
        return AttendancePolicyRead(**cached)

    gym = get_active_gym_or_raise(db, gym_id)
    result = AttendancePolicyRead(**get_gym_attendance_policy(gym).to_dict())
    cache_service.set_json(
        cache_key,
        result.model_dump(mode="json"),
        settings.cache_attendance_policy_ttl_seconds,
    )
    return result


@router.patch("/policy", response_model=AttendancePolicyRead)
def patch_attendance_policy(
    payload: AttendancePolicyUpdate,
    request: Request,
    db: Session = Depends(get_db),
    gym_id: UUID = Depends(get_current_gym_id),
    current_user: User = Depends(get_current_user),
) -> AttendancePolicyRead:
    policy = update_gym_attendance_policy(
        db,
        gym_id=gym_id,
        actor=current_user,
        updates=payload.model_dump(exclude_unset=True),
        audit_ctx=_audit_ctx(request),
    )
    cache_service.delete(f"pulsefit:cache:att_policy:{gym_id}")
    cache_service.delete_prefix(f"pulsefit:cache:att_caps:{gym_id}:")
    return AttendancePolicyRead(**policy.to_dict())


# ---------------------------------------------------------------------------
# Device Credentials (Member / Trainer Hardware-Backed EC P-256 Pass Keys)
# ---------------------------------------------------------------------------

@router.post("/credentials/enroll", response_model=DeviceCredentialRead, status_code=201)
def enroll_credential(
    payload: DeviceCredentialEnrollRequest,
    request: Request,
    db: Session = Depends(get_db),
    gym_id: UUID = Depends(get_current_gym_id),
    current_user: User = Depends(get_current_user),
):
    return enroll_device_credential(
        db,
        gym_id=gym_id,
        actor=current_user,
        device_identifier=payload.device_identifier,
        device_label=payload.device_label,
        platform=payload.platform,
        os_version=payload.os_version,
        public_key_spki_b64=payload.public_key_spki_b64,
        key_protection_level=payload.key_protection_level,
        nfc_presentment_capable=payload.nfc_presentment_capable,
        replace_credential_id=payload.replace_credential_id,
        proof_nonce=payload.proof_nonce,
        proof_signature_b64=payload.proof_signature_b64,
        audit_ctx=_audit_ctx(request),
    )


@router.get("/credentials", response_model=list[DeviceCredentialRead])
def get_credentials(
    member_id: UUID | None = Query(default=None),
    include_revoked: bool = Query(default=True),
    db: Session = Depends(get_db),
    gym_id: UUID = Depends(get_current_gym_id),
    current_user: User = Depends(get_current_user),
):
    return list_device_credentials(
        db,
        gym_id=gym_id,
        actor=current_user,
        member_id=member_id,
        include_revoked=include_revoked,
    )


@router.post("/credentials/{credential_id:uuid}/revoke", response_model=DeviceCredentialRead)
def revoke_credential(
    credential_id: UUID,
    request: Request,
    payload: RevokeDeviceRequest | None = None,
    db: Session = Depends(get_db),
    gym_id: UUID = Depends(get_current_gym_id),
    current_user: User = Depends(get_current_user),
):
    return revoke_device_credential(
        db,
        gym_id=gym_id,
        actor=current_user,
        credential_id=credential_id,
        reason=payload.reason if payload else None,
        audit_ctx=_audit_ctx(request),
    )


# ---------------------------------------------------------------------------
# Reader Devices (Gym Owner / Receptionist / Authorized Staff Phones)
# ---------------------------------------------------------------------------

@router.post("/readers/register", response_model=ReaderDeviceRead, status_code=201)
def register_reader(
    payload: ReaderDeviceRegisterRequest,
    request: Request,
    db: Session = Depends(get_db),
    gym_id: UUID = Depends(get_current_gym_id),
    current_user: User = Depends(get_current_user),
):
    return register_reader_device(
        db,
        gym_id=gym_id,
        actor=current_user,
        device_identifier=payload.device_identifier,
        device_label=payload.device_label,
        platform=payload.platform,
        supports_nfc_reader=payload.supports_nfc_reader,
        supports_qr_scanner=payload.supports_qr_scanner,
        audit_ctx=_audit_ctx(request),
    )


@router.get("/readers", response_model=list[ReaderDeviceRead])
def get_readers(
    db: Session = Depends(get_db),
    gym_id: UUID = Depends(get_current_gym_id),
    current_user: User = Depends(get_current_user),
):
    return list_reader_devices(db, gym_id=gym_id, actor=current_user)


@router.post("/readers/{reader_id:uuid}/authorize", response_model=ReaderDeviceRead)
def authorize_reader(
    reader_id: UUID,
    request: Request,
    db: Session = Depends(get_db),
    gym_id: UUID = Depends(get_current_gym_id),
    current_user: User = Depends(get_current_user),
):
    return set_reader_device_status(
        db,
        gym_id=gym_id,
        actor=current_user,
        reader_id=reader_id,
        authorize=True,
        audit_ctx=_audit_ctx(request),
    )


@router.post("/readers/{reader_id:uuid}/revoke", response_model=ReaderDeviceRead)
def revoke_reader(
    reader_id: UUID,
    request: Request,
    payload: RevokeDeviceRequest | None = None,
    db: Session = Depends(get_db),
    gym_id: UUID = Depends(get_current_gym_id),
    current_user: User = Depends(get_current_user),
):
    return set_reader_device_status(
        db,
        gym_id=gym_id,
        actor=current_user,
        reader_id=reader_id,
        authorize=False,
        reason=payload.reason if payload else None,
        audit_ctx=_audit_ctx(request),
    )


# ---------------------------------------------------------------------------
# NFC Challenge-Response (ISO/IEC 7816-4 APDU v1)
# ---------------------------------------------------------------------------

@router.post("/nfc/challenge", response_model=NfcChallengeRead, status_code=201)
def create_nfc_challenge(
    payload: NfcChallengeCreateRequest,
    request: Request,
    db: Session = Depends(get_db),
    gym_id: UUID = Depends(get_current_gym_id),
    current_user: User = Depends(get_current_user),
) -> NfcChallengeRead:
    challenge = issue_nfc_challenge(
        db,
        gym_id=gym_id,
        actor=current_user,
        action_hint=payload.action_hint,
        reader_device_id=payload.reader_device_id,
        device_identifier=payload.device_identifier,
        session_id=payload.session_id,
        audit_ctx=_audit_ctx(request),
    )
    expires_utc = _as_utc(challenge.expires_at)
    ttl = max(1, int((expires_utc - datetime.now(UTC)).total_seconds()))
    return NfcChallengeRead(
        challenge_id=challenge.id,
        gym_id=challenge.gym_id,
        session_id=challenge.session_id,
        reader_device_id=challenge.reader_device_id,
        protocol_version=challenge.protocol_version,
        nfc_aid=settings.attendance_nfc_aid,
        action_hint=challenge.action_hint,
        action_code=ACTION_CODES.get(challenge.action_hint, 0),
        nonce_b64=challenge.nonce_b64,
        reader_context_hash_hex=challenge.reader_context_hash_hex,
        expires_at=expires_utc,
        expires_at_epoch_sec=int(expires_utc.timestamp()),
        ttl_seconds=ttl,
    )


@router.post("/nfc/verify", response_model=AttendanceVerificationResult)
def verify_nfc_attendance(
    payload: NfcVerifyRequest,
    request: Request,
    db: Session = Depends(get_db),
    gym_id: UUID = Depends(get_current_gym_id),
    current_user: User = Depends(get_current_user),
) -> AttendanceVerificationResult:
    attendance, resolved_action, replay = verify_nfc_challenge(
        db,
        gym_id=gym_id,
        actor=current_user,
        challenge_id=payload.challenge_id,
        credential_id=payload.credential_id,
        protocol_version=payload.protocol_version,
        action_code=payload.action_code,
        counter=payload.counter,
        signature_raw_b64=payload.signature_raw_b64,
        reader_device_id=payload.reader_device_id,
        device_identifier=payload.device_identifier,
        rf_exchange_ms=payload.rf_exchange_ms,
        audit_ctx=_audit_ctx(request),
    )
    return _build_verification_result(
        db,
        attendance=attendance,
        action=resolved_action,
        verification_method=AttendanceVerificationMethod.NFC_HCE_APDU.value,
        idempotent_replay=replay,
    )


# ---------------------------------------------------------------------------
# Opaque Short-Lived Single-Use QR (Mode A: member_pass, Mode B: gym_session)
# ---------------------------------------------------------------------------

@router.post("/qr/issue", response_model=QrIssueRead, status_code=201)
def issue_qr_token(
    payload: QrIssueRequest,
    request: Request,
    db: Session = Depends(get_db),
    gym_id: UUID = Depends(get_current_gym_id),
    current_user: User = Depends(get_current_user),
) -> QrIssueRead:
    gym = get_active_gym_or_raise(db, gym_id)
    raw_token, row, ttl = issue_opaque_qr_token(
        db,
        gym_id=gym_id,
        actor=current_user,
        mode=payload.mode,
        action_hint=payload.action_hint,
        reader_device_id=payload.reader_device_id,
        device_identifier=payload.device_identifier,
        audit_ctx=_audit_ctx(request),
    )
    return QrIssueRead(
        token=raw_token,
        qr_token_id=row.id,
        mode=row.mode,
        action_hint=row.action_hint,
        gym_id=gym.id,
        gym_name=gym.name,
        expires_at=_as_utc(row.expires_at),
        expires_in_seconds=ttl,
    )


@router.get("/qr/{qr_token_id:uuid}/status", response_model=QrTokenStatusRead)
def get_qr_token_status(
    qr_token_id: UUID,
    db: Session = Depends(get_db),
    gym_id: UUID = Depends(get_current_gym_id),
    current_user: User = Depends(get_current_user),
) -> QrTokenStatusRead:
    data = get_opaque_qr_token_status(
        db,
        gym_id=gym_id,
        actor=current_user,
        qr_token_id=qr_token_id,
    )
    return QrTokenStatusRead(**data)


@router.post("/qr/redeem", response_model=AttendanceVerificationResult)
def redeem_qr_token(
    payload: QrRedeemRequest,
    request: Request,
    db: Session = Depends(get_db),
    gym_id: UUID = Depends(get_current_gym_id),
    current_user: User = Depends(get_current_user),
) -> AttendanceVerificationResult:
    attendance, resolved_action, mode, replay = redeem_opaque_qr_token(
        db,
        gym_id=gym_id,
        actor=current_user,
        raw_token=payload.token,
        reader_device_id=payload.reader_device_id,
        device_identifier=payload.device_identifier,
        audit_ctx=_audit_ctx(request),
    )
    method_value = (
        AttendanceVerificationMethod.QR_MEMBER_PASS.value
        if mode == QrTokenMode.MEMBER_PASS.value
        else AttendanceVerificationMethod.QR_GYM_SESSION.value
    )
    return _build_verification_result(
        db,
        attendance=attendance,
        action=resolved_action,
        verification_method=method_value,
        idempotent_replay=replay,
    )


# ---------------------------------------------------------------------------
# Transaction Receipt / Audit Trail
# ---------------------------------------------------------------------------

@router.get("/transactions/{attendance_id:uuid}", response_model=AttendanceTransactionRead)
def get_attendance_transaction(
    attendance_id: UUID,
    db: Session = Depends(get_db),
    gym_id: UUID = Depends(get_current_gym_id),
    current_user: User = Depends(get_current_user),
) -> AttendanceTransactionRead:
    attendance = get_or_404(TenantRepository(Attendance, db, gym_id), attendance_id, "Attendance")
    if current_user.role == RoleName.MEMBER.value:
        member = db.scalar(
            select(Member).where(
                Member.gym_id == gym_id,
                Member.user_id == current_user.id,
                Member.is_active.is_(True),
            )
        )
        if member is None or attendance.member_id != member.id:
            raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="You may only view your own attendance receipts.")
    else:
        if not has_permission(current_user, PermissionCode.MANAGE_ATTENDANCE):
            raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Attendance access is required.")
        if current_user.role == RoleName.TRAINER.value:
            trainer = get_current_trainer(db, current_user)
            if trainer is None or attendance.trainer_id != trainer.id:
                raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Trainer may only access assigned attendance receipts.")

    attempts = list(
        db.scalars(
            select(AttendanceVerificationAttempt)
            .where(
                AttendanceVerificationAttempt.gym_id == gym_id,
                AttendanceVerificationAttempt.attendance_id == attendance.id,
            )
            .order_by(AttendanceVerificationAttempt.created_at.desc())
            .limit(20)
        ).all()
    )
    return AttendanceTransactionRead(
        attendance=AttendanceRead.model_validate(attendance),
        attempts=[VerificationAttemptRead.model_validate(row, from_attributes=True) for row in attempts],
    )


# ---------------------------------------------------------------------------
# Legacy Daily / Staff QR Routes (Hardened via Unified Verification Service)
# ---------------------------------------------------------------------------

@router.get("/daily/qr", response_model=DailyAttendanceQr)
def get_daily_attendance_qr(
    db: Session = Depends(get_db),
    gym_id: UUID = Depends(get_current_gym_id),
    current_user: User = Depends(get_current_user),
):
    if not has_permission(current_user, PermissionCode.MANAGE_ATTENDANCE):
        raise HTTPException(status_code=403, detail="Attendance access is required.")
    gym = db.get(Gym, gym_id)
    if gym is None:
        raise HTTPException(status_code=404, detail="Gym was not found.")
    policy = get_gym_attendance_policy(gym)
    if not policy.allow_legacy_daily_qr:
        raise _coded_error(
            status.HTTP_403_FORBIDDEN,
            "POLICY_DISABLED",
            "Legacy 24-hour static gym QR is disabled by gym policy. Use rotating session QR instead.",
        )
    start, end, day, _ = gym_day_window(gym)
    # Fixed claims make every request for this gym/day return exactly the same QR.
    token = jwt.encode(
        {
            "sub": str(gym.id),
            "user_id": str(gym.id),
            "type": "daily_attendance_qr",
            "role": "gym",
            "gym_id": str(gym.id),
            "permissions": [],
            "iat": start,
            "exp": end,
            "iss": settings.jwt_issuer,
            "aud": settings.jwt_audience,
            "attendance_date": day,
            "day_start": int(start.timestamp()),
        },
        settings.jwt_secret_key,
        algorithm=settings.jwt_algorithm,
    )
    return DailyAttendanceQr(token=token, gym_id=gym.id, gym_name=gym.name, attendance_date=day, expires_at=end)


@router.get("/daily/today", response_model=DailyAttendanceStats)
def today_attendance(
    db: Session = Depends(get_db),
    gym_id: UUID = Depends(get_current_gym_id),
    current_user: User = Depends(get_current_user),
):
    if not has_permission(current_user, PermissionCode.MANAGE_ATTENDANCE):
        raise HTTPException(status_code=403, detail="Attendance access is required.")
    gym = db.get(Gym, gym_id)
    if gym is None:
        raise HTTPException(status_code=404, detail="Gym was not found.")
    start, end, day, _ = gym_day_window(gym)
    statement = select(Attendance).where(
        Attendance.gym_id == gym_id,
        Attendance.is_active.is_(True),
        Attendance.check_in_at >= start,
        Attendance.check_in_at < end,
    )
    if current_user.role == RoleName.TRAINER.value:
        trainer = get_current_trainer(db, current_user)
        if trainer is None:
            raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Trainer profile is not configured.")
        statement = statement.where(Attendance.trainer_id == trainer.id)
    records = list(db.scalars(statement.order_by(Attendance.check_in_at.desc())).all())
    active = [record for record in records if record.check_out_at is None]
    visits_by_member: dict[UUID, int] = {}
    for record in records:
        visits_by_member[record.member_id] = visits_by_member.get(record.member_id, 0) + 1
    member_map = (
        {
            member.id: member
            for member in db.scalars(
                select(Member).where(Member.gym_id == gym_id, Member.id.in_(list(visits_by_member.keys())))
            ).all()
        }
        if visits_by_member
        else {}
    )
    members_at_limit = sum(
        1
        for member_id, count in visits_by_member.items()
        if count >= (daily_visit_limit(db, member_map[member_id]) if member_id in member_map else MAX_DAILY_VISITS)
    )
    return DailyAttendanceStats(
        attendance_date=day,
        daily_visit_limit=MAX_DAILY_VISITS,
        total_check_ins=len(records),
        total_check_outs=sum(record.check_out_at is not None for record in records),
        currently_checked_in=len(active),
        members_at_limit=members_at_limit,
        checked_in_members=active,
    )


@router.post("/daily/scan", response_model=AttendanceRead)
def scan_daily_attendance_qr(
    payload: AttendanceQrScan,
    request: Request,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    if current_user.role != RoleName.MEMBER.value:
        raise HTTPException(status_code=403, detail="Only members can scan the daily attendance QR code.")
    audit_ctx = _audit_ctx(request)

    if is_opaque_qr_token(payload.token):
        if current_user.gym_id is None:
            raise HTTPException(status_code=403, detail="User is not linked to a gym.")
        attendance, _, _, _ = redeem_opaque_qr_token(
            db,
            gym_id=current_user.gym_id,
            actor=current_user,
            raw_token=payload.token,
            audit_ctx=audit_ctx,
        )
        return attendance

    claims = decode_token(payload.token, expected_type="daily_attendance_qr")
    member = db.scalar(
        select(Member).where(Member.user_id == current_user.id, Member.is_active.is_(True)).with_for_update()
    )
    if member is None:
        raise HTTPException(status_code=404, detail="Member profile was not found.")
    if claims.get("gym_id") != str(member.gym_id) or claims.get("sub") != str(member.gym_id):
        raise _coded_error(status.HTTP_403_FORBIDDEN, "WRONG_GYM", "This QR code belongs to another gym.")
    gym = get_active_gym_or_raise(db, member.gym_id)
    policy = get_gym_attendance_policy(gym)
    if not policy.allow_legacy_daily_qr:
        raise _coded_error(
            status.HTTP_403_FORBIDDEN,
            "POLICY_DISABLED",
            "Legacy 24-hour static gym QR is disabled by gym policy. Scan the rotating session QR instead.",
        )
    _, _, day, _ = gym_day_window(gym)
    if claims.get("attendance_date") != day:
        raise _coded_error(status.HTTP_410_GONE, "QR_EXPIRED", "This attendance QR code has expired.")

    attendance, _ = record_legacy_verified_attendance(
        db,
        gym=gym,
        member=member,
        actor=current_user,
        action_hint="auto",
        source=AttendanceSource.QR_CODE,
        verification_method=AttendanceVerificationMethod.LEGACY_DAILY_QR,
        notes="Daily gym QR attendance",
        extra_payload={"attendance_date": day, "actor": str(current_user.id)},
        audit_ctx=audit_ctx,
    )
    return attendance


@router.post("/scan-qr", response_model=AttendanceRead)
def scan_attendance_qr(
    payload: AttendanceQrScan,
    request: Request,
    db: Session = Depends(get_db),
    gym_id: UUID = Depends(get_current_gym_id),
    current_user: User = Depends(get_current_user),
):
    if not can_user_scan_members(current_user):
        raise _coded_error(
            status.HTTP_403_FORBIDDEN,
            "SCAN_PERMISSION_REQUIRED",
            "Attendance scanning permission (scan_attendance) is required.",
        )
    audit_ctx = _audit_ctx(request)

    if is_opaque_qr_token(payload.token):
        attendance, _, _, _ = redeem_opaque_qr_token(
            db,
            gym_id=gym_id,
            actor=current_user,
            raw_token=payload.token,
            audit_ctx=audit_ctx,
        )
        return attendance

    gym = get_active_gym_or_raise(db, gym_id)
    policy = get_gym_attendance_policy(gym)
    if not policy.allow_legacy_daily_qr:
        raise _coded_error(
            status.HTTP_403_FORBIDDEN,
            "POLICY_DISABLED",
            "Legacy JWT member QR scanning is disabled by gym policy. Ask the member to refresh their dynamic QR pass.",
        )

    claims = decode_token(payload.token, expected_type="attendance_qr")
    if claims.get("gym_id") != str(gym_id):
        raise _coded_error(status.HTTP_403_FORBIDDEN, "WRONG_GYM", "This QR code belongs to another gym.")
    try:
        member_id = UUID(claims["sub"])
    except (KeyError, TypeError, ValueError) as exc:
        raise _coded_error(status.HTTP_400_BAD_REQUEST, "QR_INVALID", "Invalid attendance QR code.") from exc
    action = claims.get("action")
    jti = claims.get("jti")
    if action not in {"check_in", "check_out"} or not jti:
        raise _coded_error(status.HTTP_400_BAD_REQUEST, "QR_INVALID", "Invalid attendance QR action.")

    member = db.scalar(
        select(Member)
        .where(Member.id == member_id, Member.gym_id == gym_id, Member.is_active.is_(True))
        .with_for_update()
    )
    if member is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Member was not found.")
    if current_user.role == RoleName.TRAINER.value:
        trainer = get_current_trainer(db, current_user)
        _ensure_trainer_member(db, trainer, member.id, gym_id)

    start, end, _, _ = gym_day_window(gym)
    records = list(
        db.scalars(
            select(Attendance)
            .where(
                Attendance.gym_id == gym_id,
                Attendance.member_id == member.id,
                Attendance.is_active.is_(True),
                Attendance.check_in_at >= start,
                Attendance.check_in_at < end,
            )
            .order_by(Attendance.check_in_at.desc())
        ).all()
    )
    for rec in records:
        dp = rec.device_payload or {}
        used_list = dp.get("used_qr_jtis") if isinstance(dp.get("used_qr_jtis"), list) else []
        if dp.get("qr_jti") == jti or jti in used_list:
            raise _coded_error(status.HTTP_409_CONFLICT, "QR_ALREADY_USED", "This QR code has already been used.")

    active = next((rec for rec in records if rec.check_out_at is None), None)
    prior_jtis: list[str] = []
    if active is not None:
        active_dp = active.device_payload or {}
        if isinstance(active_dp.get("used_qr_jtis"), list):
            prior_jtis.extend(str(item) for item in active_dp["used_qr_jtis"])
        if active_dp.get("qr_jti") and str(active_dp["qr_jti"]) not in prior_jtis:
            prior_jtis.append(str(active_dp["qr_jti"]))
    if str(jti) not in prior_jtis:
        prior_jtis.append(str(jti))

    attendance, _ = record_legacy_verified_attendance(
        db,
        gym=gym,
        member=member,
        actor=current_user,
        action_hint=action,
        source=AttendanceSource.QR_CODE,
        verification_method=AttendanceVerificationMethod.LEGACY_MEMBER_QR,
        notes="Reception QR check-in",
        extra_payload={"qr_jti": str(jti), "used_qr_jtis": prior_jtis, "scanned_by": str(current_user.id)},
        audit_ctx=audit_ctx,
    )
    return attendance


# ---------------------------------------------------------------------------
# Standard Attendance CRUD (Manual Desk Entry & History)
# ---------------------------------------------------------------------------

@router.get("", response_model=list[AttendanceRead])
def list_attendance(
    skip: int = Query(default=0, ge=0),
    limit: int = Query(default=50, ge=1, le=200),
    db: Session = Depends(get_db),
    gym_id: UUID = Depends(get_current_gym_id),
    current_user: User = Depends(get_current_user),
):
    if not has_permission(current_user, PermissionCode.MANAGE_ATTENDANCE):
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Attendance access is required.")

    repo = TenantRepository(Attendance, db, gym_id)
    if current_user.role == RoleName.TRAINER.value:
        trainer = get_current_trainer(db, current_user)
        if trainer is None:
            raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Trainer profile is not configured.")
        statement = repo.base_query().where(Attendance.trainer_id == trainer.id)
        return list(db.scalars(statement.offset(skip).limit(min(limit, 200))).all())

    return repo.list(skip=skip, limit=limit)


@router.post("", response_model=AttendanceRead, status_code=201)
def create_attendance(
    payload: AttendanceCreate,
    request: Request,
    db: Session = Depends(get_db),
    gym_id: UUID = Depends(get_current_gym_id),
    current_user: User = Depends(get_current_user),
):
    if not has_permission(current_user, PermissionCode.MANAGE_ATTENDANCE):
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Attendance access is required.")

    check_in_at = payload.check_in_at.astimezone(UTC)
    if payload.check_out_at is not None and (payload.check_out_at.astimezone(UTC) - check_in_at).total_seconds() < 1800:
        raise HTTPException(409, "Checkout must be at least 30 minutes after check-in.")

    # Lock member row BEFORE counting today's gym-local visits to serialize concurrent requests.
    member = db.scalar(
        select(Member).where(Member.id == payload.member_id, Member.gym_id == gym_id).with_for_update()
    )
    if member is None:
        raise HTTPException(404, "Member not found")

    gym = get_active_gym_or_raise(db, gym_id)

    day_start, day_end, _, _ = gym_day_window(gym, reference_utc=check_in_at)
    daily_visits = len(
        list(
            db.scalars(
                select(Attendance.id).where(
                    Attendance.gym_id == gym_id,
                    Attendance.member_id == payload.member_id,
                    Attendance.is_active.is_(True),
                    Attendance.check_in_at >= day_start,
                    Attendance.check_in_at < day_end,
                )
            ).all()
        )
    )
    if daily_visits >= daily_visit_limit(db, member):
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="Your membership plan daily visit limit has been reached.",
        )

    payload_data = payload.model_dump()
    payload_data["verification_method"] = AttendanceVerificationMethod.MANUAL_DESK.value
    if current_user.role == RoleName.TRAINER.value:
        trainer = get_current_trainer(db, current_user)
        if trainer is None:
            raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Trainer profile is not configured.")
        _ensure_trainer_member(db, trainer, payload.member_id, gym_id)
        payload_data["trainer_id"] = trainer.id

    attendance = TenantRepository(Attendance, db, gym_id).create(payload_data, actor_id=current_user.id)
    write_audit_log(
        db,
        gym_id=gym_id,
        actor=current_user,
        action="attendance.manual.created",
        resource_type="attendance",
        resource_id=attendance.id,
        extra_data={"member_id": str(attendance.member_id), "source": attendance.source},
        audit_ctx=_audit_ctx(request),
    )
    db.commit()
    db.refresh(attendance)
    return attendance


@router.get("/{attendance_id:uuid}", response_model=AttendanceRead)
def get_attendance(
    attendance_id: UUID,
    db: Session = Depends(get_db),
    gym_id: UUID = Depends(get_current_gym_id),
    current_user: User = Depends(get_current_user),
):
    if not has_permission(current_user, PermissionCode.MANAGE_ATTENDANCE):
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Attendance access is required.")

    attendance = get_or_404(TenantRepository(Attendance, db, gym_id), attendance_id, "Attendance")
    if current_user.role == RoleName.TRAINER.value:
        trainer = get_current_trainer(db, current_user)
        if trainer is None or attendance.trainer_id != trainer.id:
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="Trainer may only access assigned attendance records.",
            )
    return attendance


@router.patch("/{attendance_id:uuid}", response_model=AttendanceRead)
def update_attendance(
    attendance_id: UUID,
    payload: AttendanceUpdate,
    request: Request,
    db: Session = Depends(get_db),
    gym_id: UUID = Depends(get_current_gym_id),
    current_user: User = Depends(get_current_user),
):
    if not has_permission(current_user, PermissionCode.MANAGE_ATTENDANCE):
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Attendance access is required.")

    repo = TenantRepository(Attendance, db, gym_id)
    attendance = get_or_404(repo, attendance_id, "Attendance")
    if payload.check_out_at is not None:
        if (payload.check_out_at.astimezone(UTC) - _as_utc(attendance.check_in_at)).total_seconds() < 1800:
            raise HTTPException(409, "Checkout must be at least 30 minutes after check-in.")
        require_checkout_ready(attendance)
    if current_user.role == RoleName.TRAINER.value:
        trainer = get_current_trainer(db, current_user)
        if trainer is None or attendance.trainer_id != trainer.id:
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="Trainer may only edit assigned attendance records.",
            )
        if "trainer_id" in payload.model_fields_set and payload.trainer_id != trainer.id:
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="Trainer may only assign attendance to themselves.",
            )

    updates = payload.model_dump(exclude_unset=True)
    updated = repo.update(attendance, updates, actor_id=current_user.id)
    write_audit_log(
        db,
        gym_id=gym_id,
        actor=current_user,
        action="attendance.manual.updated",
        resource_type="attendance",
        resource_id=updated.id,
        extra_data={"updated_fields": sorted(updates.keys())},
        audit_ctx=_audit_ctx(request),
    )
    db.commit()
    db.refresh(updated)
    return updated


@router.delete("/{attendance_id:uuid}", response_model=MessageResponse)
def delete_attendance(
    attendance_id: UUID,
    request: Request,
    db: Session = Depends(get_db),
    gym_id: UUID = Depends(get_current_gym_id),
    current_user: User = Depends(get_current_user),
) -> MessageResponse:
    if not has_permission(current_user, PermissionCode.MANAGE_ATTENDANCE):
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Attendance access is required.")

    repo = TenantRepository(Attendance, db, gym_id)
    attendance = get_or_404(repo, attendance_id, "Attendance")
    if current_user.role == RoleName.TRAINER.value:
        trainer = get_current_trainer(db, current_user)
        if trainer is None or attendance.trainer_id != trainer.id:
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="Trainer may only delete assigned attendance records.",
            )

    repo.deactivate(attendance, actor_id=current_user.id)
    write_audit_log(
        db,
        gym_id=gym_id,
        actor=current_user,
        action="attendance.manual.deactivated",
        resource_type="attendance",
        resource_id=attendance.id,
        extra_data={"member_id": str(attendance.member_id)},
        audit_ctx=_audit_ctx(request),
    )
    db.commit()
    return MessageResponse(message="Attendance entry was deactivated.")
