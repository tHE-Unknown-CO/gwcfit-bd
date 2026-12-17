from datetime import datetime
import re
from typing import Literal
from uuid import UUID

from pydantic import BaseModel, EmailStr, Field, field_validator


InquiryStatus = Literal["new", "contacted", "invited", "converted", "closed"]
SubscriptionStatus = Literal["trialing", "active", "past_due", "cancelled", "expired"]


class GymInquiryCreate(BaseModel):
    full_name: str = Field(min_length=2, max_length=180)
    email: EmailStr
    phone: str = Field(min_length=8, max_length=40)
    gym_name: str = Field(min_length=2, max_length=180)
    active_members_range: str = Field(min_length=1, max_length=40)
    interested_plan_id: UUID | None = None
    source: str = Field(default="owner_site", min_length=1, max_length=80)
    # Honeypot: real visitors never see or fill this field.
    company: str | None = Field(default=None, max_length=200)
    captcha_token: str | None = Field(default=None, max_length=4096)

    @field_validator("full_name", "gym_name", "active_members_range", "source")
    @classmethod
    def strip_text(cls, value: str) -> str:
        return value.strip()

    @field_validator("phone")
    @classmethod
    def normalize_phone(cls, value: str) -> str:
        digits = re.sub(r"\D", "", value)
        if not 8 <= len(digits) <= 15:
            raise ValueError("Enter a valid mobile number with 8 to 15 digits.")
        return f"+{digits}" if value.strip().startswith("+") else digits


class GymInquiryUpdate(BaseModel):
    status: InquiryStatus | None = None
    notes: str | None = Field(default=None, max_length=2000)
    interested_plan_id: UUID | None = None


class GymInquiryRead(BaseModel):
    id: UUID
    full_name: str
    email: EmailStr
    phone: str
    gym_name: str
    active_members_range: str
    interested_plan_id: UUID | None
    interested_plan_name: str | None = None
    status: str
    invitation_id: UUID | None
    gym_id: UUID | None
    notes: str | None
    source: str
    created_at: datetime
    updated_at: datetime


class GymSubscriptionUpdate(BaseModel):
    platform_plan_id: UUID
    status: SubscriptionStatus = "active"


class GymSubscriptionRead(BaseModel):
    id: UUID
    platform_plan_id: UUID | None
    plan_name: str
    status: str
    amount_cents: int
    currency: str = "INR"
    trial_started_at: datetime | None
    current_period_ends_at: datetime | None


class DeveloperGymRead(BaseModel):
    id: UUID
    name: str
    code: str
    status: str
    email: str | None
    phone: str | None
    address: str | None
    timezone: str
    settings: dict
    is_active: bool
    created_at: datetime
    owner_name: str | None
    owner_email: str | None
    user_count: int
    member_count: int
    trainer_count: int
    subscription: GymSubscriptionRead | None


class LoginEventRead(BaseModel):
    id: UUID
    user_id: UUID | None
    email: EmailStr
    role: str | None
    success: bool
    failure_reason: str | None
    ip_address: str | None
    user_agent: str | None
    created_at: datetime

    model_config = {"from_attributes": True}


class AuditLogRead(BaseModel):
    id: UUID
    gym_id: UUID | None
    gym_name: str | None = None
    actor_user_id: UUID | None
    actor_email: str | None = None
    actor_name: str | None = None
    action: str
    resource_type: str
    resource_id: UUID | None
    extra_data: dict
    created_at: datetime


SupportTicketStatus = Literal["Pending", "In Progress", "Resolved", "Closed"]
DeletionReviewDecision = Literal["approve", "reject"]
InvoiceStatus = Literal["paid", "unpaid", "void"]
ReviewModerationAction = Literal["hide", "restore"]


class GymHealthSummaryRead(BaseModel):
    gym_id: UUID
    verified: bool = False
    trial_available: bool = False
    qr_payments_enabled: bool = False
    qr_payee_name: str | None = None
    pending_qr_reviews: int = 0
    pending_member_claims: int = 0
    open_member_inquiries: int = 0
    open_gym_support_tickets: int = 0
    open_member_support_tickets: int = 0
    average_rating: float = 0.0
    total_reviews: int = 0
    deletion_request: dict | None = None


class SuperAdminSupportTicketRead(BaseModel):
    id: str
    gym_id: UUID
    gym_name: str
    owner_email: str | None = None
    category: str
    summary: str
    description: str
    status: str
    admin_reply: str | None = None
    replied_at: datetime | None = None
    created_at: datetime


class SupportTicketAdminUpdate(BaseModel):
    status: SupportTicketStatus | None = None
    admin_reply: str | None = Field(default=None, max_length=2000)


class DeletionRequestRead(BaseModel):
    gym_id: UUID
    gym_name: str
    gym_code: str
    gym_status: str
    owner_name: str | None = None
    owner_email: str | None = None
    reason: str
    status: str
    requested_at: datetime | None = None
    reviewed_at: datetime | None = None
    review_note: str | None = None


class DeletionRequestReviewPayload(BaseModel):
    decision: DeletionReviewDecision
    review_note: str = Field(default="", max_length=1000)


class GymInvoiceCreate(BaseModel):
    period: str = Field(min_length=2, max_length=120)
    amount_cents: int = Field(ge=0)
    currency: str = Field(default="INR", min_length=3, max_length=3)
    status: InvoiceStatus = "unpaid"
    due_date: str | None = Field(default=None, max_length=40)
    notes: str | None = Field(default=None, max_length=1000)
    pdf_url: str | None = Field(default=None, max_length=500)

    @field_validator("currency")
    @classmethod
    def upper_currency(cls, value: str) -> str:
        return value.strip().upper()


class GymInvoiceUpdate(BaseModel):
    status: InvoiceStatus | None = None
    notes: str | None = Field(default=None, max_length=1000)
    pdf_url: str | None = Field(default=None, max_length=500)


class PlatformReviewRead(BaseModel):
    id: UUID
    review_type: Literal["gym", "trainer"]
    gym_id: UUID
    gym_name: str
    member_id: UUID
    member_name: str
    trainer_id: UUID | None = None
    trainer_name: str | None = None
    rating: int
    feedback: str | None = None
    owner_reply: str | None = None
    is_active: bool
    created_at: datetime


class ReviewModerationPayload(BaseModel):
    action: ReviewModerationAction
    reason: str = Field(min_length=2, max_length=500)


class PlatformSettingsPayload(BaseModel):
    default_trial_days: int = Field(default=30, ge=0, le=365)
    default_payment_grace_days: int = Field(default=7, ge=1, le=30)
    maintenance_mode: bool = False
    maintenance_message: str = Field(default="", max_length=500)
    support_email: EmailStr | None = None
    support_phone: str | None = Field(default=None, max_length=40)
    enable_public_directory: bool = True
    enable_upi_checkout: bool = True
    enable_ai_workout: bool = True


class PlatformSettingsRead(PlatformSettingsPayload):
    updated_at: datetime | None = None
