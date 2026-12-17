from collections import defaultdict
from datetime import UTC, datetime, time, timedelta
from uuid import UUID

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.models.attendance import Attendance, AttendanceVerificationAttempt
from app.models.billing import Payment, Subscription
from app.models.enums import GymStatus, PaymentStatus, RoleName
from app.models.gym import Gym
from app.models.user import User
from app.models.member import Member
from app.models.trainer import Trainer
from app.models.gym_feedback import GymFeedback
from app.models.trainer_feedback import TrainerFeedback
from app.schemas.gym_feedback import GymFeedbackReview, GymFeedbackSummary
from app.schemas.ratings import ManagedReview, RatingTrendPoint, RatingsDashboard, TrainerRatingPerformance
from app.schemas.reports import (
    AttendanceMethodBreakdown,
    DashboardStats,
    PlatformGymPoint,
    PlatformReport,
    PlatformRevenuePoint,
)
from app.services.attendance_verification import gym_day_window


def get_dashboard_stats(db: Session, gym_id: UUID) -> DashboardStats:
    gym = db.get(Gym, gym_id)
    if gym is not None:
        start_of_day, end_of_day, _, local_today = gym_day_window(gym)
        today = local_today
    else:
        today = datetime.now(UTC).date()
        start_of_day = datetime.combine(today, time.min, tzinfo=UTC)
        end_of_day = start_of_day + timedelta(days=1)
    start_of_month = datetime(today.year, today.month, 1, tzinfo=UTC)

    active_members = db.scalar(
        select(func.count(Member.id)).where(Member.gym_id == gym_id, Member.is_active.is_(True))
    ) or 0
    trainers = db.scalar(
        select(func.count(Trainer.id)).where(Trainer.gym_id == gym_id, Trainer.is_active.is_(True))
    ) or 0
    checkins_today = db.scalar(
        select(func.count(Attendance.id)).where(
            Attendance.gym_id == gym_id,
            Attendance.check_in_at >= start_of_day,
            Attendance.check_in_at < end_of_day,
            Attendance.is_active.is_(True),
        )
    ) or 0
    revenue_cents_this_month = db.scalar(
        select(func.coalesce(func.sum(Payment.amount_cents), 0)).where(
            Payment.gym_id == gym_id,
            Payment.paid_at >= start_of_month,
            Payment.status == "paid",
            Payment.is_active.is_(True),
        )
    ) or 0

    return DashboardStats(
        active_members=active_members,
        trainers=trainers,
        checkins_today=checkins_today,
        revenue_cents_this_month=revenue_cents_this_month,
    )


def get_attendance_method_breakdown(db: Session, gym_id: UUID, *, days: int = 30) -> AttendanceMethodBreakdown:
    bounded_days = min(max(int(days or 30), 1), 365)
    cutoff = datetime.now(UTC) - timedelta(days=bounded_days)
    grouped_rows = db.execute(
        select(
            Attendance.source,
            Attendance.verification_method,
            func.count(Attendance.id),
        )
        .where(
            Attendance.gym_id == gym_id,
            Attendance.is_active.is_(True),
            Attendance.check_in_at >= cutoff,
        )
        .group_by(Attendance.source, Attendance.verification_method)
    ).all()

    total = 0
    nfc = 0
    qr_code = 0
    manual = 0
    other = 0
    by_method: dict[str, int] = defaultdict(int)
    for source_val, verification_method, count in grouped_rows:
        cnt = int(count or 0)
        total += cnt
        src = (source_val or "").lower()
        if src == "nfc":
            nfc += cnt
        elif src == "qr_code":
            qr_code += cnt
        elif src == "manual":
            manual += cnt
        else:
            other += cnt
        key = verification_method or src or "unknown"
        by_method[key] += cnt

    rejected_attempts = (
        db.scalar(
            select(func.count(AttendanceVerificationAttempt.id)).where(
                AttendanceVerificationAttempt.gym_id == gym_id,
                AttendanceVerificationAttempt.outcome == "rejected",
                AttendanceVerificationAttempt.created_at >= cutoff,
            )
        )
        or 0
    )
    return AttendanceMethodBreakdown(
        days=bounded_days,
        total=total,
        nfc=nfc,
        qr_code=qr_code,
        manual=manual,
        other=other,
        rejected_attempts=int(rejected_attempts),
        by_verification_method=dict(sorted(by_method.items())),
    )


def get_gym_feedback_summary(db: Session, gym_id: UUID) -> GymFeedbackSummary:
    rows = list(db.scalars(select(GymFeedback).where(
        GymFeedback.gym_id == gym_id, GymFeedback.is_active.is_(True),
    ).order_by(GymFeedback.updated_at.desc()).limit(200)).all())
    distribution = {star: 0 for star in range(1, 6)}
    for row in rows:
        distribution[row.rating] += 1
    members = {member.id: member.member_name for member in db.scalars(select(Member).where(
        Member.gym_id == gym_id, Member.id.in_([row.member_id for row in rows]),
    )).all()} if rows else {}
    reviews = [GymFeedbackReview(
        id=row.id, member_id=row.member_id, member_name=members.get(row.member_id, "Former member"),
        review_month=row.review_month, rating=row.rating, feedback_text=row.feedback_text,
        created_at=row.created_at, updated_at=row.updated_at,
    ) for row in rows]
    return GymFeedbackSummary(
        average_rating=round(sum(row.rating for row in rows) / len(rows), 1) if rows else 0,
        total_reviews=len(rows), star_distribution=distribution, reviews=reviews,
    )


def get_ratings_dashboard(db: Session, gym_id: UUID) -> RatingsDashboard:
    gym_rows = list(db.scalars(select(GymFeedback).where(
        GymFeedback.gym_id == gym_id, GymFeedback.is_active.is_(True),
    ).order_by(GymFeedback.created_at.desc()).limit(500)).all())
    trainer_rows = list(db.scalars(select(TrainerFeedback).where(
        TrainerFeedback.gym_id == gym_id, TrainerFeedback.is_active.is_(True),
    ).order_by(TrainerFeedback.created_at.desc()).limit(500)).all())
    member_ids = {row.member_id for row in [*gym_rows, *trainer_rows]}
    trainer_ids = {row.trainer_id for row in trainer_rows}
    members = {row.id: row.member_name for row in db.scalars(select(Member).where(
        Member.gym_id == gym_id, Member.id.in_(member_ids),
    )).all()} if member_ids else {}
    trainers = {row.id: row.full_name for row in db.scalars(select(Trainer).where(
        Trainer.gym_id == gym_id, Trainer.id.in_(trainer_ids),
    )).all()} if trainer_ids else {}

    reviews = [ManagedReview(
        id=row.id, review_type="gym", member_id=row.member_id,
        member_name=members.get(row.member_id, "Former member"), review_month=row.review_month,
        rating=row.rating, feedback=row.feedback_text, owner_reply=row.owner_reply,
        replied_at=row.replied_at, created_at=row.created_at, updated_at=row.updated_at,
    ) for row in gym_rows]
    reviews.extend(ManagedReview(
        id=row.id, review_type="trainer", member_id=row.member_id,
        member_name=members.get(row.member_id, "Former member"), trainer_id=row.trainer_id,
        trainer_name=trainers.get(row.trainer_id, "Former trainer"), review_month=row.review_month,
        rating=row.rating, feedback=row.feedback_text or row.feedback_option,
        owner_reply=row.owner_reply, replied_at=row.replied_at,
        created_at=row.created_at, updated_at=row.updated_at,
    ) for row in trainer_rows)
    reviews.sort(key=lambda row: row.updated_at, reverse=True)

    distribution = {star: 0 for star in range(1, 6)}
    for row in gym_rows:
        distribution[row.rating] += 1
    all_rows = [*gym_rows, *trainer_rows]
    replied = sum(1 for row in all_rows if row.owner_reply)

    by_trainer: dict[UUID, list[TrainerFeedback]] = defaultdict(list)
    for row in trainer_rows:
        by_trainer[row.trainer_id].append(row)
    performance = [TrainerRatingPerformance(
        trainer_id=trainer_id, trainer_name=trainers.get(trainer_id, "Former trainer"),
        average_rating=round(sum(row.rating for row in rows) / len(rows), 1), total_reviews=len(rows),
    ) for trainer_id, rows in by_trainer.items()]
    performance.sort(key=lambda row: (-row.average_rating, -row.total_reviews, row.trainer_name))

    now = datetime.now(UTC)
    trends = []
    for offset in range(5, -1, -1):
        month_index = now.year * 12 + now.month - 1 - offset
        year, zero_month = divmod(month_index, 12)
        month = zero_month + 1
        gym_month = [row for row in gym_rows if row.review_month.year == year and row.review_month.month == month]
        trainer_month = [row for row in trainer_rows if row.review_month.year == year and row.review_month.month == month]
        trends.append(RatingTrendPoint(
            period=f"{year:04d}-{month:02d}",
            gym_rating=round(sum(row.rating for row in gym_month) / len(gym_month), 1) if gym_month else 0,
            trainer_rating=round(sum(row.rating for row in trainer_month) / len(trainer_month), 1) if trainer_month else 0,
            review_count=len(gym_month) + len(trainer_month),
        ))

    return RatingsDashboard(
        gym_average_rating=round(sum(row.rating for row in gym_rows) / len(gym_rows), 1) if gym_rows else 0,
        gym_total_reviews=len(gym_rows),
        combined_average_rating=round(sum(row.rating for row in all_rows) / len(all_rows), 1) if all_rows else 0,
        total_reviews=len(all_rows), response_rate=round(replied * 100 / len(all_rows), 1) if all_rows else 0,
        gym_distribution=distribution, trends=trends, trainers=performance, reviews=reviews,
    )


def get_platform_report(db: Session, *, months: int = 6) -> PlatformReport:
    """Build a platform-wide report for the Developer Admin role.

    Aggregation is intentionally done in the service layer so the endpoint
    remains portable across PostgreSQL and the SQLite test database.
    """
    months = min(max(int(months or 6), 1), 24)
    now = datetime.now(UTC)
    start_of_month = datetime(now.year, now.month, 1, tzinfo=UTC)
    expiring_horizon = now + timedelta(days=7)
    gyms = list(db.scalars(select(Gym).where(Gym.is_active.is_(True))).all())
    gym_ids = {gym.id for gym in gyms}
    users = list(db.scalars(select(User).where(User.is_active.is_(True))).all())
    payments = list(db.scalars(select(Payment).where(Payment.is_active.is_(True), Payment.status == PaymentStatus.PAID.value)).all())
    subscriptions = list(db.scalars(select(Subscription).where(Subscription.gym_id.in_(gym_ids))).all()) if gym_ids else []
    gym_reviews = (
        list(db.scalars(select(GymFeedback).where(GymFeedback.gym_id.in_(gym_ids), GymFeedback.is_active.is_(True))).all())
        if gym_ids
        else []
    )

    members = [user for user in users if user.role == RoleName.MEMBER.value and user.gym_id in gym_ids]
    owners = [user for user in users if user.role == RoleName.GYM_OWNER.value and user.gym_id in gym_ids]
    trainers = [user for user in users if user.role == RoleName.TRAINER.value and user.gym_id in gym_ids]
    staff = [user for user in users if user.role == RoleName.RECEPTIONIST.value and user.gym_id in gym_ids]
    active_gym_ids = {gym.id for gym in gyms if gym.status == GymStatus.ACTIVE.value}
    suspended_gym_ids = {gym.id for gym in gyms if gym.status == GymStatus.SUSPENDED.value}

    sub_by_gym: dict[UUID, Subscription] = {}
    free_trial_gyms: set[UUID] = set()
    active_paid_gyms: set[UUID] = set()
    expiring_soon_gyms: set[UUID] = set()
    saas_mrr_cents = 0
    for subscription in subscriptions:
        sub_by_gym[subscription.gym_id] = subscription
        end = subscription.current_period_ends_at
        if end is not None and end.tzinfo is None:
            end = end.replace(tzinfo=UTC)
        if (
            subscription.gym_id in active_gym_ids
            and subscription.status in {"trialing", "trial"}
            and end is not None
            and end >= now
        ):
            free_trial_gyms.add(subscription.gym_id)
        if subscription.status == "active" and subscription.gym_id in active_gym_ids:
            active_paid_gyms.add(subscription.gym_id)
            saas_mrr_cents += int(subscription.amount_cents or 0)
        if (
            subscription.gym_id in active_gym_ids
            and subscription.status in {"active", "trialing", "trial"}
            and end is not None
            and now <= end <= expiring_horizon
        ):
            expiring_soon_gyms.add(subscription.gym_id)

    saas_collected_cents_total = 0
    saas_dues_cents_total = 0
    for gym in gyms:
        raw_invoices = (gym.settings or {}).get("software_invoices", [])
        if isinstance(raw_invoices, list) and raw_invoices:
            for inv in raw_invoices:
                if not isinstance(inv, dict):
                    continue
                inv_status = str(inv.get("status", "paid")).lower()
                amount = int(inv.get("amount_cents") or 0)
                if inv_status == "paid":
                    saas_collected_cents_total += amount
                elif inv_status == "unpaid":
                    saas_dues_cents_total += amount
        elif gym.id in active_paid_gyms:
            saas_collected_cents_total += int(sub_by_gym[gym.id].amount_cents or 0)

    conversion_denominator = len(subscriptions)
    trial_conversion_rate = (
        round((len(active_paid_gyms) * 100.0) / conversion_denominator, 1)
        if conversion_denominator
        else 0.0
    )

    reviews_by_gym: dict[UUID, list[int]] = defaultdict(list)
    for row in gym_reviews:
        reviews_by_gym[row.gym_id].append(int(row.rating))
    total_reviews = len(gym_reviews)
    average_platform_rating = (
        round(sum(int(row.rating) for row in gym_reviews) / total_reviews, 1) if total_reviews else 0.0
    )

    revenue_by_gym: dict[UUID, int] = defaultdict(int)
    revenue_by_month: dict[str, int] = defaultdict(int)
    total_revenue = 0
    this_month_revenue = 0
    for payment in payments:
        if payment.gym_id not in gym_ids:
            continue
        amount = int(payment.amount_cents or 0)
        total_revenue += amount
        revenue_by_gym[payment.gym_id] += amount
        if payment.paid_at is not None:
            paid_at = payment.paid_at if payment.paid_at.tzinfo else payment.paid_at.replace(tzinfo=UTC)
            if paid_at >= start_of_month:
                this_month_revenue += amount
            month_key = paid_at.strftime("%Y-%m")
            revenue_by_month[month_key] += amount

    month_points: list[PlatformRevenuePoint] = []
    year, month = now.year, now.month
    for _ in range(months):
        key = f"{year:04d}-{month:02d}"
        month_points.append(PlatformRevenuePoint(period=key, revenue_cents=revenue_by_month.get(key, 0)))
        month -= 1
        if month == 0:
            year, month = year - 1, 12
    month_points.reverse()

    member_counts: dict[UUID, int] = defaultdict(int)
    for user in members:
        member_counts[user.gym_id] += 1
    gym_points = [
        PlatformGymPoint(
            gym_id=str(gym.id),
            gym_name=gym.name,
            status=gym.status,
            members=member_counts.get(gym.id, 0),
            revenue_cents=revenue_by_gym.get(gym.id, 0),
            saas_plan_name=sub_by_gym[gym.id].plan_name if gym.id in sub_by_gym else None,
            subscription_status=sub_by_gym[gym.id].status if gym.id in sub_by_gym else None,
            saas_amount_cents=int(sub_by_gym[gym.id].amount_cents or 0) if gym.id in sub_by_gym else 0,
            average_rating=(
                round(sum(reviews_by_gym[gym.id]) / len(reviews_by_gym[gym.id]), 1)
                if reviews_by_gym.get(gym.id)
                else 0.0
            ),
            review_count=len(reviews_by_gym.get(gym.id, [])),
        )
        for gym in sorted(gyms, key=lambda item: (revenue_by_gym.get(item.id, 0), member_counts.get(item.id, 0)), reverse=True)
    ]

    return PlatformReport(
        total_gyms=len(gyms),
        active_gyms=len(active_gym_ids),
        suspended_gyms=len(suspended_gym_ids),
        free_trial_gyms=len(free_trial_gyms),
        total_members=len(members),
        active_members=len(members),
        total_gym_owners=len(owners),
        total_trainers=len(trainers),
        total_staff=len(staff),
        revenue_cents_total=total_revenue,
        revenue_cents_this_month=this_month_revenue,
        saas_mrr_cents=saas_mrr_cents,
        saas_collected_cents_total=saas_collected_cents_total,
        saas_dues_cents_total=saas_dues_cents_total,
        trial_conversion_rate=trial_conversion_rate,
        expiring_soon_gyms=len(expiring_soon_gyms),
        average_platform_rating=average_platform_rating,
        total_reviews=total_reviews,
        revenue_by_month=month_points,
        gyms=gym_points,
    )
