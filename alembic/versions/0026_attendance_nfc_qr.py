"""Add phone-to-phone NFC + opaque QR attendance credentials, readers, challenges, tokens, and audit logs.

Revision ID: 0026_attendance_nfc_qr
Revises: 0025_platform_settings
"""
from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

revision = "0026_attendance_nfc_qr"
down_revision = "0025_platform_settings"
branch_labels = None
depends_on = None


def _tenant_enterprise_columns() -> list[sa.Column]:
    return [
        sa.Column("id", postgresql.UUID(as_uuid=True), primary_key=True, nullable=False),
        sa.Column(
            "gym_id",
            postgresql.UUID(as_uuid=True),
            sa.ForeignKey("gyms.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.text("now()"), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), server_default=sa.text("now()"), nullable=False),
        sa.Column("created_by", postgresql.UUID(as_uuid=True), nullable=True),
        sa.Column("updated_by", postgresql.UUID(as_uuid=True), nullable=True),
        sa.Column("is_active", sa.Boolean(), server_default=sa.text("true"), nullable=False),
    ]


def _ensure_index(inspector, table: str, name: str, columns: list[str], *, unique: bool = False, where: str | None = None) -> None:
    existing = {idx["name"] for idx in inspector.get_indexes(table)}
    if name in existing:
        return
    kwargs: dict = {"unique": unique}
    if where is not None:
        kwargs["postgresql_where"] = sa.text(where)
    op.create_index(name, table, columns, **kwargs)


def upgrade() -> None:
    bind = op.get_bind()
    inspector = sa.inspect(bind)

    # 1. Seed scan_attendance permission row if permissions table is present and populated
    if inspector.has_table("permissions"):
        op.execute(
            sa.text(
                "INSERT INTO permissions (id, code, description, is_active) "
                "SELECT gen_random_uuid(), 'scan_attendance', 'Scan member NFC and QR attendance credentials', true "
                "WHERE NOT EXISTS (SELECT 1 FROM permissions WHERE code = 'scan_attendance')"
            )
        )

    # 2. attendance_device_credentials
    if not inspector.has_table("attendance_device_credentials"):
        op.create_table(
            "attendance_device_credentials",
            *_tenant_enterprise_columns(),
            sa.Column("user_id", postgresql.UUID(as_uuid=True), sa.ForeignKey("users.id", ondelete="CASCADE"), nullable=False),
            sa.Column("member_id", postgresql.UUID(as_uuid=True), sa.ForeignKey("members.id", ondelete="CASCADE"), nullable=True),
            sa.Column("device_fingerprint_hash", sa.String(length=64), nullable=False),
            sa.Column("device_label", sa.String(length=120), nullable=False),
            sa.Column("platform", sa.String(length=16), nullable=False),
            sa.Column("os_version", sa.String(length=40), nullable=True),
            sa.Column("key_algorithm", sa.String(length=32), server_default="ecdsa_p256_sha256", nullable=False),
            sa.Column("public_key_spki_b64", sa.Text(), nullable=False),
            sa.Column("public_key_sha256", sa.String(length=64), nullable=False),
            sa.Column("key_protection_level", sa.String(length=32), server_default="unknown", nullable=False),
            sa.Column("nfc_presentment_capable", sa.Boolean(), server_default=sa.text("false"), nullable=False),
            sa.Column("status", sa.String(length=24), server_default="active", nullable=False),
            sa.Column("last_counter", sa.BigInteger(), server_default="0", nullable=False),
            sa.Column("enrolled_at", sa.DateTime(timezone=True), nullable=False),
            sa.Column("last_used_at", sa.DateTime(timezone=True), nullable=True),
            sa.Column("revoked_at", sa.DateTime(timezone=True), nullable=True),
            sa.Column("revoked_by", postgresql.UUID(as_uuid=True), sa.ForeignKey("users.id", ondelete="SET NULL"), nullable=True),
            sa.Column("revocation_reason", sa.String(length=240), nullable=True),
            sa.UniqueConstraint("gym_id", "public_key_sha256", name="uq_att_cred_gym_pubkey_sha256"),
        )
    inspector = sa.inspect(bind)
    _ensure_index(inspector, "attendance_device_credentials", "ix_attendance_device_credentials_gym_id", ["gym_id"])
    _ensure_index(inspector, "attendance_device_credentials", "ix_att_cred_gym_user_status", ["gym_id", "user_id", "status"])
    _ensure_index(inspector, "attendance_device_credentials", "ix_att_cred_gym_member_status", ["gym_id", "member_id", "status"])

    # 3. attendance_reader_devices
    if not inspector.has_table("attendance_reader_devices"):
        op.create_table(
            "attendance_reader_devices",
            *_tenant_enterprise_columns(),
            sa.Column("authorized_by_user_id", postgresql.UUID(as_uuid=True), sa.ForeignKey("users.id", ondelete="SET NULL"), nullable=True),
            sa.Column("assigned_user_id", postgresql.UUID(as_uuid=True), sa.ForeignKey("users.id", ondelete="SET NULL"), nullable=True),
            sa.Column("device_identifier_hash", sa.String(length=64), nullable=False),
            sa.Column("device_label", sa.String(length=120), nullable=False),
            sa.Column("platform", sa.String(length=16), nullable=False),
            sa.Column("supports_nfc_reader", sa.Boolean(), server_default=sa.text("false"), nullable=False),
            sa.Column("supports_qr_scanner", sa.Boolean(), server_default=sa.text("true"), nullable=False),
            sa.Column("status", sa.String(length=24), server_default="pending", nullable=False),
            sa.Column("authorized_at", sa.DateTime(timezone=True), nullable=True),
            sa.Column("last_seen_at", sa.DateTime(timezone=True), nullable=True),
            sa.Column("revoked_at", sa.DateTime(timezone=True), nullable=True),
            sa.Column("revoked_by", postgresql.UUID(as_uuid=True), sa.ForeignKey("users.id", ondelete="SET NULL"), nullable=True),
            sa.Column("revocation_reason", sa.String(length=240), nullable=True),
            sa.UniqueConstraint("gym_id", "device_identifier_hash", name="uq_att_reader_gym_dev_hash"),
        )
    inspector = sa.inspect(bind)
    _ensure_index(inspector, "attendance_reader_devices", "ix_attendance_reader_devices_gym_id", ["gym_id"])
    _ensure_index(inspector, "attendance_reader_devices", "ix_att_reader_gym_status", ["gym_id", "status"])

    # 4. Extend existing attendance table (nullable columns + indexes)
    att_cols = {col["name"] for col in inspector.get_columns("attendance")}
    if "verification_method" not in att_cols:
        op.add_column("attendance", sa.Column("verification_method", sa.String(length=40), nullable=True))
    if "credential_id" not in att_cols:
        op.add_column(
            "attendance",
            sa.Column(
                "credential_id",
                postgresql.UUID(as_uuid=True),
                sa.ForeignKey("attendance_device_credentials.id", ondelete="SET NULL"),
                nullable=True,
            ),
        )
    if "reader_device_id" not in att_cols:
        op.add_column(
            "attendance",
            sa.Column(
                "reader_device_id",
                postgresql.UUID(as_uuid=True),
                sa.ForeignKey("attendance_reader_devices.id", ondelete="SET NULL"),
                nullable=True,
            ),
        )
    if "idempotency_key" not in att_cols:
        op.add_column("attendance", sa.Column("idempotency_key", sa.String(length=128), nullable=True))
    inspector = sa.inspect(bind)
    _ensure_index(inspector, "attendance", "ix_attendance_gym_member_checkin", ["gym_id", "member_id", "check_in_at"])
    _ensure_index(
        inspector,
        "attendance",
        "uq_attendance_gym_idempotency",
        ["gym_id", "idempotency_key"],
        unique=True,
        where="idempotency_key IS NOT NULL",
    )

    # 5. attendance_challenges
    if not inspector.has_table("attendance_challenges"):
        op.create_table(
            "attendance_challenges",
            *_tenant_enterprise_columns(),
            sa.Column("reader_user_id", postgresql.UUID(as_uuid=True), sa.ForeignKey("users.id", ondelete="CASCADE"), nullable=False),
            sa.Column("reader_device_id", postgresql.UUID(as_uuid=True), sa.ForeignKey("attendance_reader_devices.id", ondelete="SET NULL"), nullable=True),
            sa.Column("session_id", postgresql.UUID(as_uuid=True), nullable=False),
            sa.Column("protocol_version", sa.SmallInteger(), server_default="1", nullable=False),
            sa.Column("action_hint", sa.String(length=16), server_default="auto", nullable=False),
            sa.Column("nonce_b64", sa.String(length=64), nullable=False),
            sa.Column("nonce_sha256", sa.String(length=64), nullable=False, unique=True),
            sa.Column("reader_context_hash_hex", sa.String(length=16), nullable=False),
            sa.Column("status", sa.String(length=24), server_default="pending", nullable=False),
            sa.Column("expires_at", sa.DateTime(timezone=True), nullable=False),
            sa.Column("consumed_at", sa.DateTime(timezone=True), nullable=True),
            sa.Column("consumed_credential_id", postgresql.UUID(as_uuid=True), sa.ForeignKey("attendance_device_credentials.id", ondelete="SET NULL"), nullable=True),
            sa.Column("attendance_id", postgresql.UUID(as_uuid=True), sa.ForeignKey("attendance.id", ondelete="SET NULL"), nullable=True),
            sa.Column("idempotency_key", sa.String(length=128), nullable=True),
        )
    inspector = sa.inspect(bind)
    _ensure_index(inspector, "attendance_challenges", "ix_attendance_challenges_gym_id", ["gym_id"])
    _ensure_index(inspector, "attendance_challenges", "ix_att_chal_gym_status_exp", ["gym_id", "status", "expires_at"])
    _ensure_index(inspector, "attendance_challenges", "ix_att_chal_expires_at", ["expires_at"])
    _ensure_index(
        inspector,
        "attendance_challenges",
        "uq_att_chal_gym_idempotency",
        ["gym_id", "idempotency_key"],
        unique=True,
        where="idempotency_key IS NOT NULL",
    )

    # 6. attendance_qr_tokens
    if not inspector.has_table("attendance_qr_tokens"):
        op.create_table(
            "attendance_qr_tokens",
            *_tenant_enterprise_columns(),
            sa.Column("mode", sa.String(length=24), nullable=False),
            sa.Column("action_hint", sa.String(length=16), server_default="auto", nullable=False),
            sa.Column("token_hash", sa.String(length=64), nullable=False, unique=True),
            sa.Column("issued_by_user_id", postgresql.UUID(as_uuid=True), sa.ForeignKey("users.id", ondelete="CASCADE"), nullable=False),
            sa.Column("member_id", postgresql.UUID(as_uuid=True), sa.ForeignKey("members.id", ondelete="CASCADE"), nullable=True),
            sa.Column("reader_device_id", postgresql.UUID(as_uuid=True), sa.ForeignKey("attendance_reader_devices.id", ondelete="SET NULL"), nullable=True),
            sa.Column("status", sa.String(length=24), server_default="active", nullable=False),
            sa.Column("expires_at", sa.DateTime(timezone=True), nullable=False),
            sa.Column("redeemed_at", sa.DateTime(timezone=True), nullable=True),
            sa.Column("redeemed_by_user_id", postgresql.UUID(as_uuid=True), sa.ForeignKey("users.id", ondelete="SET NULL"), nullable=True),
            sa.Column("attendance_id", postgresql.UUID(as_uuid=True), sa.ForeignKey("attendance.id", ondelete="SET NULL"), nullable=True),
            sa.Column("idempotency_key", sa.String(length=128), nullable=True),
        )
    inspector = sa.inspect(bind)
    _ensure_index(inspector, "attendance_qr_tokens", "ix_attendance_qr_tokens_gym_id", ["gym_id"])
    _ensure_index(inspector, "attendance_qr_tokens", "ix_att_qr_gym_status_exp", ["gym_id", "status", "expires_at"])
    _ensure_index(inspector, "attendance_qr_tokens", "ix_att_qr_gym_member_status", ["gym_id", "member_id", "status"])
    _ensure_index(inspector, "attendance_qr_tokens", "ix_att_qr_expires_at", ["expires_at"])
    _ensure_index(
        inspector,
        "attendance_qr_tokens",
        "uq_att_qr_gym_idempotency",
        ["gym_id", "idempotency_key"],
        unique=True,
        where="idempotency_key IS NOT NULL",
    )

    # 7. attendance_verification_attempts
    if not inspector.has_table("attendance_verification_attempts"):
        op.create_table(
            "attendance_verification_attempts",
            *_tenant_enterprise_columns(),
            sa.Column("method", sa.String(length=32), nullable=False),
            sa.Column("outcome", sa.String(length=24), nullable=False),
            sa.Column("failure_code", sa.String(length=64), nullable=True),
            sa.Column("actor_user_id", postgresql.UUID(as_uuid=True), sa.ForeignKey("users.id", ondelete="SET NULL"), nullable=True),
            sa.Column("member_id", postgresql.UUID(as_uuid=True), sa.ForeignKey("members.id", ondelete="SET NULL"), nullable=True),
            sa.Column("credential_id", postgresql.UUID(as_uuid=True), sa.ForeignKey("attendance_device_credentials.id", ondelete="SET NULL"), nullable=True),
            sa.Column("reader_device_id", postgresql.UUID(as_uuid=True), sa.ForeignKey("attendance_reader_devices.id", ondelete="SET NULL"), nullable=True),
            sa.Column("challenge_id", postgresql.UUID(as_uuid=True), sa.ForeignKey("attendance_challenges.id", ondelete="SET NULL"), nullable=True),
            sa.Column("qr_token_id", postgresql.UUID(as_uuid=True), sa.ForeignKey("attendance_qr_tokens.id", ondelete="SET NULL"), nullable=True),
            sa.Column("attendance_id", postgresql.UUID(as_uuid=True), sa.ForeignKey("attendance.id", ondelete="SET NULL"), nullable=True),
            sa.Column("rf_exchange_ms", sa.Integer(), nullable=True),
            sa.Column("request_id", sa.String(length=80), nullable=True),
            sa.Column("client_ip_hash", sa.String(length=64), nullable=True),
            sa.Column("details", postgresql.JSONB(astext_type=sa.Text()), server_default=sa.text("'{}'::jsonb"), nullable=False),
        )
    inspector = sa.inspect(bind)
    _ensure_index(inspector, "attendance_verification_attempts", "ix_attendance_verification_attempts_gym_id", ["gym_id"])
    _ensure_index(inspector, "attendance_verification_attempts", "ix_att_attempt_gym_created", ["gym_id", "created_at"])
    _ensure_index(inspector, "attendance_verification_attempts", "ix_att_attempt_gym_outcome_created", ["gym_id", "outcome", "created_at"])
    _ensure_index(inspector, "attendance_verification_attempts", "ix_att_attempt_gym_member_created", ["gym_id", "member_id", "created_at"])


def downgrade() -> None:
    bind = op.get_bind()
    inspector = sa.inspect(bind)
    for table in (
        "attendance_verification_attempts",
        "attendance_qr_tokens",
        "attendance_challenges",
    ):
        if inspector.has_table(table):
            op.drop_table(table)

    att_cols = {col["name"] for col in inspector.get_columns("attendance")}
    att_indexes = {idx["name"] for idx in inspector.get_indexes("attendance")}
    if "uq_attendance_gym_idempotency" in att_indexes:
        op.drop_index("uq_attendance_gym_idempotency", table_name="attendance")
    if "ix_attendance_gym_member_checkin" in att_indexes:
        op.drop_index("ix_attendance_gym_member_checkin", table_name="attendance")
    for col in ("idempotency_key", "reader_device_id", "credential_id", "verification_method"):
        if col in att_cols:
            op.drop_column("attendance", col)

    for table in ("attendance_reader_devices", "attendance_device_credentials"):
        if inspector.has_table(table):
            op.drop_table(table)
    if inspector.has_table("permissions"):
        op.execute(sa.text("DELETE FROM permissions WHERE code = 'scan_attendance'"))
