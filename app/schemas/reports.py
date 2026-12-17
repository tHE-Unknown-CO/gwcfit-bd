from pydantic import BaseModel


class DashboardStats(BaseModel):
    active_members: int
    trainers: int
    checkins_today: int
    revenue_cents_this_month: int


class RevenuePoint(BaseModel):
    period: str
    revenue_cents: int


class AttendancePoint(BaseModel):
    day: str
    checkins: int


class AttendanceMethodBreakdown(BaseModel):
    days: int
    total: int
    nfc: int
    qr_code: int
    manual: int
    other: int
    rejected_attempts: int
    by_verification_method: dict[str, int]


class PlatformRevenuePoint(BaseModel):
    period: str
    revenue_cents: int


class PlatformGymPoint(BaseModel):
    gym_id: str
    gym_name: str
    status: str
    members: int
    revenue_cents: int
    saas_plan_name: str | None = None
    subscription_status: str | None = None
    saas_amount_cents: int = 0
    average_rating: float = 0.0
    review_count: int = 0


class PlatformReport(BaseModel):
    total_gyms: int
    active_gyms: int
    suspended_gyms: int
    free_trial_gyms: int
    total_members: int
    active_members: int
    total_gym_owners: int
    total_trainers: int
    total_staff: int
    revenue_cents_total: int
    revenue_cents_this_month: int
    saas_mrr_cents: int = 0
    saas_collected_cents_total: int = 0
    saas_dues_cents_total: int = 0
    trial_conversion_rate: float = 0.0
    expiring_soon_gyms: int = 0
    average_platform_rating: float = 0.0
    total_reviews: int = 0
    revenue_by_month: list[PlatformRevenuePoint]
    gyms: list[PlatformGymPoint]
