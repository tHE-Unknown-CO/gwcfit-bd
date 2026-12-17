"""store a keyed public visitor fingerprint for plan-price access

Revision ID: 0023_visitor_ip_hash
Revises: 0022_member_inquiry_website
"""
from alembic import op
import sqlalchemy as sa

revision = "0023_visitor_ip_hash"
down_revision = "0022_member_inquiry_website"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("member_inquiries", sa.Column("visitor_ip_hash", sa.String(length=64), nullable=True))
    op.create_index("ix_member_inquiries_visitor_ip_hash", "member_inquiries", ["visitor_ip_hash"])


def downgrade() -> None:
    op.drop_index("ix_member_inquiries_visitor_ip_hash", table_name="member_inquiries")
    op.drop_column("member_inquiries", "visitor_ip_hash")
