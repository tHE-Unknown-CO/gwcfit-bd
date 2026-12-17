from datetime import datetime, time
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError
from uuid import UUID

from typing import Literal
from pydantic import BaseModel, Field, model_validator


class NotificationRead(BaseModel):
    id: UUID
    title: str
    body: str
    channel: str
    read_at: datetime | None = None
    created_at: datetime
    status: str
    gym_name: str | None = None
    category: str = "general"
    important: bool = False
    route: str | None = None
    resource_id: str | None = None


class PushDevice(BaseModel):
    token: str = Field(min_length=20, max_length=250, pattern=r"^(ExponentPushToken|ExpoPushToken)\[[A-Za-z0-9_-]+\]$")


class DeliveryReview(BaseModel):
    note: str = Field(min_length=1, max_length=500)

    @model_validator(mode="after")
    def validate_note(self):
        self.note = self.note.strip()
        if not self.note:
            raise ValueError("A review note is required")
        return self


class NotificationPreferenceUpdate(BaseModel):
    category: str = Field(min_length=1, max_length=80, pattern=r"^[a-z][a-z0-9_]*$")
    channel: Literal["in_app", "push", "email", "sms", "whatsapp"]
    enabled: bool
    consent_version: str | None = Field(default=None, min_length=1, max_length=80)
    quiet_start: time | None = None
    quiet_end: time | None = None
    timezone: str | None = Field(default=None, max_length=80)

    @model_validator(mode="after")
    def validate_consent(self):
        if (self.quiet_start is None) != (self.quiet_end is None) or (self.quiet_start is not None and self.quiet_start == self.quiet_end):
            raise ValueError("Provide distinct quiet-hour start and end times")
        if any(value is not None and value.tzinfo is not None for value in (self.quiet_start, self.quiet_end)):
            raise ValueError("Quiet-hour times must be local times without an offset")
        if self.timezone:
            try:
                ZoneInfo(self.timezone)
            except (ZoneInfoNotFoundError, ValueError):
                raise ValueError("Invalid timezone")
        if self.category == "security" and self.channel == "in_app" and not self.enabled:
            raise ValueError("Security notifications must remain available in app")
        if self.enabled and (self.category == "promotion" or self.channel in {"email", "sms", "whatsapp"}) and not self.consent_version:
            raise ValueError("Explicit consent version is required")
        return self


class BroadcastNotificationRequest(BaseModel):
    title: str = Field(min_length=2, max_length=180)
    body: str = Field(min_length=4, max_length=1200)
    audience: Literal["all_owners", "active_owners", "trial_owners", "gym"] = "all_owners"
    gym_id: UUID | None = None
    include_staff: bool = False
    important: bool = False

    @model_validator(mode="after")
    def validate_audience(self):
        self.title = self.title.strip()
        self.body = self.body.strip()
        if not self.title or not self.body:
            raise ValueError("Title and message body are required.")
        if self.audience == "gym" and self.gym_id is None:
            raise ValueError("Select a target gym when audience is 'gym'.")
        return self


class BroadcastNotificationResponse(BaseModel):
    recipients_count: int
    message: str


class NotificationBulkDeleteRequest(BaseModel):
    notification_ids: list[UUID] = Field(min_length=1, max_length=200)


class NotificationBulkDeleteResponse(BaseModel):
    status: str = "deleted"
    deleted_count: int
    deleted_ids: list[UUID]
