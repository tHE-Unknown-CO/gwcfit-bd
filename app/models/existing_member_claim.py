import uuid
from datetime import date, datetime

from sqlalchemy import Boolean, Date, DateTime, ForeignKey, Integer, String
from sqlalchemy.dialects.postgresql import JSONB, UUID
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.models.base import Base, EnterpriseMixin, TenantMixin


class ExistingMemberClaim(TenantMixin, EnterpriseMixin, Base):
    __tablename__ = "existing_member_claims"

    invitation_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("invitations.id", ondelete="CASCADE"), nullable=False, index=True
    )
    user_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), ForeignKey("users.id", ondelete="SET NULL"), nullable=True, index=True
    )
    member_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), ForeignKey("members.id", ondelete="SET NULL"), nullable=True, index=True
    )
    claimed_name: Mapped[str] = mapped_column(String(180), nullable=False)
    claimed_phone: Mapped[str] = mapped_column(String(40), nullable=False, index=True)
    claimed_email: Mapped[str | None] = mapped_column(String(320), nullable=True)
    membership_plan_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), ForeignKey("membership_plans.id", ondelete="SET NULL"), nullable=True
    )
    original_join_date: Mapped[date] = mapped_column(Date, nullable=False)
    claimed_expiry_date: Mapped[date] = mapped_column(Date, nullable=False)
    amount_paid_cents: Mapped[int] = mapped_column(Integer, default=0, server_default="0", nullable=False)
    currency: Mapped[str] = mapped_column(String(3), default="USD", server_default="USD", nullable=False)
    has_receipt: Mapped[bool] = mapped_column(Boolean, default=False, server_default="false", nullable=False)
    receipt_url: Mapped[str | None] = mapped_column(String(1000), nullable=True)
    extracted_data: Mapped[dict] = mapped_column(JSONB, default=dict, server_default="{}", nullable=False)
    member_notes: Mapped[str | None] = mapped_column(String(1000), nullable=True)
    status: Mapped[str] = mapped_column(
        String(40), default="pending_review", server_default="pending_review", nullable=False, index=True
    )
    clarification_notes: Mapped[str | None] = mapped_column(String(1000), nullable=True)
    rejection_reason: Mapped[str | None] = mapped_column(String(500), nullable=True)
    verified_plan_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), ForeignKey("membership_plans.id", ondelete="SET NULL"), nullable=True
    )
    verified_join_date: Mapped[date | None] = mapped_column(Date, nullable=True)
    verified_expiry_date: Mapped[date | None] = mapped_column(Date, nullable=True)
    verified_amount_cents: Mapped[int | None] = mapped_column(Integer, nullable=True)
    reviewed_by: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), ForeignKey("users.id", ondelete="SET NULL"), nullable=True
    )
    reviewed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    extra_data: Mapped[dict] = mapped_column("metadata", JSONB, default=dict, server_default="{}", nullable=False)

    invitation = relationship("Invitation")
    user = relationship("User", foreign_keys=[user_id])
    member = relationship("Member", foreign_keys=[member_id])
    membership_plan = relationship("MembershipPlan", foreign_keys=[membership_plan_id])
    verified_plan = relationship("MembershipPlan", foreign_keys=[verified_plan_id])
    reviewer = relationship("User", foreign_keys=[reviewed_by])

    @property
    def plan_name(self) -> str | None:
        plan = getattr(self, "membership_plan", None)
        return plan.name if plan else None

    @property
    def verified_plan_name(self) -> str | None:
        plan = getattr(self, "verified_plan", None)
        return plan.name if plan else None

    @property
    def reviewer_name(self) -> str | None:
        rev = getattr(self, "reviewer", None)
        return rev.full_name if rev else None
