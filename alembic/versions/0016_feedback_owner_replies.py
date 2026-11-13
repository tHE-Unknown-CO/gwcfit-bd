"""add owner replies to gym and trainer feedback

Revision ID: 0016_feedback_owner_replies
Revises: 0015_gym_feedback
"""
from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

revision = "0016_feedback_owner_replies"
down_revision = "0015_gym_feedback"
branch_labels = None
depends_on = None


def upgrade():
    for table in ("gym_feedback", "trainer_feedback"):
        op.add_column(table, sa.Column("owner_reply", sa.String(length=1200), nullable=True))
        op.add_column(table, sa.Column("replied_at", sa.DateTime(timezone=True), nullable=True))
        op.add_column(table, sa.Column("replied_by", postgresql.UUID(as_uuid=True), nullable=True))
        op.create_foreign_key(f"fk_{table}_replied_by_users", table, "users", ["replied_by"], ["id"], ondelete="SET NULL")


def downgrade():
    for table in ("trainer_feedback", "gym_feedback"):
        op.drop_constraint(f"fk_{table}_replied_by_users", table, type_="foreignkey")
        op.drop_column(table, "replied_by")
        op.drop_column(table, "replied_at")
        op.drop_column(table, "owner_reply")
