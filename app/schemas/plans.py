from datetime import date
from typing import Literal
from uuid import UUID

from pydantic import BaseModel, Field, field_validator, model_validator

from app.schemas.common import EnterpriseRead
from app.schemas.currency import normalize_currency_code


class MembershipPlanCreate(BaseModel):
    name: str = Field(min_length=2, max_length=160)
    description: str | None = Field(default=None, max_length=800)
    daily_visit_limit: int = Field(default=4, ge=1, le=24)
    duration_days: int = Field(gt=0)
    price_cents: int = Field(ge=0)
    currency: str = Field(default="USD", min_length=3, max_length=3)
    features: list[str] = Field(default_factory=list)

    @field_validator("currency", mode="before")
    @classmethod
    def normalize_currency(cls, value: object) -> str:
        return normalize_currency_code(value)


class MembershipPlanUpdate(BaseModel):
    name: str | None = Field(default=None, min_length=2, max_length=160)
    description: str | None = Field(default=None, max_length=800)
    daily_visit_limit: int | None = Field(default=None, ge=1, le=24)
    duration_days: int | None = Field(default=None, gt=0)
    price_cents: int | None = Field(default=None, ge=0)
    currency: str | None = Field(default=None, min_length=3, max_length=3)
    features: list[str] | None = None

    @field_validator("currency", mode="before")
    @classmethod
    def normalize_currency(cls, value: object) -> str:
        return normalize_currency_code(value)


class MembershipPlanRead(EnterpriseRead):
    gym_id: UUID
    gym_name: str | None = None
    name: str
    description: str | None
    daily_visit_limit: int
    duration_days: int
    price_cents: int
    currency: str
    features: list[str]


class WorkoutPlanCreate(BaseModel):
    member_id: UUID
    trainer_id: UUID | None = None
    title: str = Field(min_length=2, max_length=180)
    goal: str = Field(min_length=2, max_length=120)
    level: str = Field(min_length=2, max_length=80)
    starts_at: date | None = None
    ends_at: date | None = None
    sessions: list[dict] = Field(default_factory=list)


class WorkoutPlanUpdate(BaseModel):
    trainer_id: UUID | None = None
    title: str | None = Field(default=None, min_length=2, max_length=180)
    goal: str | None = Field(default=None, min_length=2, max_length=120)
    level: str | None = Field(default=None, min_length=2, max_length=80)
    starts_at: date | None = None
    ends_at: date | None = None
    sessions: list[dict] | None = None


class WorkoutPlanRead(EnterpriseRead):
    gym_id: UUID
    gym_name: str | None = None
    member_id: UUID
    member_name: str | None = None
    trainer_id: UUID | None
    trainer_name: str | None = None
    title: str
    goal: str
    level: str
    starts_at: date | None
    ends_at: date | None
    sessions: list[dict]


WeekdayName = Literal[
    "Monday",
    "Tuesday",
    "Wednesday",
    "Thursday",
    "Friday",
    "Saturday",
    "Sunday",
]


class DefaultWorkoutExerciseRead(BaseModel):
    slug: str
    name: str
    group: str
    sets: int
    reps: str
    rest: str
    equipment: str
    focus: str


class DefaultWorkoutTemplateRead(BaseModel):
    key: str
    title: str
    category: str
    goal: str
    level: str
    duration_minutes: int
    trainer_notes: str
    exercise_count: int
    default_days: list[str] = Field(default_factory=list)
    program_keys: list[str] = Field(default_factory=list)
    exercises: list[DefaultWorkoutExerciseRead] = Field(default_factory=list)


class DefaultWeeklyProgramRead(BaseModel):
    program_key: str
    name: str
    subtitle: str
    repeat_frequency_label: str
    sessions_per_week: int
    recommended_for: str
    workout_types: list[str] = Field(default_factory=list)
    schedule_by_day: dict[str, str | None] = Field(default_factory=dict)


class DefaultWorkoutCatalogRead(BaseModel):
    workouts: list[DefaultWorkoutTemplateRead] = Field(default_factory=list)
    programs: list[DefaultWeeklyProgramRead] = Field(default_factory=list)
    weekdays: list[str] = Field(default_factory=list)


class DayWiseWorkoutAssignCreate(BaseModel):
    member_id: UUID
    trainer_id: UUID | None = None
    workout_key: str = Field(min_length=2, max_length=40)
    days: list[WeekdayName] = Field(default_factory=list, max_length=7)
    specific_dates: list[date] = Field(default_factory=list, max_length=60)
    title: str | None = Field(default=None, max_length=180)
    level: str | None = Field(default=None, max_length=80)
    starts_at: date | None = None
    ends_at: date | None = None
    notes: str | None = Field(default=None, max_length=1000)

    @model_validator(mode="after")
    def validate_schedule_targets(self) -> "DayWiseWorkoutAssignCreate":
        if not self.days and not self.specific_dates:
            raise ValueError("Provide at least one weekday in `days` or one calendar date in `specific_dates`.")
        if self.starts_at is not None and self.ends_at is not None and self.ends_at < self.starts_at:
            raise ValueError("ends_at must be on or after starts_at.")
        return self


class WeeklyProgramAssignCreate(BaseModel):
    member_id: UUID
    trainer_id: UUID | None = None
    program_key: Literal["body_part_1x", "ppl_2x", "upper_lower_2x", "full_body_3x"]
    starts_at: date | None = None
    ends_at: date | None = None

    @model_validator(mode="after")
    def validate_date_range(self) -> "WeeklyProgramAssignCreate":
        if self.starts_at is not None and self.ends_at is not None and self.ends_at < self.starts_at:
            raise ValueError("ends_at must be on or after starts_at.")
        return self


class DietPlanCreate(BaseModel):
    member_id: UUID
    trainer_id: UUID | None = None
    title: str = Field(min_length=2, max_length=180)
    category: Literal["Weight Loss", "Muscle Gain", "Maintenance", "Medical", "Custom"] = "Custom"
    calories_per_day: int = Field(gt=0)
    starts_at: date | None = None
    ends_at: date | None = None
    meals: list[dict] = Field(default_factory=list)


class DietPlanUpdate(BaseModel):
    trainer_id: UUID | None = None
    title: str | None = Field(default=None, min_length=2, max_length=180)
    category: Literal["Weight Loss", "Muscle Gain", "Maintenance", "Medical", "Custom"] | None = None
    calories_per_day: int | None = Field(default=None, gt=0)
    starts_at: date | None = None
    ends_at: date | None = None
    meals: list[dict] | None = None


class DietPlanRead(EnterpriseRead):
    gym_id: UUID
    gym_name: str | None = None
    member_id: UUID
    member_name: str | None = None
    trainer_id: UUID | None
    trainer_name: str | None = None
    title: str
    category: Literal["Weight Loss", "Muscle Gain", "Maintenance", "Medical", "Custom"]
    calories_per_day: int
    starts_at: date | None
    ends_at: date | None
    meals: list[dict]


class GenerateWorkoutDietPlanCreate(BaseModel):
    member_id: UUID
    trainer_id: UUID | None = None
    workout_key: str | None = Field(default=None, max_length=40)
    target_date: date | None = None
    starts_at: date | None = None
    ends_at: date | None = None
    title: str | None = Field(default=None, max_length=180)
    calories_per_day: int | None = Field(default=None, gt=0, le=10000)

    @model_validator(mode="after")
    def validate_date_range(self) -> "GenerateWorkoutDietPlanCreate":
        if self.starts_at is not None and self.ends_at is not None and self.ends_at < self.starts_at:
            raise ValueError("ends_at must be on or after starts_at.")
        return self
