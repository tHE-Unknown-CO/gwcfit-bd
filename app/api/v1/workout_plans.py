from datetime import date
from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Query, status
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.api.v1._crud import ensure_assigned_member, get_or_404
from app.database.session import get_db
from app.dependencies.auth import get_current_user
from app.dependencies.permissions import require_permission
from app.dependencies.tenant import get_current_gym_id
from app.models.enums import PermissionCode, RoleName
from app.models.gym import Gym
from app.models.member import Member
from app.models.plans import WorkoutPlan
from app.models.trainer import Trainer
from app.models.user import User
from app.permissions.rbac import has_permission
from app.repositories.base import TenantRepository
from app.schemas.common import MessageResponse
from app.schemas.member_dashboard import MemberWorkoutScheduleOverview
from app.schemas.plans import (
    DayWiseWorkoutAssignCreate,
    DefaultWorkoutCatalogRead,
    WeeklyProgramAssignCreate,
    WorkoutPlanCreate,
    WorkoutPlanRead,
    WorkoutPlanUpdate,
)
from app.services.default_workouts import (
    DEFAULT_WEEKLY_PROGRAMS,
    DEFAULT_WORKOUT_TYPES,
    _program_workout_days,
    build_day_wise_session_payload,
    build_weekly_schedule_overview,
    normalize_specific_dates,
    serialize_default_workout_catalog,
)
from app.services.membership_expiry_notifications import gym_local_today
from app.services.workout_metrics import resolve_gym_tz

router = APIRouter(prefix="/workout-plans", tags=["workout plans"])


def _get_current_trainer(db: Session, current_user: User) -> Trainer | None:
    if current_user.role != RoleName.TRAINER.value or current_user.gym_id is None:
        return None

    return db.scalar(
        select(Trainer).where(
            Trainer.user_id == current_user.id,
            Trainer.gym_id == current_user.gym_id,
            Trainer.is_active.is_(True),
        )
    )


def _apply_trainer_filter(statement, current_user: User, db: Session):
    if current_user.role == RoleName.TRAINER.value:
        trainer = _get_current_trainer(db, current_user)
        if trainer is None:
            raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Trainer profile is not configured.")
        return statement.where(WorkoutPlan.trainer_id == trainer.id)
    return statement


@router.get("", response_model=list[WorkoutPlanRead])
def list_workout_plans(
    skip: int = Query(default=0, ge=0),
    limit: int = Query(default=50, ge=1, le=200),
    db: Session = Depends(get_db),
    gym_id: UUID = Depends(get_current_gym_id),
    current_user: User = Depends(get_current_user),
):
    if not has_permission(current_user, PermissionCode.MANAGE_WORKOUTS):
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Workout access is required.")

    statement = TenantRepository(WorkoutPlan, db, gym_id).base_query()
    statement = _apply_trainer_filter(statement, current_user, db)
    statement = statement.offset(skip).limit(min(limit, 200))
    return list(db.scalars(statement).all())


@router.post("", response_model=WorkoutPlanRead, status_code=201)
def create_workout_plan(
    payload: WorkoutPlanCreate,
    db: Session = Depends(get_db),
    gym_id: UUID = Depends(get_current_gym_id),
    current_user: User = Depends(get_current_user),
):
    if not has_permission(current_user, PermissionCode.MANAGE_WORKOUTS):
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Workout access is required.")

    payload_data = payload.model_dump()
    if current_user.role == RoleName.TRAINER.value:
        trainer = _get_current_trainer(db, current_user)
        if trainer is None:
            raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Trainer profile is not configured.")
        if payload_data.get("trainer_id") and payload_data["trainer_id"] != trainer.id:
            raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Trainer may only assign workouts to themselves.")
        payload_data["trainer_id"] = trainer.id
        ensure_assigned_member(db, payload.member_id, trainer.id, gym_id)

    return TenantRepository(WorkoutPlan, db, gym_id).create(payload_data, actor_id=current_user.id)


def _get_gym_member_or_404(db: Session, member_id: UUID, gym_id: UUID) -> Member:
    member = db.scalar(
        select(Member).where(
            Member.id == member_id,
            Member.gym_id == gym_id,
            Member.is_active.is_(True),
        )
    )
    if member is not None:
        return member
    other = db.scalar(
        select(Member.id).where(
            Member.id == member_id,
            Member.gym_id != gym_id,
            Member.is_active.is_(True),
        )
    )
    if other is not None:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Member belongs to another gym.")
    raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Member was not found.")


@router.get("/default-catalog", response_model=DefaultWorkoutCatalogRead)
def get_default_workout_catalog(
    current_user: User = Depends(get_current_user),
) -> DefaultWorkoutCatalogRead:
    if not has_permission(current_user, PermissionCode.MANAGE_WORKOUTS):
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Workout access is required.")
    return DefaultWorkoutCatalogRead(**serialize_default_workout_catalog())


@router.get("/member/{member_id}/weekly-schedule", response_model=MemberWorkoutScheduleOverview)
def get_member_weekly_workout_schedule_for_staff(
    member_id: UUID,
    week_offset: Annotated[int, Query(ge=0, le=52)] = 0,
    horizon_days: Annotated[int, Query(ge=7, le=366)] = 60,
    db: Session = Depends(get_db),
    gym_id: UUID = Depends(get_current_gym_id),
    current_user: User = Depends(get_current_user),
) -> MemberWorkoutScheduleOverview:
    if not has_permission(current_user, PermissionCode.MANAGE_WORKOUTS):
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Workout access is required.")

    member = _get_gym_member_or_404(db, member_id, gym_id)
    if current_user.role == RoleName.TRAINER.value:
        trainer = _get_current_trainer(db, current_user)
        if trainer is None:
            raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Trainer profile is not configured.")
        ensure_assigned_member(db, member.id, trainer.id, gym_id)

    gym = db.scalar(select(Gym).where(Gym.id == gym_id, Gym.is_active.is_(True)))
    member_plans = list(
        db.scalars(
            select(WorkoutPlan)
            .where(
                WorkoutPlan.gym_id == gym_id,
                WorkoutPlan.member_id == member.id,
                WorkoutPlan.is_active.is_(True),
            )
            .order_by(WorkoutPlan.created_at.desc())
        ).all()
    )
    gym_tz = resolve_gym_tz(gym)
    today = gym_local_today(gym) if gym is not None else date.today()
    overview = build_weekly_schedule_overview(
        member=member,
        gym=gym,
        trainer_plans=member_plans,
        today=today,
        tz=gym_tz,
        db=db,
        week_offset=week_offset,
        horizon_days=horizon_days,
    )
    return MemberWorkoutScheduleOverview(**overview)


@router.post("/assign-day-wise", response_model=WorkoutPlanRead, status_code=201)
def assign_day_wise_workout(
    payload: DayWiseWorkoutAssignCreate,
    db: Session = Depends(get_db),
    gym_id: UUID = Depends(get_current_gym_id),
    current_user: User = Depends(get_current_user),
):
    if not has_permission(current_user, PermissionCode.MANAGE_WORKOUTS):
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Workout access is required.")

    if payload.workout_key not in DEFAULT_WORKOUT_TYPES:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail=f"Unknown workout_key '{payload.workout_key}'.",
        )

    member = _get_gym_member_or_404(db, payload.member_id, gym_id)
    trainer_id = payload.trainer_id
    if current_user.role == RoleName.TRAINER.value:
        trainer = _get_current_trainer(db, current_user)
        if trainer is None:
            raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Trainer profile is not configured.")
        if trainer_id and trainer_id != trainer.id:
            raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Trainer may only assign workouts to themselves.")
        trainer_id = trainer.id
        ensure_assigned_member(db, member.id, trainer.id, gym_id)
    elif trainer_id is None and member.trainer_id is not None:
        trainer_id = member.trainer_id

    ordered_dates = normalize_specific_dates(list(payload.specific_dates))
    effective_starts_at = payload.starts_at
    effective_ends_at = payload.ends_at
    if ordered_dates and not payload.days:
        if effective_starts_at is None:
            effective_starts_at = ordered_dates[0]
        if effective_ends_at is None:
            effective_ends_at = ordered_dates[-1]

    template, _, sessions = build_day_wise_session_payload(
        workout_key=payload.workout_key,
        days=list(payload.days),
        specific_dates=ordered_dates,
        member=member,
        title=payload.title,
        notes=payload.notes,
        starts_at=effective_starts_at,
        ends_at=effective_ends_at,
    )
    plan_data = {
        "member_id": member.id,
        "trainer_id": trainer_id,
        "title": (payload.title or "").strip() or template.title,
        "goal": template.goal,
        "level": (payload.level or "").strip() or template.level,
        "starts_at": effective_starts_at,
        "ends_at": effective_ends_at,
        "sessions": sessions,
    }
    return TenantRepository(WorkoutPlan, db, gym_id).create(plan_data, actor_id=current_user.id)


@router.post("/assign-weekly-program", response_model=list[WorkoutPlanRead], status_code=201)
def assign_weekly_program_to_member(
    payload: WeeklyProgramAssignCreate,
    db: Session = Depends(get_db),
    gym_id: UUID = Depends(get_current_gym_id),
    current_user: User = Depends(get_current_user),
):
    if not has_permission(current_user, PermissionCode.MANAGE_WORKOUTS):
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Workout access is required.")

    program = DEFAULT_WEEKLY_PROGRAMS.get(payload.program_key)
    if program is None:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail="Unsupported weekly program.",
        )

    member = _get_gym_member_or_404(db, payload.member_id, gym_id)
    trainer_id = payload.trainer_id
    if current_user.role == RoleName.TRAINER.value:
        trainer = _get_current_trainer(db, current_user)
        if trainer is None:
            raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Trainer profile is not configured.")
        if trainer_id and trainer_id != trainer.id:
            raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Trainer may only assign workouts to themselves.")
        trainer_id = trainer.id
        ensure_assigned_member(db, member.id, trainer.id, gym_id)
    elif trainer_id is None and member.trainer_id is not None:
        trainer_id = member.trainer_id

    repo = TenantRepository(WorkoutPlan, db, gym_id)
    created: list[WorkoutPlan] = []
    for wk_key, days in _program_workout_days(program):
        template, _, sessions = build_day_wise_session_payload(
            workout_key=wk_key,
            days=days,
            member=member,
            starts_at=payload.starts_at,
            ends_at=payload.ends_at,
        )
        plan_data = {
            "member_id": member.id,
            "trainer_id": trainer_id,
            "title": template.title,
            "goal": template.goal,
            "level": template.level,
            "starts_at": payload.starts_at,
            "ends_at": payload.ends_at,
            "sessions": sessions,
        }
        created.append(repo.create(plan_data, actor_id=current_user.id))
    return created


@router.get("/{plan_id}", response_model=WorkoutPlanRead)
def get_workout_plan(
    plan_id: UUID,
    db: Session = Depends(get_db),
    gym_id: UUID = Depends(get_current_gym_id),
    current_user: User = Depends(get_current_user),
):
    if not has_permission(current_user, PermissionCode.MANAGE_WORKOUTS):
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Workout access is required.")

    plan = get_or_404(TenantRepository(WorkoutPlan, db, gym_id), plan_id, "Workout plan")
    if current_user.role == RoleName.TRAINER.value:
        trainer = _get_current_trainer(db, current_user)
        if trainer is None or plan.trainer_id != trainer.id:
            raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Trainer may only access assigned workouts.")
    return plan


@router.patch("/{plan_id}", response_model=WorkoutPlanRead)
def update_workout_plan(
    plan_id: UUID,
    payload: WorkoutPlanUpdate,
    db: Session = Depends(get_db),
    gym_id: UUID = Depends(get_current_gym_id),
    current_user: User = Depends(get_current_user),
):
    if not has_permission(current_user, PermissionCode.MANAGE_WORKOUTS):
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Workout access is required.")

    repo = TenantRepository(WorkoutPlan, db, gym_id)
    plan = get_or_404(repo, plan_id, "Workout plan")
    if current_user.role == RoleName.TRAINER.value:
        trainer = _get_current_trainer(db, current_user)
        if trainer is None or plan.trainer_id != trainer.id:
            raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Trainer may only edit assigned workouts.")
        payload_data = payload.model_dump(exclude_unset=True)
        if "trainer_id" in payload_data and payload_data["trainer_id"] != trainer.id:
            raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Trainer may only assign workouts to themselves.")
    else:
        payload_data = payload.model_dump(exclude_unset=True)

    return repo.update(plan, payload_data, actor_id=current_user.id)


@router.delete("/{plan_id}", response_model=MessageResponse)
def delete_workout_plan(
    plan_id: UUID,
    db: Session = Depends(get_db),
    gym_id: UUID = Depends(get_current_gym_id),
    current_user: User = Depends(get_current_user),
) -> MessageResponse:
    if not has_permission(current_user, PermissionCode.MANAGE_WORKOUTS):
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Workout access is required.")

    repo = TenantRepository(WorkoutPlan, db, gym_id)
    plan = get_or_404(repo, plan_id, "Workout plan")
    if current_user.role == RoleName.TRAINER.value:
        trainer = _get_current_trainer(db, current_user)
        if trainer is None or plan.trainer_id != trainer.id:
            raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Trainer may only delete assigned workouts.")

    repo.deactivate(plan, actor_id=current_user.id)
    return MessageResponse(message="Workout plan was deactivated.")
