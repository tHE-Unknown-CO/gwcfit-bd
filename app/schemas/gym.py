from datetime import datetime
from typing import Any
from uuid import UUID

from pydantic import BaseModel, EmailStr, Field, field_validator

from app.schemas.common import EnterpriseRead


class GymCreate(BaseModel):
    name: str = Field(min_length=2, max_length=180)
    email: EmailStr | None = None
    phone: str | None = Field(default=None, max_length=40)
    address: str | None = Field(default=None, max_length=500)
    timezone: str = Field(default="UTC", max_length=80)


class GymUpdate(BaseModel):
    name: str | None = Field(default=None, min_length=2, max_length=180)
    email: EmailStr | None = None
    phone: str | None = Field(default=None, max_length=40)
    address: str | None = Field(default=None, max_length=500)
    timezone: str | None = Field(default=None, max_length=80)
    settings: dict | None = None


class GymAdminUpdate(BaseModel):
    name: str | None = Field(default=None, min_length=2, max_length=180)
    email: EmailStr | None = None
    phone: str | None = Field(default=None, max_length=40)
    address: str | None = Field(default=None, max_length=500)
    timezone: str | None = Field(default=None, max_length=80)
    verified: bool | None = None
    trial_available: bool | None = None


class GymRead(EnterpriseRead):
    name: str
    code: str
    status: str
    email: str | None
    phone: str | None
    address: str | None
    timezone: str
    settings: dict


class GymSummary(BaseModel):
    id: UUID
    name: str
    code: str
    status: str


class GymOption(BaseModel):
    id: UUID
    name: str


class GymGalleryPhoto(BaseModel):
    url: str
    caption: str | None = None


class PublicGymDirectoryRead(BaseModel):
    id: UUID
    name: str
    code: str
    status: str
    business_email: EmailStr | None
    business_phone: str | None
    address: str | None
    latitude: float | None
    longitude: float | None
    distance_km: float | None = None
    description: str | None
    facilities: list[str]
    categories: list[str]
    gallery_photos: list[GymGalleryPhoto] = Field(default_factory=list)
    hero_photos: list[GymGalleryPhoto] = Field(default_factory=list)
    gender_policy: str | None
    opening_hours: dict
    starting_price_cents: int | None
    rating: float | None
    review_count: int
    trial_available: bool
    verified: bool
    plan_name: str | None
    subscription_status: str | None
    created_at: datetime


class GymInvoiceRead(BaseModel):
    invoice_number: str
    period: str
    issued_at: datetime
    amount_cents: int
    currency: str = "INR"
    status: str = "paid"
    due_date: str | None = None
    paid_at: datetime | None = None
    notes: str | None = None
    pdf_url: str | None = None


class GymSoftwareSubscriptionRead(BaseModel):
    id: UUID | None = None
    plan_name: str
    tier_slug: str
    status: str
    amount_cents: int
    currency: str = "INR"
    billing_period: str | None = "month"
    trial_started_at: datetime | None = None
    current_period_ends_at: datetime | None = None
    dues_cents: int = 0
    invoices: list[GymInvoiceRead] = Field(default_factory=list)
    pending_renewal_request: dict | None = None


class GymSubscriptionRenewalRequest(BaseModel):
    platform_plan_id: UUID
    payment_reference: str = Field(default="", max_length=180)
    note: str = Field(default="", max_length=1000)


class GymSubscriptionRenewalResponse(BaseModel):
    ticket_id: str
    plan_id: UUID
    plan_name: str
    amount_cents: int
    currency: str
    payment_reference: str | None = None
    status: str
    requested_at: datetime
    message: str


class GymSupportTicketCreate(BaseModel):
    category: str = Field(min_length=2, max_length=80)
    summary: str = Field(min_length=2, max_length=180)
    description: str = Field(min_length=5, max_length=2000)


class GymSupportTicketRead(BaseModel):
    id: str
    category: str
    summary: str
    description: str
    status: str
    created_at: datetime
    admin_reply: str | None = None
    replied_at: datetime | None = None


class GymDeletionRequest(BaseModel):
    reason: str = Field(min_length=3, max_length=500)
    confirmation_text: str = Field(min_length=5, max_length=50)
    password: str = Field(min_length=1, max_length=72)


class GymProfileFieldDiff(BaseModel):
    field: str
    label: str
    current_value: Any = None
    requested_value: Any = None


class GymProfileChangeRequestCreate(BaseModel):
    name: str | None = Field(default=None, min_length=2, max_length=180)
    email: EmailStr | None = None
    phone: str | None = Field(default=None, max_length=40)
    address: str | None = Field(default=None, max_length=500)
    timezone: str | None = Field(default=None, max_length=80)
    settings: dict[str, Any] | None = None
    note: str | None = Field(default=None, max_length=500)

    @field_validator("email", mode="before")
    @classmethod
    def _coerce_blank_email(cls, v: Any) -> Any:
        if isinstance(v, str) and not v.strip():
            return None
        return v


class GymProfileChangeDecision(BaseModel):
    review_note: str | None = Field(default=None, max_length=500)


class GymProfileChangeRequestRead(BaseModel):
    id: str
    gym_id: UUID
    status: str
    requested_by: str
    requested_by_name: str
    requested_by_role: str
    requested_at: datetime
    note: str | None = None
    proposed_data: dict[str, Any]
    changes: list[GymProfileFieldDiff] = Field(default_factory=list)
    reviewed_by: str | None = None
    reviewed_by_name: str | None = None
    reviewed_at: datetime | None = None
    review_note: str | None = None


class GymProfileChangeDecisionResponse(BaseModel):
    request: GymProfileChangeRequestRead
    gym: GymRead

