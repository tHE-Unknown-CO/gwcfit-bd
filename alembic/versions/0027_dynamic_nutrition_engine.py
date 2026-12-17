"""Add dynamic nutrition engine tables (diet_plan_templates, daily_member_logs) and diet_plans template linkage.

Revision ID: 0027_dynamic_nutrition_engine
Revises: 0026_attendance_nfc_qr
"""
from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

revision = "0027_dynamic_nutrition_engine"
down_revision = "0026_attendance_nfc_qr"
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


def _ensure_index(inspector, table: str, name: str, columns: list[str], *, unique: bool = False) -> None:
    existing = {idx["name"] for idx in inspector.get_indexes(table)}
    if name in existing:
        return
    op.create_index(name, table, columns, unique=unique)


def upgrade() -> None:
    bind = op.get_bind()
    inspector = sa.inspect(bind)

    # 1. diet_plan_templates
    if not inspector.has_table("diet_plan_templates"):
        op.create_table(
            "diet_plan_templates",
            *_tenant_enterprise_columns(),
            sa.Column("name", sa.String(length=180), nullable=False),
            sa.Column("category", sa.String(length=40), server_default="Custom", nullable=False),
            sa.Column("base_calories", sa.Integer(), nullable=False),
            sa.Column(
                "macro_split_json",
                postgresql.JSONB(astext_type=sa.Text()),
                server_default=sa.text("'{\"protein_pct\": 30, \"carbs_pct\": 40, \"fat_pct\": 30}'::jsonb"),
                nullable=False,
            ),
            sa.Column(
                "meals_json",
                postgresql.JSONB(astext_type=sa.Text()),
                server_default=sa.text("'[]'::jsonb"),
                nullable=False,
            ),
            sa.Column("water_target_ml", sa.Integer(), server_default="3000", nullable=False),
            sa.Column("is_default", sa.Boolean(), server_default=sa.text("false"), nullable=False),
            sa.CheckConstraint("base_calories > 0", name="ck_diet_plan_templates_base_calories_pos"),
            sa.CheckConstraint(
                "water_target_ml >= 500 AND water_target_ml <= 10000",
                name="ck_diet_plan_templates_water_target_range",
            ),
        )
    inspector = sa.inspect(bind)
    _ensure_index(inspector, "diet_plan_templates", "ix_diet_plan_templates_gym_id", ["gym_id"])
    _ensure_index(
        inspector,
        "diet_plan_templates",
        "ix_diet_plan_templates_gym_default",
        ["gym_id", "is_default", "is_active"],
    )

    # 2. daily_member_logs
    if not inspector.has_table("daily_member_logs"):
        op.create_table(
            "daily_member_logs",
            *_tenant_enterprise_columns(),
            sa.Column(
                "member_id",
                postgresql.UUID(as_uuid=True),
                sa.ForeignKey("members.id", ondelete="CASCADE"),
                nullable=False,
            ),
            sa.Column(
                "diet_plan_template_id",
                postgresql.UUID(as_uuid=True),
                sa.ForeignKey("diet_plan_templates.id", ondelete="SET NULL"),
                nullable=True,
            ),
            sa.Column("date", sa.Date(), nullable=False),
            sa.Column("base_target_kcal", sa.Integer(), server_default="2000", nullable=False),
            sa.Column("active_burn_kcal", sa.Integer(), server_default="0", nullable=False),
            sa.Column("food_logged_kcal", sa.Integer(), server_default="0", nullable=False),
            sa.Column("water_logged_ml", sa.Integer(), server_default="0", nullable=False),
            sa.Column("water_target_ml", sa.Integer(), server_default="3000", nullable=False),
            sa.Column(
                "macro_split_json",
                postgresql.JSONB(astext_type=sa.Text()),
                server_default=sa.text("'{\"protein_pct\": 30, \"carbs_pct\": 40, \"fat_pct\": 30}'::jsonb"),
                nullable=False,
            ),
            sa.Column("target_protein_g", sa.Integer(), server_default="150", nullable=False),
            sa.Column("target_carbs_g", sa.Integer(), server_default="200", nullable=False),
            sa.Column("target_fat_g", sa.Integer(), server_default="67", nullable=False),
            sa.Column("logged_protein_g", sa.Integer(), server_default="0", nullable=False),
            sa.Column("logged_carbs_g", sa.Integer(), server_default="0", nullable=False),
            sa.Column("logged_fat_g", sa.Integer(), server_default="0", nullable=False),
            sa.Column("macro_target_locked", sa.Boolean(), server_default=sa.text("false"), nullable=False),
            sa.Column("workout_sessions_completed", sa.Integer(), server_default="0", nullable=False),
            sa.UniqueConstraint("member_id", "date", name="uq_daily_member_logs_member_date"),
            sa.CheckConstraint("base_target_kcal > 0", name="ck_daily_member_logs_base_kcal_pos"),
            sa.CheckConstraint("active_burn_kcal >= 0", name="ck_daily_member_logs_active_burn_nonneg"),
            sa.CheckConstraint("food_logged_kcal >= 0", name="ck_daily_member_logs_food_logged_nonneg"),
            sa.CheckConstraint("water_logged_ml >= 0", name="ck_daily_member_logs_water_logged_nonneg"),
            sa.CheckConstraint("water_target_ml >= 500", name="ck_daily_member_logs_water_target_min"),
        )
    inspector = sa.inspect(bind)
    _ensure_index(inspector, "daily_member_logs", "ix_daily_member_logs_gym_id", ["gym_id"])
    _ensure_index(inspector, "daily_member_logs", "ix_daily_member_logs_member_id", ["member_id"])
    _ensure_index(
        inspector,
        "daily_member_logs",
        "ix_daily_member_logs_gym_member_date",
        ["gym_id", "member_id", "date"],
    )

    # 3. Optional template linkage + macro_split_json on existing diet_plans table
    if inspector.has_table("diet_plans"):
        diet_cols = {col["name"] for col in inspector.get_columns("diet_plans")}
        if "template_id" not in diet_cols:
            op.add_column(
                "diet_plans",
                sa.Column(
                    "template_id",
                    postgresql.UUID(as_uuid=True),
                    sa.ForeignKey("diet_plan_templates.id", ondelete="SET NULL"),
                    nullable=True,
                ),
            )
        if "macro_split_json" not in diet_cols:
            op.add_column(
                "diet_plans",
                sa.Column("macro_split_json", postgresql.JSONB(astext_type=sa.Text()), nullable=True),
            )


def downgrade() -> None:
    bind = op.get_bind()
    inspector = sa.inspect(bind)

    if inspector.has_table("diet_plans"):
        diet_cols = {col["name"] for col in inspector.get_columns("diet_plans")}
        if "macro_split_json" in diet_cols:
            op.drop_column("diet_plans", "macro_split_json")
        if "template_id" in diet_cols:
            op.drop_column("diet_plans", "template_id")

    if inspector.has_table("daily_member_logs"):
        op.drop_table("daily_member_logs")

    if inspector.has_table("diet_plan_templates"):
        op.drop_table("diet_plan_templates")
