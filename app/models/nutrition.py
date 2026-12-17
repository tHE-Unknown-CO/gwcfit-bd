"""Dynamic nutrition templates and per-day member metabolic/hydration logs."""
from __future__ import annotations

import uuid
from datetime import date as date_type

from sqlalchemy import Boolean, CheckConstraint, Date, ForeignKey, Index, Integer, String, UniqueConstraint
from sqlalchemy.dialects.postgresql import JSONB, UUID
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.models.base import Base, EnterpriseMixin, TenantMixin


def _default_macro_split() -> dict[str, float]:
    return {"protein_pct": 30.0, "carbs_pct": 40.0, "fat_pct": 30.0}


class DietPlanTemplate(TenantMixin, EnterpriseMixin, Base):
    """Reusable gym-scoped nutrition template eligible for automatic baseline assignment."""

    __tablename__ = "diet_plan_templates"
    __table_args__ = (
        CheckConstraint("base_calories > 0", name="ck_diet_plan_templates_base_calories_pos"),
        CheckConstraint(
            "water_target_ml >= 500 AND water_target_ml <= 10000",
            name="ck_diet_plan_templates_water_target_range",
        ),
        Index("ix_diet_plan_templates_gym_default", "gym_id", "is_default", "is_active"),
    )

    name: Mapped[str] = mapped_column(String(180), nullable=False)
    category: Mapped[str] = mapped_column(
        String(40),
        nullable=False,
        default="Custom",
        server_default="Custom",
    )
    base_calories: Mapped[int] = mapped_column(Integer, nullable=False)
    macro_split_json: Mapped[dict] = mapped_column(
        JSONB,
        nullable=False,
        default=_default_macro_split,
    )
    meals_json: Mapped[list[dict]] = mapped_column(
        JSONB,
        nullable=False,
        default=list,
    )
    water_target_ml: Mapped[int] = mapped_column(
        Integer,
        nullable=False,
        default=3000,
        server_default="3000",
    )
    is_default: Mapped[bool] = mapped_column(
        Boolean,
        nullable=False,
        default=False,
        server_default="false",
    )


class DailyMemberLog(TenantMixin, EnterpriseMixin, Base):
    """Per-member, gym-local-day dynamic nutrition, workout burn, and hydration log."""

    __tablename__ = "daily_member_logs"
    __table_args__ = (
        UniqueConstraint("member_id", "date", name="uq_daily_member_logs_member_date"),
        Index("ix_daily_member_logs_gym_member_date", "gym_id", "member_id", "date"),
        CheckConstraint("base_target_kcal > 0", name="ck_daily_member_logs_base_kcal_pos"),
        CheckConstraint("active_burn_kcal >= 0", name="ck_daily_member_logs_active_burn_nonneg"),
        CheckConstraint("food_logged_kcal >= 0", name="ck_daily_member_logs_food_logged_nonneg"),
        CheckConstraint("water_logged_ml >= 0", name="ck_daily_member_logs_water_logged_nonneg"),
        CheckConstraint("water_target_ml >= 500", name="ck_daily_member_logs_water_target_min"),
    )

    member_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("members.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    diet_plan_template_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("diet_plan_templates.id", ondelete="SET NULL"),
        nullable=True,
    )
    date: Mapped[date_type] = mapped_column(Date, nullable=False)
    base_target_kcal: Mapped[int] = mapped_column(
        Integer,
        nullable=False,
        default=2000,
        server_default="2000",
    )
    active_burn_kcal: Mapped[int] = mapped_column(
        Integer,
        nullable=False,
        default=0,
        server_default="0",
    )
    food_logged_kcal: Mapped[int] = mapped_column(
        Integer,
        nullable=False,
        default=0,
        server_default="0",
    )
    water_logged_ml: Mapped[int] = mapped_column(
        Integer,
        nullable=False,
        default=0,
        server_default="0",
    )
    water_target_ml: Mapped[int] = mapped_column(
        Integer,
        nullable=False,
        default=3000,
        server_default="3000",
    )
    macro_split_json: Mapped[dict] = mapped_column(
        JSONB,
        nullable=False,
        default=_default_macro_split,
    )
    target_protein_g: Mapped[int] = mapped_column(Integer, nullable=False, default=150, server_default="150")
    target_carbs_g: Mapped[int] = mapped_column(Integer, nullable=False, default=200, server_default="200")
    target_fat_g: Mapped[int] = mapped_column(Integer, nullable=False, default=67, server_default="67")
    logged_protein_g: Mapped[int] = mapped_column(Integer, nullable=False, default=0, server_default="0")
    logged_carbs_g: Mapped[int] = mapped_column(Integer, nullable=False, default=0, server_default="0")
    logged_fat_g: Mapped[int] = mapped_column(Integer, nullable=False, default=0, server_default="0")
    macro_target_locked: Mapped[bool] = mapped_column(
        Boolean,
        nullable=False,
        default=False,
        server_default="false",
    )
    workout_sessions_completed: Mapped[int] = mapped_column(
        Integer,
        nullable=False,
        default=0,
        server_default="0",
    )

    member = relationship("Member", foreign_keys=[member_id])
    diet_plan_template = relationship("DietPlanTemplate", foreign_keys=[diet_plan_template_id])

    @property
    def effective_burn_kcal(self) -> int:
        if self.macro_target_locked:
            return 0
        return max(0, int(self.active_burn_kcal or 0))

    @property
    def total_target_kcal(self) -> int:
        return max(0, int(self.base_target_kcal or 0)) + self.effective_burn_kcal

    @property
    def remaining_kcal(self) -> int:
        return self.total_target_kcal - max(0, int(self.food_logged_kcal or 0))
