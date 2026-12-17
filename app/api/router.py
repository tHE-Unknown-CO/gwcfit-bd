from fastapi import APIRouter

from app.core.config import get_settings

from app.api.v1 import (
    attendance,
    auth,
    diet_plans,
    developer_portal,
    existing_member_onboarding,
    gyms,
    invitations,
    member,
    member_inquiries,
    members,
    membership_plans,
    membership_checkout,
    notifications,
    payments,
    platform_plans,
    reports,
    staff,
    super_admin,
    trainers,
    users,
    workout_plans,
)

api_router = APIRouter()


@api_router.get("/", tags=["system"])
def api_root() -> dict[str, str]:
    payload: dict[str, str] = {
        "status": "ok",
        "version": "v1",
    }
    if get_settings().environment.lower() not in {"production", "prod"}:
        payload["docs"] = "/docs"
        payload["openapi"] = "/api/v1/openapi.json"
    return payload


api_router.include_router(auth.router)
api_router.include_router(invitations.router)
api_router.include_router(existing_member_onboarding.router)
api_router.include_router(platform_plans.router)
api_router.include_router(developer_portal.router)
api_router.include_router(super_admin.router)
api_router.include_router(gyms.router)
api_router.include_router(member.router)
api_router.include_router(membership_checkout.router)
api_router.include_router(members.router)
api_router.include_router(member_inquiries.router)
api_router.include_router(staff.router)
api_router.include_router(trainers.router)
api_router.include_router(users.router)
api_router.include_router(attendance.router)
api_router.include_router(payments.router)
api_router.include_router(workout_plans.router)
api_router.include_router(diet_plans.router)
api_router.include_router(membership_plans.router)
api_router.include_router(notifications.router)
api_router.include_router(reports.router)
