"""add gym-scoped member inquiries

Revision ID: 0021_member_inquiries
Revises: 0020_existing_member_onboarding
"""
from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

revision = "0021_member_inquiries"
down_revision = "0020_existing_member_onboarding"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "member_inquiries",
        sa.Column("id", postgresql.UUID(as_uuid=True), primary_key=True, nullable=False),
        sa.Column("gym_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("full_name", sa.String(length=180), nullable=False),
        sa.Column("email", sa.String(length=320), nullable=True),
        sa.Column("phone", sa.String(length=40), nullable=True),
        sa.Column("message", sa.Text(), nullable=True),
        sa.Column("status", sa.String(length=32), nullable=False, server_default="new"),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.text("now()")),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.text("now()")),
        sa.Column("created_by", postgresql.UUID(as_uuid=True), nullable=True),
        sa.Column("updated_by", postgresql.UUID(as_uuid=True), nullable=True),
        sa.Column("is_active", sa.Boolean(), nullable=False, server_default=sa.text("true")),
        sa.ForeignKeyConstraint(["gym_id"], ["gyms.id"], ondelete="CASCADE"),
    )
    for column in ("gym_id", "email", "phone", "status", "created_at"):
        op.create_index(f"ix_member_inquiries_{column}", "member_inquiries", [column])


def downgrade() -> None:
    for column in ("created_at", "status", "phone", "email", "gym_id"):
        op.drop_index(f"ix_member_inquiries_{column}", table_name="member_inquiries")
    op.drop_table("member_inquiries")
