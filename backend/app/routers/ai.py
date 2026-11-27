from fastapi import APIRouter, Depends
from sqlalchemy.orm import Session

from app.core.database import get_db
from app.dependencies.auth import get_current_user, get_auth_context, AuthContext
from app.models.user import User
from app.schemas.ai import (
    OcrScanRequest,
    OcrScanResponse,
    DamageDetectionRequest,
    DamageDetectionResponse,
    AskFleetRequest,
    AskFleetResponse,
    SmartMessageDraftRequest,
    SmartMessageDraftResponse,
)
from app.services.ai_service import ai_service
from app.dependencies.permissions import require_permission, require_any_permission

router = APIRouter(prefix="/ai", tags=["intelligent_features"])


@router.post("/ocr-scan", response_model=OcrScanResponse, dependencies=[Depends(require_any_permission("customer.create", "customer.update"))])
def scan_identity_document(
    req: OcrScanRequest,
    ctx: AuthContext = Depends(get_auth_context),
):
    return ai_service.parse_document_ocr(req, ctx.tenant_id)


@router.post("/detect-damage", response_model=DamageDetectionResponse, dependencies=[Depends(require_any_permission("damage.create", "contract.update"))])
def compare_photos_for_damage(
    req: DamageDetectionRequest,
    ctx: AuthContext = Depends(get_auth_context),
):
    return ai_service.detect_photo_damage(req, ctx.tenant_id)


@router.post("/ask-fleet", response_model=AskFleetResponse, dependencies=[Depends(require_permission("report.view"))])
def natural_language_fleet_query(
    req: AskFleetRequest,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    return ai_service.ask_fleet_query(
        db=db,
        tenant_id=current_user.tenant_id,
        req=req,
    )


@router.post("/smart-message", response_model=SmartMessageDraftResponse, dependencies=[Depends(require_any_permission("booking.view", "customer.view"))])
def draft_communication(
    req: SmartMessageDraftRequest,
    current_user: User = Depends(get_current_user),
):
    return ai_service.draft_smart_message(req)

