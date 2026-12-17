import uuid

from sqlalchemy import ForeignKey, String, Text
from sqlalchemy.dialects.postgresql import UUID
from sqlalchemy.orm import Mapped, mapped_column

from app.models.base import Base, EnterpriseMixin, TenantMixin


class MemberInquiry(TenantMixin, EnterpriseMixin, Base):
    """A prospective or current member inquiry, always scoped to one gym."""

    __tablename__ = "member_inquiries"

    full_name: Mapped[str] = mapped_column(String(180), nullable=False)
    email: Mapped[str | None] = mapped_column(String(320), nullable=True, index=True)
    phone: Mapped[str | None] = mapped_column(String(40), nullable=True, index=True)
    message: Mapped[str | None] = mapped_column(Text, nullable=True)
    status: Mapped[str] = mapped_column(
        String(32), nullable=False, default="new", server_default="new", index=True
    )
    primary_goal: Mapped[str | None] = mapped_column(String(80), nullable=True)
    preferred_contact_time: Mapped[str | None] = mapped_column(String(40), nullable=True)
    interested_plan_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), ForeignKey("membership_plans.id", ondelete="SET NULL"), nullable=True
    )
    # "staff" when entered from the dashboard, "website" when submitted on the public gym page.
    source: Mapped[str] = mapped_column(
        String(40), nullable=False, default="staff", server_default="staff", index=True
    )
    # Legacy IP-derived fingerprint. Retained for existing rows, but no longer used
    # to unlock public membership prices.
    visitor_ip_hash: Mapped[str | None] = mapped_column(String(64), nullable=True, index=True)
    # Keyed hash of a random, browser-specific price access token. The raw token is
    # delivered only in an HttpOnly cookie and is never stored in the database.
    price_access_token_hash: Mapped[str | None] = mapped_column(String(64), nullable=True, index=True)
