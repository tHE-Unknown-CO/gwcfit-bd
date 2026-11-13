from uuid import UUID

from datetime import UTC, datetime
from fastapi import APIRouter, Depends, HTTPException
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.database.session import get_db
from app.dependencies.permissions import require_permission
from app.dependencies.tenant import get_current_gym_id
from app.models.enums import PermissionCode
from app.models.user import User
from app.schemas.reports import DashboardStats, PlatformReport
from app.schemas.gym_feedback import GymFeedbackSummary
from app.schemas.ratings import ManagedReview, RatingsDashboard, ReviewReplyUpdate
from app.models.gym_feedback import GymFeedback
from app.models.trainer_feedback import TrainerFeedback
from app.services.reports import get_dashboard_stats, get_gym_feedback_summary, get_platform_report, get_ratings_dashboard

router = APIRouter(prefix="/reports", tags=["reports"])


@router.get("/dashboard", response_model=DashboardStats)
def dashboard_stats(
    db: Session = Depends(get_db),
    gym_id: UUID = Depends(get_current_gym_id),
    _: User = Depends(require_permission(PermissionCode.MANAGE_REPORTS)),
) -> DashboardStats:
    return get_dashboard_stats(db, gym_id)


@router.get("/gym-feedback", response_model=GymFeedbackSummary)
def gym_feedback(
    db: Session = Depends(get_db), gym_id: UUID = Depends(get_current_gym_id),
    _: User = Depends(require_permission(PermissionCode.MANAGE_REPORTS)),
) -> GymFeedbackSummary:
    return get_gym_feedback_summary(db, gym_id)


@router.get("/ratings", response_model=RatingsDashboard)
def ratings_dashboard(
    db: Session = Depends(get_db), gym_id: UUID = Depends(get_current_gym_id),
    _: User = Depends(require_permission(PermissionCode.MANAGE_REPORTS)),
) -> RatingsDashboard:
    return get_ratings_dashboard(db, gym_id)


@router.put("/ratings/{review_type}/{review_id}/reply", response_model=ManagedReview)
def reply_to_review(
    review_type: str, review_id: UUID, payload: ReviewReplyUpdate,
    db: Session = Depends(get_db), gym_id: UUID = Depends(get_current_gym_id),
    current_user: User = Depends(require_permission(PermissionCode.MANAGE_REPORTS)),
) -> ManagedReview:
    model = GymFeedback if review_type == "gym" else TrainerFeedback if review_type == "trainer" else None
    if model is None:
        raise HTTPException(404, "Review was not found.")
    review = db.scalar(select(model).where(model.id == review_id, model.gym_id == gym_id, model.is_active.is_(True)))
    if review is None:
        raise HTTPException(404, "Review was not found.")
    review.owner_reply = payload.reply.strip()
    review.replied_at = datetime.now(UTC)
    review.replied_by = current_user.id
    review.updated_by = current_user.id
    db.commit()
    return next(row for row in get_ratings_dashboard(db, gym_id).reviews if row.id == review_id and row.review_type == review_type)


@router.get("/platform", response_model=PlatformReport)
def platform_report(
    db: Session = Depends(get_db),
    _: User = Depends(require_permission(PermissionCode.VIEW_PLATFORM_ANALYTICS)),
) -> PlatformReport:
    return get_platform_report(db)
