from datetime import date
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Query, status
from sqlalchemy import or_, select
from sqlalchemy.orm import Session

from app.api.v1._crud import ensure_assigned_member, get_or_404
from app.database.session import get_db
from app.dependencies.auth import get_current_user
from app.dependencies.permissions import require_permission
from app.dependencies.tenant import get_current_gym_id
from app.models.enums import PermissionCode, RoleName
from app.models.gym import Gym
from app.models.member import Member
from app.models.plans import DietPlan, WorkoutPlan
from app.models.trainer import Trainer
from app.models.user import User
from app.permissions.rbac import has_permission
from app.repositories.base import TenantRepository
from app.schemas.common import MessageResponse
from app.schemas.member_dashboard import DefaultMealCatalogRead, MemberNutritionDaySummary
from app.schemas.plans import (
    DietPlanCreate,
    DietPlanRead,
    DietPlanUpdate,
    GenerateWorkoutDietPlanCreate,
)
from app.services.default_meals import (
    DEFAULT_WORKOUT_MEAL_PLANS,
    _is_trainer_assigned_diet_plan,
    deactivate_overlapping_pulsefit_plans_for_member,
    generate_workout_based_diet_plan,
    serialize_default_meal_catalog,
    sync_member_daily_log_with_active_plan,
)
from app.services.membership_expiry_notifications import gym_local_today
from app.services.workout_metrics import resolve_gym_tz

router = APIRouter(prefix="/diet-plans", tags=["diet plans"])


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


def _trainer_can_access_plan(plan: DietPlan, current_user: User, trainer: Trainer | None) -> bool:
    if trainer is None or getattr(plan, "template_id", None) is not None:
        return False
    return (
        getattr(plan, "trainer_id", None) == trainer.id
        or getattr(plan, "created_by", None) == current_user.id
    )


def _apply_trainer_filter(statement, current_user: User, db: Session):
    statement = statement.where(DietPlan.template_id.is_(None))
    if current_user.role == RoleName.TRAINER.value:
        trainer = _get_current_trainer(db, current_user)
        if trainer is None:
            raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Trainer profile is not configured.")
        return statement.where(or_(DietPlan.trainer_id == trainer.id, DietPlan.created_by == current_user.id))
    return statement


@router.get("", response_model=list[DietPlanRead])
def list_diet_plans(
    skip: int = Query(default=0, ge=0),
    limit: int = Query(default=50, ge=1, le=200),
    db: Session = Depends(get_db),
    gym_id: UUID = Depends(get_current_gym_id),
    current_user: User = Depends(get_current_user),
):
    if not has_permission(current_user, PermissionCode.MANAGE_DIET_PLANS):
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Diet access is required.")

    statement = TenantRepository(DietPlan, db, gym_id).base_query()
    statement = _apply_trainer_filter(statement, current_user, db)
    statement = statement.offset(skip).limit(min(limit, 200))
    return list(db.scalars(statement).all())


@router.post("", response_model=DietPlanRead, status_code=201)
def create_diet_plan(
    payload: DietPlanCreate,
    db: Session = Depends(get_db),
    gym_id: UUID = Depends(get_current_gym_id),
    current_user: User = Depends(get_current_user),
):
    if not has_permission(current_user, PermissionCode.MANAGE_DIET_PLANS):
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Diet access is required.")

    payload_data = payload.model_dump()
    if current_user.role == RoleName.TRAINER.value:
        trainer = _get_current_trainer(db, current_user)
        if trainer is None:
            raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Trainer profile is not configured.")
        if payload_data.get("trainer_id") and payload_data["trainer_id"] != trainer.id:
            raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Trainer may only assign diets to themselves.")
        payload_data["trainer_id"] = trainer.id
        ensure_assigned_member(db, payload.member_id, trainer.id, gym_id)

    plan = TenantRepository(DietPlan, db, gym_id).create(payload_data, actor_id=current_user.id)
    if plan.member_id is not None and hasattr(db, "scalar"):
        target_member = db.scalar(
            select(Member).where(Member.id == plan.member_id, Member.gym_id == gym_id)
        )
        if target_member is not None and _is_trainer_assigned_diet_plan(plan, target_member):
            gym = db.scalar(select(Gym).where(Gym.id == gym_id, Gym.is_active.is_(True)))
            gym_tz = resolve_gym_tz(gym)
            today = gym_local_today(gym)
            deactivate_overlapping_pulsefit_plans_for_member(
                db,
                target_member,
                plan,
                actor_id=current_user.id,
            )
            sync_member_daily_log_with_active_plan(
                db,
                target_member,
                gym,
                target_date=today,
                tz=gym_tz,
                actor_id=current_user.id,
            )
            db.commit()
            db.refresh(plan)
    return plan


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


@router.get("/default-catalog", response_model=DefaultMealCatalogRead)
def get_default_meal_catalog(
    current_user: User = Depends(get_current_user),
) -> DefaultMealCatalogRead:
    if not has_permission(current_user, PermissionCode.MANAGE_DIET_PLANS):
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Diet access is required.")
    return DefaultMealCatalogRead(**serialize_default_meal_catalog())


@router.get("/member/{member_id}/nutrition-day", response_model=MemberNutritionDaySummary)
def get_member_nutrition_day_for_staff(
    member_id: UUID,
    target_date: date | None = Query(default=None),
    db: Session = Depends(get_db),
    gym_id: UUID = Depends(get_current_gym_id),
    current_user: User = Depends(get_current_user),
) -> MemberNutritionDaySummary:
    if not has_permission(current_user, PermissionCode.MANAGE_DIET_PLANS):
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Diet access is required.")

    member = _get_gym_member_or_404(db, member_id, gym_id)
    if current_user.role == RoleName.TRAINER.value:
        trainer = _get_current_trainer(db, current_user)
        if trainer is None:
            raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Trainer profile is not configured.")
        ensure_assigned_member(db, member.id, trainer.id, gym_id)

    gym = db.scalar(select(Gym).where(Gym.id == gym_id, Gym.is_active.is_(True)))
    gym_tz = resolve_gym_tz(gym)
    today = gym_local_today(gym)
    resolved_date = target_date or today
    from app.api.v1.member import _build_nutrition_day_summary

    return _build_nutrition_day_summary(
        db=db,
        member=member,
        gym=gym,
        target_date=resolved_date,
        today=today,
        tz=gym_tz,
    )


@router.delete("/member/{member_id}", response_model=MessageResponse)
def delete_member_diet_plans(
    member_id: UUID,
    db: Session = Depends(get_db),
    gym_id: UUID = Depends(get_current_gym_id),
    current_user: User = Depends(get_current_user),
) -> MessageResponse:
    if not has_permission(current_user, PermissionCode.MANAGE_DIET_PLANS):
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Diet access is required.")

    member = _get_gym_member_or_404(db, member_id, gym_id)
    active_plans = list(
        db.scalars(
            select(DietPlan).where(
                DietPlan.gym_id == gym_id,
                DietPlan.member_id == member.id,
                DietPlan.template_id.is_(None),
                DietPlan.is_active.is_(True),
            )
        ).all()
    )

    if current_user.role == RoleName.TRAINER.value:
        trainer = _get_current_trainer(db, current_user)
        if trainer is None:
            raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Trainer profile is not configured.")
        matching = [plan for plan in active_plans if _trainer_can_access_plan(plan, current_user, trainer)]
        if not matching:
            ensure_assigned_member(db, member.id, trainer.id, gym_id)
    else:
        matching = [plan for plan in active_plans if _is_trainer_assigned_diet_plan(plan, member)]

    for plan in matching:
        plan.is_active = False
        plan.updated_by = current_user.id

    gym = db.scalar(select(Gym).where(Gym.id == gym_id, Gym.is_active.is_(True)))
    sync_member_daily_log_with_active_plan(
        db,
        member,
        gym,
        target_date=gym_local_today(gym),
        tz=resolve_gym_tz(gym),
        actor_id=current_user.id,
    )
    db.commit()
    return MessageResponse(
        message=f"Deleted {len(matching)} assigned meal plan(s) for {member.member_name}."
    )


@router.post("/generate-from-workout", response_model=DietPlanRead, status_code=201)
def generate_and_assign_workout_diet_plan(
    payload: GenerateWorkoutDietPlanCreate,
    db: Session = Depends(get_db),
    gym_id: UUID = Depends(get_current_gym_id),
    current_user: User = Depends(get_current_user),
):
    if not has_permission(current_user, PermissionCode.MANAGE_DIET_PLANS):
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Diet access is required.")

    if payload.workout_key and payload.workout_key.strip().lower() not in DEFAULT_WORKOUT_MEAL_PLANS:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail="Unsupported workout_key for PulseFit meal plan generation.",
        )

    member = _get_gym_member_or_404(db, payload.member_id, gym_id)
    assigned_trainer_id = payload.trainer_id
    if current_user.role == RoleName.TRAINER.value:
        trainer = _get_current_trainer(db, current_user)
        if trainer is None:
            raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Trainer profile is not configured.")
        if assigned_trainer_id and assigned_trainer_id != trainer.id:
            raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Trainer may only assign diets to themselves.")
        assigned_trainer_id = trainer.id
        ensure_assigned_member(db, member.id, trainer.id, gym_id)

    gym = db.scalar(select(Gym).where(Gym.id == gym_id, Gym.is_active.is_(True)))
    today = gym_local_today(gym)
    trainer_workouts = list(
        db.scalars(
            select(WorkoutPlan)
            .where(
                WorkoutPlan.gym_id == gym_id,
                WorkoutPlan.member_id == member.id,
                WorkoutPlan.is_active.is_(True),
            )
            .order_by(WorkoutPlan.created_at.desc())
            .limit(100)
        ).all()
    )

    plan = generate_workout_based_diet_plan(
        db=db,
        member=member,
        gym=gym,
        trainer_workouts=trainer_workouts,
        workout_key=payload.workout_key,
        target_date=payload.target_date or today,
        starts_at=payload.starts_at,
        ends_at=payload.ends_at,
        trainer_id=assigned_trainer_id,
        actor_id=current_user.id,
        as_personal_plan=False,
        custom_title=payload.title,
        calories_override=payload.calories_per_day,
        commit=True,
    )
    deactivate_overlapping_pulsefit_plans_for_member(
        db,
        member,
        plan,
        actor_id=current_user.id,
    )
    sync_member_daily_log_with_active_plan(
        db,
        member,
        gym,
        target_date=today,
        tz=resolve_gym_tz(gym),
        actor_id=current_user.id,
    )
    db.commit()
    db.refresh(plan)
    return plan


@router.get("/{plan_id}", response_model=DietPlanRead)
def get_diet_plan(
    plan_id: UUID,
    db: Session = Depends(get_db),
    gym_id: UUID = Depends(get_current_gym_id),
    current_user: User = Depends(get_current_user),
):
    if not has_permission(current_user, PermissionCode.MANAGE_DIET_PLANS):
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Diet access is required.")

    plan = get_or_404(TenantRepository(DietPlan, db, gym_id), plan_id, "Diet plan")
    if current_user.role == RoleName.TRAINER.value:
        trainer = _get_current_trainer(db, current_user)
        if not _trainer_can_access_plan(plan, current_user, trainer):
            raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Trainer may only access assigned diets.")
    return plan


@router.patch("/{plan_id}", response_model=DietPlanRead)
def update_diet_plan(
    plan_id: UUID,
    payload: DietPlanUpdate,
    db: Session = Depends(get_db),
    gym_id: UUID = Depends(get_current_gym_id),
    current_user: User = Depends(get_current_user),
):
    if not has_permission(current_user, PermissionCode.MANAGE_DIET_PLANS):
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Diet access is required.")

    repo = TenantRepository(DietPlan, db, gym_id)
    plan = get_or_404(repo, plan_id, "Diet plan")
    if current_user.role == RoleName.TRAINER.value:
        trainer = _get_current_trainer(db, current_user)
        if not _trainer_can_access_plan(plan, current_user, trainer):
            raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Trainer may only edit assigned diets.")
        payload_data = payload.model_dump(exclude_unset=True)
        if "trainer_id" in payload_data and payload_data["trainer_id"] != trainer.id:
            raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Trainer may only assign diets to themselves.")
        if payload_data.get("member_id") is not None:
            ensure_assigned_member(db, payload_data["member_id"], trainer.id, gym_id)
    else:
        payload_data = payload.model_dump(exclude_unset=True)

    updated_plan = repo.update(plan, payload_data, actor_id=current_user.id)
    if updated_plan.member_id is not None and hasattr(db, "scalar"):
        target_member = db.scalar(
            select(Member).where(Member.id == updated_plan.member_id, Member.gym_id == gym_id)
        )
        if target_member is not None and _is_trainer_assigned_diet_plan(updated_plan, target_member):
            gym = db.scalar(select(Gym).where(Gym.id == gym_id, Gym.is_active.is_(True)))
            deactivate_overlapping_pulsefit_plans_for_member(
                db,
                target_member,
                updated_plan,
                actor_id=current_user.id,
            )
            sync_member_daily_log_with_active_plan(
                db,
                target_member,
                gym,
                target_date=gym_local_today(gym),
                tz=resolve_gym_tz(gym),
                actor_id=current_user.id,
            )
            db.commit()
            db.refresh(updated_plan)
    return updated_plan


@router.delete("/{plan_id}", response_model=MessageResponse)
def delete_diet_plan(
    plan_id: UUID,
    db: Session = Depends(get_db),
    gym_id: UUID = Depends(get_current_gym_id),
    current_user: User = Depends(get_current_user),
) -> MessageResponse:
    if not has_permission(current_user, PermissionCode.MANAGE_DIET_PLANS):
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Diet access is required.")

    repo = TenantRepository(DietPlan, db, gym_id)
    plan = get_or_404(repo, plan_id, "Diet plan")
    if current_user.role == RoleName.TRAINER.value:
        trainer = _get_current_trainer(db, current_user)
        if not _trainer_can_access_plan(plan, current_user, trainer):
            raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Trainer may only delete assigned diets.")

    member_id = plan.member_id
    repo.deactivate(plan, actor_id=current_user.id)
    if member_id is not None and hasattr(db, "scalar"):
        target_member = db.scalar(
            select(Member).where(Member.id == member_id, Member.gym_id == gym_id)
        )
        if target_member is not None:
            gym = db.scalar(select(Gym).where(Gym.id == gym_id, Gym.is_active.is_(True)))
            sync_member_daily_log_with_active_plan(
                db,
                target_member,
                gym,
                target_date=gym_local_today(gym),
                tz=resolve_gym_tz(gym),
                actor_id=current_user.id,
            )
            db.commit()
    return MessageResponse(message="Diet plan was deactivated.")
