"""Add durable push delivery leases and quiet-hour preferences."""
from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

revision = "0018_notification_delivery"
down_revision = "0017_notification_foundation"
branch_labels = None
depends_on = None


def upgrade():
    op.alter_column("notification_deliveries", "event_id", nullable=True)
    for column in (
        sa.Column("device_hash", sa.String(64)), sa.Column("ticket_id", sa.String(255)),
        sa.Column("attempts", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("available_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.text("now()")),
        sa.Column("lease_token", postgresql.UUID(as_uuid=True)), sa.Column("lease_until", sa.DateTime(timezone=True)),
        sa.Column("lease_action", sa.String(20)), sa.Column("last_error", sa.String(120)),
    ):
        op.add_column("notification_deliveries", column)
    op.create_index("uq_notification_push_device", "notification_deliveries", ["notification_id", "device_hash"],
                    unique=True, postgresql_where=sa.text("channel = 'push' AND notification_id IS NOT NULL"))
    op.create_index("ix_notification_delivery_claim", "notification_deliveries", ["channel", "status", "available_at"])
    op.add_column("notification_preferences", sa.Column("quiet_start", sa.Time()))
    op.add_column("notification_preferences", sa.Column("quiet_end", sa.Time()))
    op.add_column("notification_preferences", sa.Column("timezone", sa.String(80)))


def downgrade():
    raise RuntimeError("Delivery and consent data must be retained; restore a verified backup for rollback.")
