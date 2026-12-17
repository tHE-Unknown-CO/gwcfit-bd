"""Store hashed browser tokens for public membership price access.

Revision ID: 0024_price_access_token
Revises: 0023_visitor_ip_hash
"""
from alembic import op
import sqlalchemy as sa


revision = "0024_price_access_token"
down_revision = "0023_visitor_ip_hash"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("member_inquiries", sa.Column("price_access_token_hash", sa.String(length=64), nullable=True))
    op.create_index("ix_member_inquiries_price_access_token_hash", "member_inquiries", ["price_access_token_hash"])


def downgrade() -> None:
    op.drop_index("ix_member_inquiries_price_access_token_hash", table_name="member_inquiries")
    op.drop_column("member_inquiries", "price_access_token_hash")
