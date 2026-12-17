from datetime import date, datetime
from typing import Literal
from urllib.parse import urlparse
from uuid import UUID

from pydantic import BaseModel, EmailStr, Field, field_validator


def _validate_safe_receipt_url(value: str | None) -> str | None:
    if value is None:
        return None
    cleaned = value.strip()
    if not cleaned:
        return None
    if len(cleaned) > 1000:
        raise ValueError("Receipt URL must be at most 1000 characters.")
    if cleaned.startswith("/") and not cleaned.startswith("//"):
        return cleaned
    parsed = urlparse(cleaned)
    if parsed.scheme.lower() not in {"http", "https"} or not parsed.netloc:
        raise ValueError("Receipt URL must use http://, https://, or a safe relative path.")
    return cleaned


class ExistingMemberInviteCreateRequest(BaseModel):
    phone: str = Field(min_length=7, max_length=40)
    invited_name: str | None = Field(default=None, max_length=180)
    existing_member_id: UUID | None = None
    expires_in_hours: int = Field(default=168, ge=1, le=720)

    @field_validator("phone")
    @classmethod
    def clean_phone(cls, v: str) -> str:
        cleaned = v.strip()
        if len(cleaned) < 7:
            raise ValueError("Phone number must have at least 7 characters.")
        return cleaned


class ExistingMemberBulkInviteRequest(BaseModel):
    invites: list[ExistingMemberInviteCreateRequest] = Field(min_length=1, max_length=100)
    expires_in_hours: int = Field(default=168, ge=1, le=720)


class ExistingMemberInviteResponse(BaseModel):
    id: UUID
    gym_id: UUID | None
    gym_name: str | None = None
    role: str
    phone: str | None
    invited_name: str | None
    invitation_type: str
    status: str
    token: str
    invite_url: str
    expires_at: datetime

    model_config = {"from_attributes": True}


class ReceiptScanRequest(BaseModel):
    invitation_token: str = Field(min_length=20, max_length=500)
    receipt_url: str | None = Field(default=None, max_length=1000)
    ocr_text: str | None = Field(default=None, max_length=10000)

    @field_validator("receipt_url")
    @classmethod
    def validate_receipt_url(cls, v: str | None) -> str | None:
        return _validate_safe_receipt_url(v)


class ReceiptScanResponse(BaseModel):
    extracted_join_date: date | None = None
    extracted_expiry_date: date | None = None
    extracted_amount_cents: int | None = None
    extracted_plan_hint: str | None = None
    disclaimer: str = "Extracted information must be reviewed and confirmed by member."


class ExistingMemberClaimSubmitRequest(BaseModel):
    invitation_token: str = Field(min_length=20, max_length=500)
    full_name: str = Field(min_length=2, max_length=180)
    email: EmailStr
    phone: str = Field(min_length=7, max_length=40)
    password: str = Field(min_length=8, max_length=72)
    membership_plan_id: UUID | None = None
    original_join_date: date | None = None
    claimed_expiry_date: date | None = None
    amount_paid_cents: int = Field(default=0, ge=0)
    currency: str = Field(default="INR", max_length=3)
    has_receipt: bool = False
    receipt_url: str | None = Field(default=None, max_length=1000)
    member_notes: str | None = Field(default=None, max_length=1000)
    extracted_data: dict = Field(default_factory=dict)

    @field_validator("receipt_url")
    @classmethod
    def validate_receipt_url(cls, v: str | None) -> str | None:
        return _validate_safe_receipt_url(v)


class ExistingMemberClaimRead(BaseModel):
    id: UUID
    gym_id: UUID
    gym_name: str | None = None
    invitation_id: UUID
    user_id: UUID | None
    member_id: UUID | None
    claimed_name: str
    claimed_phone: str
    claimed_email: str | None
    membership_plan_id: UUID | None
    membership_plan_name: str | None = None
    original_join_date: date
    claimed_expiry_date: date
    amount_paid_cents: int
    currency: str
    has_receipt: bool
    receipt_url: str | None
    extracted_data: dict = Field(default_factory=dict)
    member_notes: str | None
    status: str
    clarification_notes: str | None
    rejection_reason: str | None
    verified_plan_id: UUID | None
    verified_plan_name: str | None = None
    verified_join_date: date | None
    verified_expiry_date: date | None
    verified_amount_cents: int | None
    reviewed_by: UUID | None
    reviewer_name: str | None = None
    reviewed_at: datetime | None
    created_at: datetime
    updated_at: datetime

    model_config = {"from_attributes": True}


class ExistingMemberClaimReviewRequest(BaseModel):
    decision: Literal["approve", "reject", "request_clarification"]
    clarification_notes: str | None = Field(default=None, max_length=1000)
    rejection_reason: str | None = Field(default=None, max_length=500)
    verified_plan_id: UUID | None = None
    verified_join_date: date | None = None
    verified_expiry_date: date | None = None
    verified_amount_cents: int | None = Field(default=None, ge=0)


class ExistingMemberClaimUpdateRequest(BaseModel):
    membership_plan_id: UUID | None = None
    original_join_date: date | None = None
    claimed_expiry_date: date | None = None
    amount_paid_cents: int | None = Field(default=None, ge=0)
    has_receipt: bool | None = None
    receipt_url: str | None = Field(default=None, max_length=1000)
    member_notes: str | None = Field(default=None, max_length=1000)

    @field_validator("receipt_url")
    @classmethod
    def validate_receipt_url(cls, v: str | None) -> str | None:
        return _validate_safe_receipt_url(v)

