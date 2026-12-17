from datetime import datetime
import re
from typing import Literal
from uuid import UUID

from pydantic import BaseModel, EmailStr, Field, field_validator

from app.schemas.common import EnterpriseRead

PrimaryGoal = Literal[
    "weight_loss",
    "muscle_gain",
    "general_fitness",
    "strength_training",
    "endurance",
    "flexibility",
    "sports_performance",
    "rehabilitation",
    "other",
]
ContactTime = Literal["morning", "afternoon", "evening", "anytime"]
InquiryOnboardingStage = Literal[
    "not_invited",
    "invitation_sent",
    "claim_pending",
    "claim_clarification",
    "claim_rejected",
    "joined",
]


class MemberInquiryCreate(BaseModel):
    full_name: str = Field(min_length=1, max_length=180)
    email: EmailStr | None = None
    phone: str | None = Field(default=None, max_length=40)
    message: str | None = Field(default=None, max_length=4000)
    primary_goal: PrimaryGoal | None = None
    preferred_contact_time: ContactTime | None = None
    interested_plan_id: UUID | None = None


class PublicMemberInquiryCreate(BaseModel):
    """Inquiry submitted by a visitor on a gym's public website (no login)."""

    full_name: str = Field(min_length=2, max_length=180)
    phone: str = Field(min_length=8, max_length=40)
    email: EmailStr | None = None
    primary_goal: PrimaryGoal
    preferred_contact_time: ContactTime | None = None
    interested_plan_id: UUID | None = None
    message: str | None = Field(default=None, max_length=1000)
    consent: bool
    # Honeypot: real visitors never see or fill this field.
    company: str | None = Field(default=None, max_length=200)
    captcha_token: str | None = Field(default=None, max_length=4096)

    @field_validator("full_name")
    @classmethod
    def clean_name(cls, value: str) -> str:
        value = " ".join(value.split())
        if len(value) < 2:
            raise ValueError("Enter your full name.")
        return value

    @field_validator("phone")
    @classmethod
    def clean_phone(cls, value: str) -> str:
        value = value.strip()
        if not re.fullmatch(r"\+?[0-9\s\-()]{8,40}", value):
            raise ValueError("Enter a valid mobile number.")
        digits = re.sub(r"\D", "", value)
        if not 10 <= len(digits) <= 15:
            raise ValueError("Enter a valid mobile number.")
        return ("+" if value.startswith("+") else "") + digits

    @field_validator("message")
    @classmethod
    def clean_message(cls, value: str | None) -> str | None:
        value = (value or "").strip()
        return value or None

    @field_validator("consent")
    @classmethod
    def require_consent(cls, value: bool) -> bool:
        if not value:
            raise ValueError("Please allow the gym to contact you about your inquiry.")
        return value


class PublicMemberInquiryCreated(BaseModel):
    id: UUID
    message: str


class MemberInquiryUpdate(BaseModel):
    status: str | None = Field(default=None, pattern="^(new|contacted|closed)$")
    message: str | None = Field(default=None, max_length=4000)


class MemberInquiryRead(EnterpriseRead):
    gym_id: UUID
    full_name: str
    email: str | None
    phone: str | None
    message: str | None
    status: str
    primary_goal: str | None = None
    preferred_contact_time: str | None = None
    interested_plan_id: UUID | None = None
    source: str = "staff"
    invitation_sent: bool = False
    invitation_id: UUID | None = None
    invitation_status: str | None = None
    invitation_sent_at: datetime | None = None
    invitation_expires_at: datetime | None = None
    claim_id: UUID | None = None
    claim_status: str | None = None
    claim_submitted_at: datetime | None = None
    member_id: UUID | None = None
    member_joined: bool = False
    member_joined_at: datetime | None = None
    onboarding_stage: InquiryOnboardingStage = "not_invited"


class MemberInquiryCount(BaseModel):
    count: int
