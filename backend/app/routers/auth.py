"""One authentication entry point for every user type.

Staff, owners, drivers, customers and platform administrators all sign in
with POST /auth/login; the response says which workspaces they may open.
"""
from fastapi import APIRouter, Depends, HTTPException, Request, status
from fastapi.responses import JSONResponse
from sqlalchemy.orm import Session

from app.core.database import get_Db
from app.dependencies.auth import AuthContext, client_meta, get_auth_context
from app.schemas.auth import (
    AuthTokens,
    ChangePasswordRequest,
    CompanyChoice,
    CompanyRegistrationRequest,
    CompanyRegistrationResponse,
    LoginRequest,
    LogoutRequest,
    MessageResponse,
    RefreshRequest,
    RegisterRequest,
    SessionInfo,
)
from app.services import auth_service, company_onboarding_service
from app.services.auth_service import AuthError

router = APIRouter(prefix="/auth", tags=["Authentication & Onboarding"])


def _auth_error(err: AuthError):
    if err.extra:
        return JSONResponse(status_code=err.status_code, content={"detail": err.detail, **err.extra})
    raise HTTPException(status_code=err.status_code, detail=err.detail)


@router.post("/login", response_model=AuthTokens, responses={409: {"description": "Choose a company"}})
def login(data: LoginRequest, request: Request, db: Session = Depends(get_Db)):
    ip, device = client_meta(request)
    try:
        return auth_service.login(db, data.identifier, data.password, data.tenant_id, ip, device)
    except AuthError as err:
        return _auth_error(err)


@router.post("/refresh", response_model=AuthTokens)
def refresh(data: RefreshRequest, request: Request, db: Session = Depends(get_Db)):
    ip, device = client_meta(request)
    try:
        return auth_service.refresh_session(db, data.refresh_token, ip, device)
    except AuthError as err:
        return _auth_error(err)


@router.post("/logout", response_model=MessageResponse)
def logout(
    request: Request,
    data: LogoutRequest | None = None,
    ctx: AuthContext = Depends(get_auth_context),
    db: Session = Depends(get_Db),
):
    ip, device = client_meta(request)
    everywhere = bool(data and data.all_devices)
    auth_service.logout(db, ctx, everywhere, ip, device)
    return {"message": "Signed out of all devices." if everywhere else "Signed out."}


@router.get("/me", response_model=SessionInfo)
def me(ctx: AuthContext = Depends(get_auth_context), db: Session = Depends(get_Db)):
    return auth_service.session_payload(db, ctx)


@router.post("/change-password", response_model=MessageResponse)
def change_password(
    data: ChangePasswordRequest,
    request: Request,
    ctx: AuthContext = Depends(get_auth_context),
    db: Session = Depends(get_Db),
):
    ip, device = client_meta(request)
    try:
        auth_service.change_password(db, ctx, data.current_password, data.new_password, ip, device)
    except AuthError as err:
        return _auth_error(err)
    return {"message": "Password changed. Other devices have been signed out."}


# ─── Onboarding ──────────────────────────────────────────────────────────────

@router.post("/register-company", response_model=CompanyRegistrationResponse,
             status_code=status.HTTP_201_CREATED)
def apply_company_registration(data: CompanyRegistrationRequest, db: Session = Depends(get_Db)):
    tenant = company_onboarding_service.submit_company_registration(db, data)
    return {
        "message": "Company registration request submitted successfully. Awaiting platform administrator approval.",
        "tenant_id": tenant.id,
        "company_name": tenant.name,
        "status": tenant.status,
    }


@router.get("/companies", response_model=list[CompanyChoice])
def list_companies(db: Session = Depends(get_Db)):
    """Active rental companies a customer can create an account with."""
    return [
        {"tenant_id": t.id, "name": t.name}
        for t in company_onboarding_service.list_public_companies(db)
    ]


@router.post("/register", response_model=AuthTokens, status_code=status.HTTP_201_CREATED)
def register(data: RegisterRequest, request: Request, db: Session = Depends(get_Db)):
    """Invited company Owner (invitation_token) or customer (tenant_id)."""
    try:
        user = company_onboarding_service.register(db, data)
    except ValueError as err:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(err))
    ip, device = client_meta(request)
    return auth_service.start_session_for(db, user, ip, device)
