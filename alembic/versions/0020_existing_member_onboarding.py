"""add existing member onboarding claims

Revision ID: 0020_existing_member_onboarding
Revises: 0019_trainer_notification_scope
Create Date: 2026-11-11
"""
from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql


revision = "0020_existing_member_onboarding"
down_revision = "0019_trainer_notification_scope"
branch_labels = None
depends_on = None


def upgrade() -> None:
    # 1. Add fields to invitations
    op.add_column("invitations", sa.Column("phone", sa.String(length=40), nullable=True))
    op.add_column("invitations", sa.Column("invited_name", sa.String(length=180), nullable=True))
    op.add_column("invitations", sa.Column("invitation_type", sa.String(length=40), server_default="standard", nullable=False))
    op.add_column("invitations", sa.Column("existing_member_id", postgresql.UUID(as_uuid=True), nullable=True))
    op.create_foreign_key(
        "fk_invitations_existing_member_id",
        "invitations",
        "members",
        ["existing_member_id"],
        ["id"],
        ondelete="SET NULL",
    )
    op.create_index("ix_invitations_phone", "invitations", ["phone"])
    op.create_index("ix_invitations_invitation_type", "invitations", ["invitation_type"])
    op.create_index("ix_invitations_existing_member_id", "invitations", ["existing_member_id"])

    # 2. Create existing_member_claims table
    op.create_table(
        "existing_member_claims",
        sa.Column("id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("gym_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("invitation_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("user_id", postgresql.UUID(as_uuid=True), nullable=True),
        sa.Column("member_id", postgresql.UUID(as_uuid=True), nullable=True),
        sa.Column("claimed_name", sa.String(length=180), nullable=False),
        sa.Column("claimed_phone", sa.String(length=40), nullable=False),
        sa.Column("claimed_email", sa.String(length=320), nullable=True),
        sa.Column("membership_plan_id", postgresql.UUID(as_uuid=True), nullable=True),
        sa.Column("original_join_date", sa.Date(), nullable=False),
        sa.Column("claimed_expiry_date", sa.Date(), nullable=False),
        sa.Column("amount_paid_cents", sa.Integer(), server_default="0", nullable=False),
        sa.Column("currency", sa.String(length=3), server_default="USD", nullable=False),
        sa.Column("has_receipt", sa.Boolean(), server_default=sa.text("false"), nullable=False),
        sa.Column("receipt_url", sa.String(length=1000), nullable=True),
        sa.Column("extracted_data", postgresql.JSONB(astext_type=sa.Text()), server_default="{}", nullable=False),
        sa.Column("member_notes", sa.String(length=1000), nullable=True),
        sa.Column("status", sa.String(length=40), server_default="pending_review", nullable=False),
        sa.Column("clarification_notes", sa.String(length=1000), nullable=True),
        sa.Column("rejection_reason", sa.String(length=500), nullable=True),
        sa.Column("verified_plan_id", postgresql.UUID(as_uuid=True), nullable=True),
        sa.Column("verified_join_date", sa.Date(), nullable=True),
        sa.Column("verified_expiry_date", sa.Date(), nullable=True),
        sa.Column("verified_amount_cents", sa.Integer(), nullable=True),
        sa.Column("reviewed_by", postgresql.UUID(as_uuid=True), nullable=True),
        sa.Column("reviewed_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("metadata", postgresql.JSONB(astext_type=sa.Text()), server_default="{}", nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.text("now()"), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), server_default=sa.text("now()"), nullable=False),
        sa.Column("created_by", postgresql.UUID(as_uuid=True), nullable=True),
        sa.Column("updated_by", postgresql.UUID(as_uuid=True), nullable=True),
        sa.Column("is_active", sa.Boolean(), server_default=sa.text("true"), nullable=False),
        sa.ForeignKeyConstraint(["gym_id"], ["gyms.id"], ondelete="CASCADE"),
        sa.ForeignKeyConstraint(["invitation_id"], ["invitations.id"], ondelete="CASCADE"),
        sa.ForeignKeyConstraint(["user_id"], ["users.id"], ondelete="SET NULL"),
        sa.ForeignKeyConstraint(["member_id"], ["members.id"], ondelete="SET NULL"),
        sa.ForeignKeyConstraint(["membership_plan_id"], ["membership_plans.id"], ondelete="SET NULL"),
        sa.ForeignKeyConstraint(["verified_plan_id"], ["membership_plans.id"], ondelete="SET NULL"),
        sa.ForeignKeyConstraint(["reviewed_by"], ["users.id"], ondelete="SET NULL"),
        sa.PrimaryKeyConstraint("id"),
    )
    for col in ("gym_id", "invitation_id", "user_id", "member_id", "claimed_phone", "status", "created_at"):
        op.create_index(f"ix_existing_member_claims_{col}", "existing_member_claims", [col])


def downgrade() -> None:
    op.drop_table("existing_member_claims")
    op.drop_index("ix_invitations_existing_member_id", "invitations")
    op.drop_index("ix_invitations_invitation_type", "invitations")
    op.drop_index("ix_invitations_phone", "invitations")
    op.drop_constraint("fk_invitations_existing_member_id", "invitations", type_="foreignkey")
    op.drop_column("invitations", "existing_member_id")
    op.drop_column("invitations", "invitation_type")
    op.drop_column("invitations", "invited_name")
    op.drop_column("invitations", "phone")

