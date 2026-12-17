from uuid import UUID

from datetime import UTC, datetime
from fastapi import APIRouter, Depends, HTTPException, Query, status
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.core.config import get_settings
from app.database.session import get_db
from app.dependencies.auth import get_current_user
from app.dependencies.permissions import require_permission
from app.dependencies.tenant import get_current_gym_id
from app.models.enums import PermissionCode, RoleName
from app.models.user import User
from app.permissions.rbac import has_permission
from app.schemas.reports import AttendanceMethodBreakdown, DashboardStats, PlatformReport
from app.schemas.gym_feedback import GymFeedbackSummary
from app.schemas.ratings import ManagedReview, RatingsDashboard, ReviewReplyUpdate
from app.models.gym_feedback import GymFeedback
from app.models.trainer_feedback import TrainerFeedback
from app.services.cache import cache_service
from app.services.reports import (
    get_attendance_method_breakdown,
    get_dashboard_stats,
    get_gym_feedback_summary,
    get_platform_report,
    get_ratings_dashboard,
)

router = APIRouter(prefix="/reports", tags=["reports"])


def require_ratings_read_access(current_user: User = Depends(get_current_user)) -> User:
    if has_permission(current_user, PermissionCode.MANAGE_REPORTS) or current_user.role == RoleName.RECEPTIONIST.value:
        return current_user
    raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Permission is not allowed.")


def require_ratings_reply_access(current_user: User = Depends(get_current_user)) -> User:
    if (
        current_user.role in {RoleName.GYM_OWNER.value, RoleName.SUPER_ADMIN.value}
        and has_permission(current_user, PermissionCode.MANAGE_REPORTS)
    ):
        return current_user
    raise HTTPException(
        status_code=status.HTTP_403_FORBIDDEN,
        detail="Only gym owners can reply to member reviews.",
    )


@router.get("/dashboard", response_model=DashboardStats)
def dashboard_stats(
    db: Session = Depends(get_db),
    gym_id: UUID = Depends(get_current_gym_id),
    _: User = Depends(require_permission(PermissionCode.MANAGE_REPORTS)),
) -> DashboardStats:
    cache_key = f"pulsefit:cache:dashboard:{gym_id}"
    cached = cache_service.get_json(cache_key)
    if isinstance(cached, dict):
        return DashboardStats(**cached)
    stats = get_dashboard_stats(db, gym_id)
    cache_service.set_json(
        cache_key,
        stats.model_dump(mode="json"),
        get_settings().cache_dashboard_ttl_seconds,
    )
    return stats


@router.get("/attendance-methods", response_model=AttendanceMethodBreakdown)
def attendance_method_breakdown(
    days: int = Query(default=30, ge=1, le=365),
    db: Session = Depends(get_db),
    gym_id: UUID = Depends(get_current_gym_id),
    _: User = Depends(require_permission(PermissionCode.MANAGE_REPORTS)),
) -> AttendanceMethodBreakdown:
    return get_attendance_method_breakdown(db, gym_id, days=days)


@router.get("/gym-feedback", response_model=GymFeedbackSummary)
def gym_feedback(
    db: Session = Depends(get_db), gym_id: UUID = Depends(get_current_gym_id),
    _: User = Depends(require_ratings_read_access),
) -> GymFeedbackSummary:
    return get_gym_feedback_summary(db, gym_id)


@router.get("/ratings", response_model=RatingsDashboard)
def ratings_dashboard(
    db: Session = Depends(get_db), gym_id: UUID = Depends(get_current_gym_id),
    _: User = Depends(require_ratings_read_access),
) -> RatingsDashboard:
    return get_ratings_dashboard(db, gym_id)


@router.put("/ratings/{review_type}/{review_id}/reply", response_model=ManagedReview)
def reply_to_review(
    review_type: str, review_id: UUID, payload: ReviewReplyUpdate,
    db: Session = Depends(get_db), gym_id: UUID = Depends(get_current_gym_id),
    current_user: User = Depends(require_ratings_reply_access),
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
    months: int = Query(default=6, ge=1, le=24),
    db: Session = Depends(get_db),
    _: User = Depends(require_permission(PermissionCode.VIEW_PLATFORM_ANALYTICS)),
) -> PlatformReport:
    return get_platform_report(db, months=months)
