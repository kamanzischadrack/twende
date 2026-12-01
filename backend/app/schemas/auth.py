from datetime import datetime
from uuid import UUID

from pydantic import BaseModel, Field

from app.core.enums import TenantStatus


# ─── Sign in / session ───────────────────────────────────────────────────────

class LoginRequest(BaseModel):
    identifier: str = Field(min_length=3, description="Email or phone number")
    password: str = Field(min_length=8)
    tenant_id: UUID | None = Field(
        default=None,
        description="Only needed when the same credentials exist in several companies.",
    )


class RefreshRequest(BaseModel):
    refresh_token: str = Field(min_length=20)


class LogoutRequest(BaseModel):
    all_devices: bool = False


class ChangePasswordRequest(BaseModel):
    current_password: str = Field(min_length=8)
    new_password: str = Field(min_length=8, max_length=128)


class SessionUser(BaseModel):
    id: str
    name: str
    email: str | None
    phone: str
    status: str
    home_branch_id: str | None
    two_factor_enabled: bool


class SessionTenant(BaseModel):
    id: str
    name: str
    country: str
    currency: str
    is_platform: bool


class SessionRole(BaseModel):
    code: str
    name: str


class SessionBranch(BaseModel):
    id: str
    name: str


class Workspace(BaseModel):
    key: str
    label: str
    role: str | None


class SessionInfo(BaseModel):
    """What the signed-in user is and may access (drives the client UI)."""
    user: SessionUser
    tenant: SessionTenant
    roles: list[SessionRole]
    permissions: list[str]
    branches: list[SessionBranch]
    all_branches: bool
    is_platform_admin: bool
    workspaces: list[Workspace]
    default_workspace: str | None
    customer_id: str | None
    driver_id: str | None


class AuthTokens(BaseModel):
    access_token: str
    refresh_token: str
    token_type: str = "bearer"
    expires_in: int
    refresh_expires_at: datetime
    session: SessionInfo


class CompanyChoice(BaseModel):
    tenant_id: UUID
    name: str


class MessageResponse(BaseModel):
    message: str


# ─── Registration ────────────────────────────────────────────────────────────

class RegisterRequest(BaseModel):
    """Either an invited company Owner (invitation_token) or a customer joining
    a rental company (tenant_id). Staff accounts are created by their company."""
    name: str = Field(min_length=2, max_length=150)
    phone: str = Field(min_length=5, max_length=30)
    email: str | None = None
    password: str = Field(min_length=8, max_length=128)
    invitation_token: str | None = None
    tenant_id: UUID | None = None


class CompanyRegistrationRequest(BaseModel):
    company_name: str = Field(min_length=2, max_length=150)
    country: str = Field(default="Rwanda", max_length=200)
    currency: str = Field(default="RWF", min_length=3, max_length=3)
    contact_name: str = Field(min_length=2, max_length=150)
    contact_email: str | None = None
    contact_phone: str = Field(min_length=5, max_length=30)
    tin_number: str | None = None


class CompanyRegistrationResponse(BaseModel):
    message: str
    tenant_id: UUID
    company_name: str
    status: TenantStatus


class CompanyApprovalResponse(BaseModel):
    message: str
    tenant_id: UUID
    company_name: str
    status: TenantStatus
    invitation_token: str
