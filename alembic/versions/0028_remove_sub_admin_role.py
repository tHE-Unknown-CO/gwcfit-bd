"""Remove sub_admin role and deactivate legacy sub_admin accounts/invitations.

Revision ID: 0028_remove_sub_admin_role
Revises: 0027_dynamic_nutrition_engine
"""
from alembic import op
import sqlalchemy as sa

revision = "0028_remove_sub_admin_role"
down_revision = "0027_dynamic_nutrition_engine"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute(
        sa.text(
            """
            DELETE FROM user_permissions
            WHERE user_id IN (SELECT id FROM users WHERE role = 'sub_admin')
            """
        )
    )
    op.execute(
        sa.text(
            """
            UPDATE users
            SET is_active = false,
                refresh_token_hash = NULL,
                updated_at = now()
            WHERE role = 'sub_admin'
            """
        )
    )
    op.execute(
        sa.text(
            """
            UPDATE invitations
            SET status = 'revoked',
                is_active = false,
                updated_at = now()
            WHERE role = 'sub_admin' AND is_active = true
            """
        )
    )
    op.execute(
        sa.text(
            """
            UPDATE roles
            SET is_active = false,
                updated_at = now()
            WHERE name = 'sub_admin' AND is_active = true
            """
        )
    )


def downgrade() -> None:
    # Deactivated sub_admin accounts and revoked invitations are intentionally not restored automatically.
    pass
