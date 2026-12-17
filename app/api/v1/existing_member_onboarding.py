from uuid import UUID

from fastapi import APIRouter, Depends, Query, Request, Response, status
from sqlalchemy.orm import Session

from app.api.v1.auth import _set_refresh_cookie

from app.database.session import get_db
from app.dependencies.auth import get_current_user
from app.models.user import User
from app.schemas.auth import AuthResponse
from app.schemas.existing_member_onboarding import (
    ExistingMemberBulkInviteRequest,
    ExistingMemberClaimRead,
    ExistingMemberClaimReviewRequest,
    ExistingMemberClaimSubmitRequest,
    ExistingMemberClaimUpdateRequest,
    ExistingMemberInviteCreateRequest,
    ExistingMemberInviteResponse,
    ReceiptScanRequest,
    ReceiptScanResponse,
)
from app.services import existing_member_onboarding as onboarding_service
from app.services.notification_service import publish_gym_payment_reviewers_live

router = APIRouter(prefix="/invitations", tags=["existing-member-onboarding"])


@router.post("/existing-member", response_model=ExistingMemberInviteResponse, status_code=status.HTTP_201_CREATED)
def create_existing_member_invitation(
    payload: ExistingMemberInviteCreateRequest,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> ExistingMemberInviteResponse:
    return onboarding_service.create_existing_member_invitation(db, current_user, payload)


@router.post("/existing-members/bulk", response_model=list[ExistingMemberInviteResponse], status_code=status.HTTP_201_CREATED)
def bulk_create_existing_member_invitations(
    payload: ExistingMemberBulkInviteRequest,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> list[ExistingMemberInviteResponse]:
    return onboarding_service.bulk_create_existing_member_invitations(db, current_user, payload)


@router.post("/claims/scan-receipt", response_model=ReceiptScanResponse)
def scan_receipt(payload: ReceiptScanRequest, db: Session = Depends(get_db)) -> ReceiptScanResponse:
    return onboarding_service.scan_receipt(db, payload)


@router.post("/claims/submit", response_model=dict, status_code=status.HTTP_201_CREATED)
def submit_claim(
    payload: ExistingMemberClaimSubmitRequest,
    request: Request,
    response: Response,
    db: Session = Depends(get_db),
) -> dict:
    auth_resp, claim_read = onboarding_service.submit_claim(db, payload)
    _set_refresh_cookie(response, auth_resp.tokens.refresh_token)
    publish_gym_payment_reviewers_live(db, request, claim_read.gym_id)
    return {
        "auth": auth_resp.model_dump(),
        "claim": claim_read.model_dump(),
    }


@router.get("/claims", response_model=list[ExistingMemberClaimRead])
def list_claims(
    status: str | None = Query(default=None),
    skip: int = Query(default=0, ge=0),
    limit: int = Query(default=100, ge=1, le=200),
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> list[ExistingMemberClaimRead]:
    return onboarding_service.list_claims(db, current_user, status_filter=status, skip=skip, limit=limit)


@router.get("/claims/{claim_id}", response_model=ExistingMemberClaimRead)
def get_claim(
    claim_id: UUID,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> ExistingMemberClaimRead:
    return onboarding_service.get_claim(db, current_user, claim_id)


@router.post("/claims/{claim_id}/review", response_model=ExistingMemberClaimRead)
def review_claim(
    claim_id: UUID,
    payload: ExistingMemberClaimReviewRequest,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> ExistingMemberClaimRead:
    return onboarding_service.review_claim(db, current_user, claim_id, payload)


@router.patch("/claims/{claim_id}", response_model=ExistingMemberClaimRead)
def update_claim_clarification(
    claim_id: UUID,
    payload: ExistingMemberClaimUpdateRequest,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> ExistingMemberClaimRead:
    return onboarding_service.update_claim_clarification(db, current_user, claim_id, payload)

