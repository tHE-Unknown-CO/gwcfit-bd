"""Add a durable notification outbox and preference storage.

Revision ID: 0017_notification_foundation
Revises: 0016_feedback_owner_replies
"""
from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

revision = "0017_notification_foundation"
down_revision = "0016_feedback_owner_replies"
branch_labels = None
depends_on = None


def audit_columns():
    return [sa.Column("id", postgresql.UUID(as_uuid=True), primary_key=True),
            sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.text("now()"), nullable=False),
            sa.Column("updated_at", sa.DateTime(timezone=True), server_default=sa.text("now()"), nullable=False),
            sa.Column("created_by", postgresql.UUID(as_uuid=True)),
            sa.Column("updated_by", postgresql.UUID(as_uuid=True)),
            sa.Column("is_active", sa.Boolean(), nullable=False, server_default=sa.text("true"))]


def upgrade():
    op.create_table("notification_events", *audit_columns(),
        sa.Column("event_key", sa.String(255), nullable=False, unique=True),
        sa.Column("gym_id", postgresql.UUID(as_uuid=True), sa.ForeignKey("gyms.id")),
        sa.Column("event_type", sa.String(100), nullable=False),
        sa.Column("data", postgresql.JSONB(), nullable=False),
        sa.Column("status", sa.String(24), nullable=False, server_default="pending"),
        sa.Column("attempts", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("available_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.text("now()")),
        sa.Column("last_error", sa.String(120)))
    op.create_index("ix_notification_events_pending", "notification_events", ["status", "available_at"])
    op.create_table("notification_deliveries", *audit_columns(),
        sa.Column("event_id", postgresql.UUID(as_uuid=True), sa.ForeignKey("notification_events.id"), nullable=False),
        sa.Column("user_id", postgresql.UUID(as_uuid=True), sa.ForeignKey("users.id"), nullable=False),
        sa.Column("notification_id", postgresql.UUID(as_uuid=True), sa.ForeignKey("notifications.id", ondelete="SET NULL")),
        sa.Column("channel", sa.String(40), nullable=False),
        sa.Column("status", sa.String(24), nullable=False),
        sa.UniqueConstraint("event_id", "user_id", "channel", name="uq_notification_event_recipient_channel"))
    op.create_table("notification_preferences", *audit_columns(),
        sa.Column("user_id", postgresql.UUID(as_uuid=True), sa.ForeignKey("users.id"), nullable=False),
        sa.Column("category", sa.String(80), nullable=False),
        sa.Column("channel", sa.String(40), nullable=False),
        sa.Column("enabled", sa.Boolean(), nullable=False, server_default=sa.text("false")),
        sa.Column("consent_at", sa.DateTime(timezone=True)),
        sa.Column("consent_version", sa.String(80)),
        sa.UniqueConstraint("user_id", "category", "channel", name="uq_notification_preference"))


def downgrade():
    raise RuntimeError("Notification outbox data must be retained; restore a verified backup for rollback.")
