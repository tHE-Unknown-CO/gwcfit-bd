"""Pydantic V2 schemas for the PulseFit Dynamic Nutrition Engine."""
from __future__ import annotations

from datetime import date as date_type
from typing import Any, Literal
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from app.schemas.common import EnterpriseRead

JsonDict = dict[str, Any]
DietCategory = Literal["Weight Loss", "Muscle Gain", "Maintenance", "Medical", "Custom"]


class MacroSplitSchema(BaseModel):
    """Macro percentage distribution (must sum to ~100%)."""

    model_config = ConfigDict(extra="ignore")

    protein_pct: float = Field(default=30.0, gt=0.0, lt=100.0)
    carbs_pct: float = Field(default=40.0, gt=0.0, lt=100.0)
    fat_pct: float = Field(default=30.0, gt=0.0, lt=100.0)

    @model_validator(mode="after")
    def validate_sum_to_100(self) -> "MacroSplitSchema":
        total = self.protein_pct + self.carbs_pct + self.fat_pct
        if abs(total - 100.0) > 0.5:
            raise ValueError(
                f"Macro split percentages must sum to 100% (got {total:.2f}%)."
            )
        return self


class MacroGramsSchema(BaseModel):
    """Calculated daily macro targets or intake in grams."""

    protein_g: int = Field(ge=0)
    carbs_g: int = Field(ge=0)
    fat_g: int = Field(ge=0)


class BaselineCalculationInput(BaseModel):
    """Explicit biometric inputs for the Mifflin-St Jeor baseline calculator."""

    weight_kg: float = Field(gt=20.0, le=350.0)
    height_cm: float = Field(ge=100.0, le=250.0)
    age_years: float = Field(ge=13.0, le=100.0)
    gender: str | None = Field(default=None, max_length=32)
    activity_multiplier: float = Field(default=1.2, ge=1.0, le=2.5)


class BaselineCalculationResult(BaseModel):
    """Output of the Mifflin-St Jeor BMR and sedentary baseline calculation."""

    bmr_kcal: int = Field(gt=0)
    baseline_target_kcal: int = Field(gt=0)
    activity_multiplier: float = Field(ge=1.0, le=2.5)
    weight_kg: float
    height_cm: float
    age_years: float
    gender_used: Literal["male", "female", "neutral"]
    used_defaults: list[str] = Field(default_factory=list)


class DietPlanTemplateCreate(BaseModel):
    """Create payload for a gym-scoped DietPlanTemplate."""

    name: str = Field(min_length=2, max_length=180)
    category: DietCategory = "Custom"
    base_calories: int = Field(gt=0, le=10000)
    macro_split_json: MacroSplitSchema = Field(default_factory=MacroSplitSchema)
    meals_json: list[JsonDict] = Field(default_factory=list, max_length=30)
    water_target_ml: int = Field(default=3000, ge=500, le=10000)
    is_default: bool = False

    @field_validator("name", mode="before")
    @classmethod
    def strip_name(cls, value: object) -> object:
        return value.strip() if isinstance(value, str) else value


class DietPlanTemplateUpdate(BaseModel):
    """Partial update payload for a gym-scoped DietPlanTemplate."""

    name: str | None = Field(default=None, min_length=2, max_length=180)
    category: DietCategory | None = None
    base_calories: int | None = Field(default=None, gt=0, le=10000)
    macro_split_json: MacroSplitSchema | None = None
    meals_json: list[JsonDict] | None = Field(default=None, max_length=30)
    water_target_ml: int | None = Field(default=None, ge=500, le=10000)
    is_default: bool | None = None

    @field_validator("name", mode="before")
    @classmethod
    def strip_name(cls, value: object) -> object:
        return value.strip() if isinstance(value, str) else value


class DietPlanTemplateRead(EnterpriseRead):
    """Read representation of DietPlanTemplate."""

    model_config = ConfigDict(from_attributes=True)

    gym_id: UUID
    gym_name: str | None = None
    name: str
    category: DietCategory
    base_calories: int
    macro_split_json: JsonDict
    meals_json: list[JsonDict]
    water_target_ml: int
    is_default: bool


class DailyMemberLogRead(EnterpriseRead):
    """Read representation of a member's daily metabolic & hydration log."""

    model_config = ConfigDict(from_attributes=True)

    gym_id: UUID
    member_id: UUID
    diet_plan_template_id: UUID | None = None
    date: date_type
    base_target_kcal: int
    active_burn_kcal: int
    effective_burn_kcal: int
    total_target_kcal: int
    food_logged_kcal: int
    remaining_kcal: int
    water_logged_ml: int
    water_target_ml: int
    macro_split_json: JsonDict
    target_protein_g: int
    target_carbs_g: int
    target_fat_g: int
    logged_protein_g: int
    logged_carbs_g: int
    logged_fat_g: int
    macro_target_locked: bool
    workout_sessions_completed: int


class AutoAssignResult(BaseModel):
    """Summary returned when a default DietPlanTemplate is auto-assigned to a member."""

    member_id: UUID
    gym_id: UUID
    baseline: BaselineCalculationResult
    template_id: UUID
    template_name: str
    template_base_calories: int
    diet_plan_id: UUID
    daily_log_id: UUID | None = None
    assigned_calories: int


class WorkoutNutritionAdjustmentResult(BaseModel):
    """Result of crediting a completed workout's burned calories into today's nutrition allowance."""

    log_id: UUID
    member_id: UUID
    gym_id: UUID
    date: date_type
    workout_burn_added_kcal: int = Field(ge=0)
    base_target_kcal: int = Field(gt=0)
    active_burn_kcal: int = Field(ge=0)
    effective_burn_kcal: int = Field(ge=0)
    previous_total_target_kcal: int = Field(gt=0)
    total_target_kcal: int = Field(gt=0)
    food_logged_kcal: int = Field(ge=0)
    remaining_kcal: int
    macro_target_locked: bool
    water_bonus_added_ml: int = Field(ge=0)
    water_target_ml: int = Field(ge=500)
    water_logged_ml: int = Field(ge=0)
    target_macros: MacroGramsSchema
    workout_sessions_completed: int = Field(ge=0)
