"""add public website fields to member inquiries

Revision ID: 0022_member_inquiry_website
Revises: 0021_member_inquiries
"""
from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

revision = "0022_member_inquiry_website"
down_revision = "0021_member_inquiries"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("member_inquiries", sa.Column("primary_goal", sa.String(length=80), nullable=True))
    op.add_column("member_inquiries", sa.Column("preferred_contact_time", sa.String(length=40), nullable=True))
    op.add_column("member_inquiries", sa.Column("interested_plan_id", postgresql.UUID(as_uuid=True), nullable=True))
    op.add_column(
        "member_inquiries",
        sa.Column("source", sa.String(length=40), nullable=False, server_default="staff"),
    )
    op.create_foreign_key(
        "fk_member_inquiries_interested_plan_id",
        "member_inquiries",
        "membership_plans",
        ["interested_plan_id"],
        ["id"],
        ondelete="SET NULL",
    )
    op.create_index("ix_member_inquiries_source", "member_inquiries", ["source"])


def downgrade() -> None:
    op.drop_index("ix_member_inquiries_source", table_name="member_inquiries")
    op.drop_constraint("fk_member_inquiries_interested_plan_id", "member_inquiries", type_="foreignkey")
    op.drop_column("member_inquiries", "source")
    op.drop_column("member_inquiries", "interested_plan_id")
    op.drop_column("member_inquiries", "preferred_contact_time")
    op.drop_column("member_inquiries", "primary_goal")
