from datetime import date, datetime
from typing import Any, Literal
from uuid import UUID

from pydantic import BaseModel, Field, field_validator


JsonDict = dict[str, Any]


class MemberProfileUpdate(BaseModel):
    phone: str | None = Field(default=None, max_length=40)
    gender: str | None = Field(default=None, max_length=20)
    address: str | None = Field(default=None, max_length=500)
    emergency_contact: JsonDict | None = None
    height: float | None = Field(default=None, ge=0)
    weight: float | None = Field(default=None, ge=0)
    fitness_goal: str | None = Field(default=None, max_length=240)
    profile_photo: str | None = Field(default=None, max_length=800)

    @field_validator("gender")
    @classmethod
    def _normalize_gender(cls, value: str | None) -> str | None:
        if value is None:
            return None
        raw = str(value).strip().lower()
        if not raw:
            return None
        if raw in {"male", "m", "man"}:
            return "Male"
        if raw in {"female", "f", "woman"}:
            return "Female"
        raise ValueError("Gender must be either Male or Female.")


class MemberProfileRead(BaseModel):
    member_uuid: UUID
    member_name: str
    member_code: str
    email: str | None
    phone: str | None
    gender: str | None = None
    date_of_birth: date | str | None = None
    address: str | None = None
    emergency_contact: JsonDict
    height: float | None = None
    weight: float | None = None
    bmi: float | None = None
    fitness_goal: str | None = None
    medical_conditions: str | list[str] | None = None
    profile_photo: str | None = None
    trainer_uuid: UUID | None = None
    trainer_name: str | None = None
    gym_uuid: UUID
    gym_name: str | None = None
    membership_plan_uuid: UUID | None = None
    membership_plan_name: str | None = None
    membership_status: str
    workout_source: str | None = None
    active_workout_program_name: str | None = None
    today_workout_title: str | None = None
    weekly_workout_repeat_rule: str | None = None


class MemberMembershipHistoryItem(BaseModel):
    membership_uuid: UUID
    membership_plan_uuid: UUID | None = None
    membership_plan_name: str | None = None
    start_date: date | None = None
    expiry_date: date | None = None
    status: str
    amount_cents: int | None = None
    currency: str | None = None
    paid_at: datetime | None = None


class MemberAvailablePlan(BaseModel):
    plan_uuid: UUID
    name: str
    description: str | None = None
    daily_visit_limit: int = 4
    duration_days: int
    price_cents: int
    currency: str
    benefits: list[str] = Field(default_factory=list)


class MemberMembershipRead(BaseModel):
    membership_uuid: UUID
    member_uuid: UUID
    member_name: str
    gym_uuid: UUID
    gym_name: str | None = None
    membership_plan_uuid: UUID | None = None
    membership_plan_name: str | None = None
    plan_description: str | None = None
    plan_daily_visit_limit: int | None = None
    plan_price_cents: int
    plan_currency: str
    plan_duration_days: int | None = None
    start_date: date | None = None
    expiry_date: date | None = None
    status: str
    days_remaining: int
    renewal_reminder: str
    benefits: list[str]
    available_plans: list[MemberAvailablePlan] = Field(default_factory=list)
    history: list[MemberMembershipHistoryItem]


class MemberPaymentRead(BaseModel):
    payment_uuid: UUID
    gym_uuid: UUID
    gym_name: str | None = None
    member_uuid: UUID
    member_name: str
    membership_plan_uuid: UUID | None = None
    membership_plan_name: str | None = None
    amount_cents: int
    paid_amount_cents: int
    due_amount_cents: int
    currency: str
    payment_method: str
    payment_date: datetime | None = None
    invoice_number: str | None = None
    receipt_url: str | None = None
    status: str


class MemberAttendanceRecord(BaseModel):
    attendance_uuid: UUID
    gym_uuid: UUID
    gym_name: str | None = None
    member_uuid: UUID
    member_name: str
    trainer_uuid: UUID | None = None
    trainer_name: str | None = None
    check_in_at: datetime
    check_out_at: datetime | None = None
    source: str
    verification_method: str | None = None
    status: str
    notes: str | None = None


class MemberAttendanceSummary(BaseModel):
    today_status: str
    today_visit_count: int
    daily_visit_limit: int
    can_check_in: bool
    can_check_out: bool
    monthly_attendance_count: int
    attendance_percentage: float
    missed_days: int
    history: list[MemberAttendanceRecord]


class MemberAttendanceQrToken(BaseModel):
    token: str
    action: str
    expires_in_seconds: int


class MemberWorkoutWarmupFormulaStep(BaseModel):
    step: str
    title: str
    duration: str
    description: str
    svg_icon: str


class MemberWorkoutWarmupExercise(BaseModel):
    name: str
    phase: str
    prescription: str
    cue: str
    slug: str
    gender: str = "Male"
    image: str
    svg_icon: str
    duration_seconds: int = 90


class MemberWorkoutWarmup(BaseModel):
    profile_key: str
    title: str
    workout_match_label: str
    focus_areas: str
    duration_minutes: int
    svg_icon: str
    formula_steps: list[MemberWorkoutWarmupFormulaStep] = Field(default_factory=list)
    exercises: list[MemberWorkoutWarmupExercise] = Field(default_factory=list)


class MemberWorkoutRead(BaseModel):
    workout_plan_uuid: UUID
    workout_plan_name: str
    gym_uuid: UUID
    gym_name: str | None = None
    member_uuid: UUID
    member_name: str
    trainer_uuid: UUID | None = None
    trainer_name: str | None = None
    goal: str
    level: str
    starts_at: date | None = None
    ends_at: date | None = None
    today_workout: JsonDict | None = None
    weekly_plan: list[JsonDict]
    sessions: list[JsonDict]
    completion_status: str
    completed_workouts: int
    missed_workouts: int
    weekly_consistency: float
    is_assigned_today: bool = True
    completed_today: bool = False
    today_duration_minutes: int = 0
    today_completed_duration_minutes: int = 0
    today_calories_kcal: int = 0
    today_completed_calories_kcal: int = 0
    monthly_consistency: float = 0.0
    monthly_completed_days: int = 0
    monthly_target_days: int = 0
    monthly_month_label: str | None = None
    personal_records: list[JsonDict]
    trainer_notes: str | None = None
    category: str | None = None
    is_default_plan: bool = False
    workout_source: str = "trainer"
    workout_type: str | None = None
    program_key: str | None = None
    program_name: str | None = None
    scheduled_days: list[str] = Field(default_factory=list)
    weekly_frequency: int = 1
    completed_this_week: int = 0
    cycle_completed_sessions: int = 0
    cycle_total_sessions: int = 0
    cycle_completed_weeks: int = 0
    repeat_summary: str | None = None
    warmup: MemberWorkoutWarmup | None = None


class DefaultWorkoutDaySlot(BaseModel):
    workout_date: date | None = None
    date_label: str | None = None
    day: str
    short_day: str
    source: Literal["trainer", "default", "rest", "expired"] = "default"
    assignment_scope: Literal["date", "week", "recurring", "default", "rest", "expired"] = "default"
    is_rest_day: bool = False
    is_today: bool = False
    is_past: bool = False
    is_subscription_valid: bool = True
    workout_key: str | None = None
    workout_plan_uuid: UUID | None = None
    workout_title: str
    focus: str
    trainer_name: str | None = None
    duration_minutes: int = 0
    weekly_frequency: int = 0
    occurrence_index: int = 0
    completed_this_week: bool = False


class UpcomingWorkoutDaySlot(BaseModel):
    workout_date: date
    day: str
    short_day: str
    date_label: str
    relative_label: str | None = None
    week_index: int = 0
    week_label: str
    source: Literal["trainer", "default", "rest"] = "default"
    assignment_scope: Literal["date", "week", "recurring", "default", "rest"] = "default"
    is_today: bool = False
    is_rest_day: bool = False
    is_subscription_valid: bool = True
    workout_key: str | None = None
    workout_plan_uuid: UUID | None = None
    workout_title: str
    focus: str
    trainer_name: str | None = None
    duration_minutes: int = 0
    exercise_count: int = 0
    completed: bool = False


class DefaultWorkoutProgramOption(BaseModel):
    program_key: str
    name: str
    subtitle: str
    repeat_frequency_label: str
    sessions_per_week: int
    workout_types: list[str] = Field(default_factory=list)
    recommended_for: str
    is_selected: bool = False
    is_recommended: bool = False


class MemberWorkoutScheduleOverview(BaseModel):
    source: Literal["trainer", "default", "hybrid"]
    has_trainer_workouts: bool
    active_program_key: str | None = None
    active_program_name: str | None = None
    selection_reason: str | None = None
    repeat_rule: str
    week_offset: int = 0
    max_week_offset: int = 0
    week_start: date
    week_end: date
    next_repeat_date: date
    subscription_start_date: date | None = None
    subscription_end_date: date | None = None
    subscription_status: str = "active"
    subscription_days_remaining: int = 0
    completed_sessions_this_week: int
    total_sessions_per_week: int
    week_cycle_completed: bool
    completed_cycles_total: int
    today_workout_uuid: UUID | None = None
    today_workout_title: str | None = None
    weekly_schedule: list[DefaultWorkoutDaySlot] = Field(default_factory=list)
    upcoming_days_total: int = 0
    upcoming_trainer_days: int = 0
    upcoming_default_days: int = 0
    upcoming_days: list[UpcomingWorkoutDaySlot] = Field(default_factory=list)
    available_programs: list[DefaultWorkoutProgramOption] = Field(default_factory=list)


class DefaultWorkoutProgramSelect(BaseModel):
    program_key: Literal["body_part_1x", "ppl_2x", "upper_lower_2x", "full_body_3x"] | None = None


class MemberWorkoutComplete(BaseModel):
    notes: str | None = Field(default=None, max_length=1000)
    exercises: list[JsonDict] = Field(default_factory=list)
    duration_minutes: int | None = Field(default=None, ge=0, le=600)
    calories_burned: int | None = Field(default=None, ge=0, le=5000)


class MemberMealPlanRead(BaseModel):
    meal_plan_uuid: UUID
    meal_plan_name: str
    gym_uuid: UUID
    gym_name: str | None = None
    member_uuid: UUID
    member_name: str
    trainer_uuid: UUID | None = None
    trainer_name: str | None = None
    calories_per_day: int
    category: str | None = None
    starts_at: date | None = None
    ends_at: date | None = None
    today_meal_plan: JsonDict | None = None
    meals: list[JsonDict]
    water_target_ml: int | None = None
    water_intake_ml: int = 0
    trainer_notes: str | None = None
    completion_status: str
    is_default_plan: bool = False
    meal_source: str = "trainer"
    target_date: date | None = None
    day_name: str | None = None
    matched_workout_title: str | None = None
    matched_workout_source: str | None = None
    matched_workout_profile: str | None = None
    macro_split: JsonDict | None = None
    base_target_kcal: int | None = None
    active_burn_kcal: int = 0
    total_target_kcal: int | None = None
    food_logged_kcal: int = 0
    target_protein_g: int | None = None
    target_carbs_g: int | None = None
    target_fat_g: int | None = None
    macro_target_locked: bool = False


class MemberMealPlanCreate(BaseModel):
    title: str = Field(min_length=2, max_length=180)
    calories_per_day: int = Field(gt=0, le=100000)
    meals: list[JsonDict] = Field(default_factory=list, max_length=30)

    @field_validator("title", mode="before")
    @classmethod
    def trim_title(cls, value: object) -> object:
        return value.strip() if isinstance(value, str) else value


class MemberMealComplete(BaseModel):
    notes: str | None = Field(default=None, max_length=1000)
    water_ml: int | None = Field(default=None, ge=0, le=10000)
    extra_meal: JsonDict | None = None
    target_date: date | None = None


class MemberNutritionDaySlot(BaseModel):
    date: date
    day: str
    short_day: str
    date_label: str
    is_today: bool = False
    is_selected: bool = False
    is_rest_day: bool = False
    workout_key: str | None = None
    workout_title: str
    workout_source: str
    workout_profile: str
    meal_source: str
    is_default_plan: bool = False
    meal_plan_uuid: UUID
    meal_plan_name: str
    calories_target: int
    water_target_ml: int
    completed: bool = False


class FoodSplitInput(BaseModel):
    food_id: str = Field(min_length=1, max_length=160)
    parts: int = Field(ge=2, le=4)
    times: list[str] | None = Field(default=None, max_length=4)


class DailyScheduleSlotRead(BaseModel):
    slot_id: str
    kind: Literal["meal", "water"]
    time: str
    title: str
    subtitle: str
    food_id: str | None = None
    parent_food_id: str | None = None
    calories: int | None = None
    water_ml: int | None = None
    cumulative_water_ml: int | None = None
    is_split_take: bool = False
    split_part_index: int = 1
    split_total_parts: int = 1
    reminder_mode: Literal["alarm", "notification"] = "notification"
    reminder_enabled: bool = True
    status: Literal["completed", "due", "missed", "upcoming"] = "upcoming"


class NutritionReminderSettingsRead(BaseModel):
    enabled: bool = True
    wake_time: str = "07:00"
    sleep_time: str = "22:30"
    meal_reminders_enabled: bool = True
    meal_reminder_mode: Literal["alarm", "notification"] = "alarm"
    water_reminders_enabled: bool = True
    water_reminder_mode: Literal["alarm", "notification"] = "notification"
    water_interval_minutes: int = Field(default=120, ge=45, le=240)
    alarm_tone: Literal["pulse_alarm", "morning_bell", "gentle_chime", "hydration_drop", "custom"] = "pulse_alarm"
    custom_sound_id: str | None = None
    custom_sound_name: str | None = None
    custom_sound_mime: str | None = None
    custom_sound_url: str | None = None
    snooze_minutes: int = Field(default=10, ge=5, le=30)
    meal_time_overrides: dict[str, str] = Field(default_factory=dict)
    water_custom_times: list[str] = Field(default_factory=list)


class NutritionReminderSettingsUpdate(BaseModel):
    enabled: bool | None = None
    wake_time: str | None = Field(default=None, max_length=10)
    sleep_time: str | None = Field(default=None, max_length=10)
    meal_reminders_enabled: bool | None = None
    meal_reminder_mode: Literal["alarm", "notification"] | None = None
    water_reminders_enabled: bool | None = None
    water_reminder_mode: Literal["alarm", "notification"] | None = None
    water_interval_minutes: int | None = Field(default=None, ge=45, le=240)
    alarm_tone: Literal["pulse_alarm", "morning_bell", "gentle_chime", "hydration_drop", "custom"] | None = None
    snooze_minutes: int | None = Field(default=None, ge=5, le=30)
    meal_time_overrides: dict[str, str] | None = None
    water_custom_times: list[str] | None = Field(default=None, max_length=16)


class ReminderSoundUploadRequest(BaseModel):
    filename: str = Field(min_length=1, max_length=140)
    content_base64: str = Field(min_length=4, max_length=3_200_000)
    mime_type: str | None = Field(default=None, max_length=80)


class DueRemindersCheckResponse(BaseModel):
    date: date
    due_reminders: list[DailyScheduleSlotRead] = Field(default_factory=list)
    notifications_created: int = 0


class MemberNutritionDaySummary(BaseModel):
    date: date
    day_name: str
    date_label: str
    is_today: bool = True
    meal_source: str  # "trainer" | "default" | "personal" | "none"
    is_default_plan: bool = False
    assigned_trainer_name: str | None = None
    plan_source_label: str | None = None
    plan_source_description: str | None = None
    default_plan_dismissed: bool = False
    removed_default_foods: list[str] = Field(default_factory=list)
    completed_food_ids: list[str] = Field(default_factory=list)
    total_intakes: int = 0
    completed_intakes: int = 0
    all_meals_completed: bool = False
    reminder_settings: NutritionReminderSettingsRead = Field(default_factory=NutritionReminderSettingsRead)
    daily_schedule: list[DailyScheduleSlotRead] = Field(default_factory=list)
    matched_workout_key: str | None = None
    matched_workout_title: str
    matched_workout_source: str  # "trainer" | "default" | "rest"
    matched_workout_profile: str
    matched_workout_uuid: UUID | None = None
    is_rest_day: bool = False
    base_target_kcal: int
    active_burn_kcal: int = 0
    effective_burn_kcal: int = 0
    total_target_kcal: int
    food_logged_kcal: int = 0
    remaining_kcal: int = 0
    manual_calorie_offset: int = 0
    macro_split: JsonDict = Field(default_factory=dict)
    target_protein_g: int = 0
    target_carbs_g: int = 0
    target_fat_g: int = 0
    logged_protein_g: int = 0
    logged_carbs_g: int = 0
    logged_fat_g: int = 0
    macro_target_locked: bool = False
    water_logged_ml: int = 0
    water_target_ml: int = 3000
    workout_sessions_completed: int = 0
    pre_workout_tip: str | None = None
    post_workout_tip: str | None = None
    hydration_tip: str | None = None
    plans: list[MemberMealPlanRead] = Field(default_factory=list)
    weekly_schedule: list[MemberNutritionDaySlot] = Field(default_factory=list)


class DefaultWorkoutMealTemplateRead(BaseModel):
    workout_key: str
    workout_title: str
    workout_profile: str
    title: str
    category: str
    focus: str
    nutrition_goal: str
    calories_per_day: int
    water_target_ml: int
    macro_split: JsonDict = Field(default_factory=dict)
    target_protein_g: int
    target_carbs_g: int
    target_fat_g: int
    pre_workout_tip: str
    post_workout_tip: str
    hydration_tip: str
    meal_count: int
    meals: list[JsonDict] = Field(default_factory=list)


class DefaultMealCatalogRead(BaseModel):
    workout_meal_plans: list[DefaultWorkoutMealTemplateRead] = Field(default_factory=list)
    weekdays: list[str] = Field(default_factory=list)


class MemberGenerateMealPlanRequest(BaseModel):
    workout_key: str | None = Field(default=None, max_length=40)
    target_date: date | None = None
    title: str | None = Field(default=None, max_length=180)
    calories_per_day: int | None = Field(default=None, gt=0, le=10000)


class MemberNutritionLogUpdate(BaseModel):
    target_date: date | None = None
    water_delta_ml: int | None = Field(default=None, ge=-5000, le=5000)
    water_logged_ml: int | None = Field(default=None, ge=0, le=10000)
    calories_delta_kcal: int | None = Field(default=None, ge=-5000, le=5000)
    food_logged_kcal: int | None = Field(default=None, ge=0, le=20000)
    protein_delta_g: int | None = Field(default=None, ge=-500, le=500)
    carbs_delta_g: int | None = Field(default=None, ge=-500, le=500)
    fat_delta_g: int | None = Field(default=None, ge=-500, le=500)
    remove_food_id: str | None = Field(default=None, max_length=160)
    restore_foods: bool | None = None
    toggle_completed_food_id: str | None = Field(default=None, max_length=160)
    food_completed: bool | None = None
    delete_completed_food_id: str | None = Field(default=None, max_length=160)
    split_food: FoodSplitInput | None = None
    unsplit_food_id: str | None = Field(default=None, max_length=160)


class MemberProgressLogCreate(BaseModel):
    weight: float | None = Field(default=None, ge=0)
    bmi: float | None = Field(default=None, ge=0)
    body_fat_percentage: float | None = Field(default=None, ge=0)
    muscle_mass: float | None = Field(default=None, ge=0)
    calories_burned: int | None = Field(default=None, ge=0)
    measurements: JsonDict = Field(default_factory=dict)
    photo_url: str | None = Field(default=None, max_length=800)
    goal_progress_percentage: float | None = Field(default=None, ge=0, le=100)
    notes: str | None = Field(default=None, max_length=1000)


class MemberProgressLogRead(MemberProgressLogCreate):
    progress_uuid: UUID
    logged_at: datetime


class MemberTrainerRead(BaseModel):
    trainer_uuid: UUID
    trainer_name: str
    role: str | None = None
    qualifications: list[str] = Field(default_factory=list)
    trainer_photo: str | None = None
    email: str | None = None
    phone: str | None = None
    specialization: list[str] = Field(default_factory=list)
    schedule: list[JsonDict] = Field(default_factory=list)
    assigned_workout_plans: list[str] = Field(default_factory=list)
    assigned_meal_plans: list[str] = Field(default_factory=list)
    trainer_notes: str | None = None
    average_rating: float = 0.0
    total_reviews: int = 0
    active_clients: int = 0
    availability_status: str | None = None
    next_available_slot: str | None = None


class MemberClassRead(BaseModel):
    class_uuid: UUID
    class_name: str
    gym_uuid: UUID
    gym_name: str | None = None
    trainer_uuid: UUID | None = None
    trainer_name: str | None = None
    date: date | str | None = None
    time: str | None = None
    duration_minutes: int | None = None
    capacity: int
    available_seats: int
    class_type: str
    booking_status: str


class MemberNotificationRead(BaseModel):
    notification_uuid: UUID
    title: str
    body: str
    notification_type: str
    read_at: datetime | None = None
    created_at: datetime
    status: str
    payload: JsonDict


class MemberGoalCreate(BaseModel):
    goal_name: str = Field(min_length=2, max_length=180)
    target_weight: float | None = Field(default=None, ge=0)
    target_date: date | None = None
    progress_percentage: float = Field(default=0, ge=0, le=100)
    workout_goal: str | None = Field(default=None, max_length=180)
    water_intake_goal: int | None = Field(default=None, ge=0)
    attendance_goal: int | None = Field(default=None, ge=0)
    calories_goal: int | None = Field(default=None, ge=0)


class MemberGoalUpdate(BaseModel):
    goal_name: str | None = Field(default=None, min_length=2, max_length=180)
    target_weight: float | None = Field(default=None, ge=0)
    target_date: date | None = None
    progress_percentage: float | None = Field(default=None, ge=0, le=100)
    workout_goal: str | None = Field(default=None, max_length=180)
    water_intake_goal: int | None = Field(default=None, ge=0)
    attendance_goal: int | None = Field(default=None, ge=0)
    calories_goal: int | None = Field(default=None, ge=0)
    status: str | None = Field(default=None, max_length=40)


class MemberGoalRead(MemberGoalCreate):
    goal_uuid: UUID
    status: str
    created_at: datetime
    completed_at: datetime | None = None


class MemberRewardRead(BaseModel):
    reward_uuid: UUID
    title: str
    description: str | None = None
    points: int
    badge: str | None = None
    status: str
    challenge_type: str | None = None
    privacy_safe_rank: int | None = None


class MemberBadgeRead(BaseModel):
    id: str
    title: str
    category: str
    is_locked: bool
    theme_color: str
    icon_name: str
    description: str


class MemberChallengeRead(BaseModel):
    id: str
    title: str
    badge_tag: str
    description: str
    progress_label: str
    current_progress: int
    total_progress: int
    unit: str
    reward_points: int
    icon_name: str
    theme_color: str


class MemberPerkRead(BaseModel):
    id: str
    title: str
    description: str
    cost_pts: int
    is_available: bool


class MemberGamificationSummary(BaseModel):
    points: int
    streak_days: int
    pass_status: str
    unlocked_count: int
    total_badges_count: int
    badges: list[MemberBadgeRead]
    challenges: list[MemberChallengeRead]
    perks: list[MemberPerkRead]


class RedeemPerkRequest(BaseModel):
    perk_id: str


class RedeemPerkResponse(BaseModel):
    success: bool
    message: str
    remaining_points: int
    redemption_id: str


class SupportTicketCreate(BaseModel):
    category: str = Field(default="support", max_length=80)
    subject: str = Field(min_length=2, max_length=180)
    message: str = Field(min_length=2, max_length=2000)


class SupportTicketRead(BaseModel):
    ticket_uuid: UUID
    gym_uuid: UUID
    gym_name: str | None = None
    member_uuid: UUID
    member_name: str
    category: str
    subject: str
    message: str
    status: str
    created_at: datetime


class MemberDashboardSummary(BaseModel):
    member_uuid: UUID
    member_name: str
    gym_uuid: UUID
    gym_name: str | None = None
    profile_photo: str | None = None
    membership_plan_name: str | None = None
    membership_status: str
    membership_start_date: date | None = None
    membership_expiry_date: date | None = None
    days_remaining: int
    assigned_trainer_name: str | None = None
    today_attendance_status: str
    today_workout_plan: MemberWorkoutRead | None = None
    today_meal_plan: MemberMealPlanRead | None = None
    pending_payment_amount_cents: int
    pending_payment_currency: str
    upcoming_class: MemberClassRead | None = None
    fitness_goal_progress: float
    quick_actions: list[str]

class ActivitySessionInput(BaseModel):
    session_id: str = Field(min_length=1, max_length=120, pattern=r"^[a-zA-Z0-9._:-]+$")
    activity_type: Literal["walking", "running", "cycling", "gym_workout", "other"] = "walking"
    started_at: datetime
    ended_at: datetime
    duration_minutes: int = Field(ge=1, le=720)
    distance_km: float | None = Field(default=None, ge=0.0, le=300.0)
    steps: int | None = Field(default=None, ge=0, le=100000)
    active_calories: int | None = Field(default=None, ge=0, le=10000)
    intensity: Literal["light", "moderate", "vigorous"] = "moderate"
    source: Literal[
        "health_kit",
        "health_connect",
        "ios_pedometer",
        "android_foreground",
        "gps",
        "manual",
    ] = "manual"
    is_measured: bool = True

    @field_validator("ended_at")
    @classmethod
    def validate_session_order(cls, value: datetime, info):
        started = info.data.get("started_at")
        if started is not None and value < started:
            raise ValueError("Session ended_at cannot precede started_at")
        return value


class ActivitySessionRecord(ActivitySessionInput):
    estimated_active_calories: int = 0
    calories_is_measured: bool = False


class ActivityGoalSettings(BaseModel):
    steps_goal: int = Field(default=10000, ge=1000, le=100000)
    distance_goal_km: float = Field(default=5.0, ge=0.5, le=50.0)
    calories_goal: int = Field(default=300, ge=50, le=5000)
    active_minutes_goal: int = Field(default=30, ge=10, le=300)
    weekly_active_days_goal: int = Field(default=5, ge=1, le=7)
    weekly_steps_goal: int = Field(default=70000, ge=5000, le=500000)
    weekly_distance_goal_km: float = Field(default=35.0, ge=1.0, le=350.0)
    weekly_calories_goal: int = Field(default=2100, ge=250, le=35000)
    updated_at: datetime | None = None


class ActivityGoalSettingsUpdate(BaseModel):
    steps_goal: int | None = Field(default=None, ge=1000, le=100000)
    distance_goal_km: float | None = Field(default=None, ge=0.5, le=50.0)
    calories_goal: int | None = Field(default=None, ge=50, le=5000)
    active_minutes_goal: int | None = Field(default=None, ge=10, le=300)
    weekly_active_days_goal: int | None = Field(default=None, ge=1, le=7)
    weekly_steps_goal: int | None = Field(default=None, ge=5000, le=500000)
    weekly_distance_goal_km: float | None = Field(default=None, ge=1.0, le=350.0)
    weekly_calories_goal: int | None = Field(default=None, ge=250, le=35000)


class ActivityDataSourceRecord(BaseModel):
    source_id: Literal["health_kit", "health_connect", "device_pedometer", "gps_location"]
    connected: bool = False
    permission_status: Literal["granted", "denied", "undetermined", "unavailable"] = "undetermined"
    last_synced_at: datetime | None = None


class ActivityNotificationPreferences(BaseModel):
    step_goal_achieved: bool = True
    calorie_goal_achieved: bool = True
    distance_goal_achieved: bool = True
    activity_reminder: bool = True
    inactivity_reminder: bool = False
    workout_reminder: bool = True
    weekly_summary: bool = True
    membership_expiry: bool = True
    gym_announcements: bool = True
    reminder_time: str = Field(default="18:00", pattern=r"^([01]\d|2[0-3]):[0-5]\d$")
    quiet_start: str | None = Field(default="22:00", pattern=r"^([01]\d|2[0-3]):[0-5]\d$")
    quiet_end: str | None = Field(default="07:00", pattern=r"^([01]\d|2[0-3]):[0-5]\d$")
    timezone: str | None = Field(default=None, max_length=80)


class ActivityNotificationPreferencesUpdate(BaseModel):
    step_goal_achieved: bool | None = None
    calorie_goal_achieved: bool | None = None
    distance_goal_achieved: bool | None = None
    activity_reminder: bool | None = None
    inactivity_reminder: bool | None = None
    workout_reminder: bool | None = None
    weekly_summary: bool | None = None
    membership_expiry: bool | None = None
    gym_announcements: bool | None = None
    reminder_time: str | None = Field(default=None, pattern=r"^([01]\d|2[0-3]):[0-5]\d$")
    quiet_start: str | None = Field(default=None, pattern=r"^([01]\d|2[0-3]):[0-5]\d$")
    quiet_end: str | None = Field(default=None, pattern=r"^([01]\d|2[0-3]):[0-5]\d$")
    timezone: str | None = Field(default=None, max_length=80)


class DeviceSyncRecord(BaseModel):
    device_id: str
    source: str
    last_synced_at: datetime | None = None
    last_activity_date: str | None = None


class MemberHealthSettings(BaseModel):
    goals: ActivityGoalSettings = Field(default_factory=ActivityGoalSettings)
    background_sync_enabled: bool = True
    share_activity_with_trainer: bool = False
    data_sources: list[ActivityDataSourceRecord] = Field(default_factory=list)
    notification_preferences: ActivityNotificationPreferences = Field(
        default_factory=ActivityNotificationPreferences
    )
    device_sync_records: list[DeviceSyncRecord] = Field(default_factory=list)
    last_synced_at: datetime | None = None


class MemberHealthSettingsUpdate(BaseModel):
    background_sync_enabled: bool | None = None
    share_activity_with_trainer: bool | None = None
    data_sources: list[ActivityDataSourceRecord] | None = None
    notification_preferences: ActivityNotificationPreferencesUpdate | None = None


class MemberActivitySync(BaseModel):
    activity_date: date
    utc_offset_minutes: int = Field(ge=-720, le=840)
    device_id: str = Field(min_length=1, max_length=80, pattern=r"^[a-zA-Z0-9._-]+$")
    hourly_steps: list[int] | None = Field(default=None, min_length=24, max_length=24)
    source: str = Field(
        default="android_foreground",
        pattern=r"^(ios_pedometer|android_foreground|health_kit|health_connect|gps|dashboard)$",
    )
    client_sync_id: str | None = Field(default=None, max_length=120)
    measured_distance_km: float | None = Field(default=None, ge=0.0, le=300.0)
    distance_source: Literal["health_kit", "health_connect", "gps", "estimated_stride"] | None = None
    active_minutes: int | None = Field(default=None, ge=0, le=1440)
    sessions: list[ActivitySessionInput] | None = Field(default=None, max_length=30)

    @field_validator("hourly_steps")
    @classmethod
    def validate_steps(cls, values):
        if values is not None:
            # Cap at 30,000 steps/hour (~500 spm max human sprint ceiling) to reject manipulated spikes
            if any(value < 0 or value > 30000 for value in values):
                raise ValueError("Hourly steps must be between 0 and 30000")
            if sum(values) > 150000:
                raise ValueError("Daily step total exceeds realistic physiological limit")
        return values


class MemberActivityDay(BaseModel):
    activity_date: date
    steps: int
    distance_km: float
    hourly_steps: list[int]
    calories_completed: int
    calories_logged: int = 0
    calories_estimated: int = 0
    calories_source: str = "none"
    calorie_estimate_weight_kg: float | None = None
    calorie_estimate_uses_default_weight: bool = False
    calories_target: int
    calories_remaining: int
    completion_percentage: float
    steps_goal: int = 10000
    distance_goal_km: float = 5.0
    active_minutes: int = 0
    active_minutes_goal: int = 30
    resting_calories_estimated: int = 0
    distance_source: str = "estimated_stride"
    distance_is_measured: bool = False
    stride_length_m: float = 0.75
    steps_is_measured: bool = False
    sessions: list[ActivitySessionRecord] = Field(default_factory=list)
    data_sources: list[str] = Field(default_factory=list)
    source: str | None = None
    updated_at: datetime | None = None


class MemberActivityPeriodSummary(BaseModel):
    period: Literal["weekly", "monthly"]
    days_tracked: int = 0
    active_days: int = 0
    total_steps: int = 0
    total_distance_km: float = 0.0
    total_active_calories: int = 0
    total_active_minutes: int = 0
    average_daily_steps: int = 0


class MemberActivityStreaks(BaseModel):
    current_streak_days: int = 0
    longest_streak_days: int = 0
    best_steps_day: int = 0
    best_steps_date: str | None = None
    best_distance_km: float = 0.0
    best_calories_day: int = 0


class MemberActivityHistory(BaseModel):
    today: MemberActivityDay
    items: list[MemberActivityDay]
    total: int
    goals: ActivityGoalSettings = Field(default_factory=ActivityGoalSettings)
    weekly_summary: MemberActivityPeriodSummary = Field(
        default_factory=lambda: MemberActivityPeriodSummary(period="weekly")
    )
    monthly_summary: MemberActivityPeriodSummary = Field(
        default_factory=lambda: MemberActivityPeriodSummary(period="monthly")
    )
    streaks: MemberActivityStreaks = Field(default_factory=MemberActivityStreaks)
