"""Authentication dependencies: who is calling, and from which company.

`get_auth_context` validates the access token AND the server-side session,
then loads the user's tenant, roles, permissions and branches from the
database. Nothing the client sends about roles, permissions or tenants is
trusted. FastAPI caches the context per request, so routers can depend on it
(or on `get_current_user`) many times at the cost of one load.
"""
from dataclasses import dataclass, field
from datetime import datetime, timezone
from uuid import UUID

import jwt
from fastapi import Depends, HTTPException, Request, status
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.core.database import get_db
from app.core.enums import TenantStatus, UserStatus
from app.core.security import decode_access_token
from app.models.tenant import Tenant
from app.models.user import User
from app.models.user_branch import UserBranch
from app.models.user_session import UserSession
from app.services.permission_service import get_user_permission_keys, get_user_roles

bearer_scheme = HTTPBearer(auto_error=False)


@dataclass(frozen=True)
class AuthContext:
    user: User
    tenant: Tenant
    session_id: UUID
    role_codes: frozenset[str]
    permissions: frozenset[str]
    branch_ids: frozenset[UUID] = field(default_factory=frozenset)

    @property
    def user_id(self) -> UUID:
        return self.user.id

    @property
    def tenant_id(self) -> UUID:
        return self.tenant.id

    @property
    def is_platform_admin(self) -> bool:
        return self.tenant.is_platform and "platform.manage" in self.permissions

    @property
    def all_branches(self) -> bool:
        return self.is_platform_admin or "branch.access_all" in self.permissions

    def has(self, *keys: str) -> bool:
        """True if the user holds ANY of the keys (platform admins hold all)."""
        return self.is_platform_admin or any(k in self.permissions for k in keys)

    def has_all(self, *keys: str) -> bool:
        return self.is_platform_admin or all(k in self.permissions for k in keys)

    def can_access_branch(self, branch_id: UUID | None) -> bool:
        return branch_id is None or self.all_branches or branch_id in self.branch_ids


def _unauthorized(detail: str = "Invalid or expired session.") -> HTTPException:
    return HTTPException(
        status_code=status.HTTP_401_UNAUTHORIZED,
        detail=detail,
        headers={"WWW-Authenticate": "Bearer"},
    )


def load_auth_context(db: Session, user: User, tenant: Tenant, session_id: UUID) -> AuthContext:
    roles = get_user_roles(db, tenant.id, user.id)
    permissions = get_user_permission_keys(db, tenant.id, user.id)
    branch_ids = set(
        db.scalars(
            select(UserBranch.branch_id).where(
                UserBranch.user_id == user.id, UserBranch.tenant_id == tenant.id
            )
        ).all()
    )
    if user.branch_id:
        branch_ids.add(user.branch_id)
    return AuthContext(
        user=user,
        tenant=tenant,
        session_id=session_id,
        role_codes=frozenset(r.code for r in roles),
        permissions=frozenset(permissions),
        branch_ids=frozenset(branch_ids),
    )


def get_auth_context(
    credentials: HTTPAuthorizationCredentials | None = Depends(bearer_scheme),
    db: Session = Depends(get_db),
) -> AuthContext:
    if credentials is None or credentials.scheme.lower() != "bearer":
        raise _unauthorized("Not authenticated.")
    try:
        payload = decode_access_token(credentials.credentials)
        user_id = UUID(payload["sub"])
        tenant_id = UUID(payload["tid"])
        session_id = UUID(payload["sid"])
    except (jwt.InvalidTokenError, KeyError, ValueError, TypeError):
        raise _unauthorized("Invalid or expired access token.")

    now = datetime.now(timezone.utc)
    session = db.get(UserSession, session_id)
    if (
        session is None
        or session.user_id != user_id
        or session.tenant_id != tenant_id
        or session.revoked_at is not None
        or session.expires_at <= now
    ):
        raise _unauthorized("Your session has ended. Please sign in again.")

    user = db.get(User, user_id)
    tenant = db.get(Tenant, tenant_id)
    if user is None or tenant is None or user.tenant_id != tenant_id:
        raise _unauthorized()
    if user.status != UserStatus.ACTIVE:
        raise HTTPException(status.HTTP_403_FORBIDDEN, "Your account is not active.")
    if tenant.status != TenantStatus.ACTIVE:
        raise HTTPException(status.HTTP_403_FORBIDDEN, "Your company account is not active.")

    return load_auth_context(db, user, tenant, session_id)


def get_current_user(ctx: AuthContext = Depends(get_auth_context)) -> User:
    """Backward-compatible dependency used by existing routers."""
    return ctx.user


def require_tenant_access(
    tenant_id: UUID,
    ctx: AuthContext = Depends(get_auth_context),
) -> AuthContext:
    """For /tenants/{tenant_id}/... routes: the path tenant must be the caller's
    own tenant. Only platform administrators may act on other tenants."""
    if tenant_id != ctx.tenant_id and not ctx.is_platform_admin:
        # 404, not 403: do not confirm that another company's ID exists.
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Not found.")
    return ctx


def client_meta(request: Request) -> tuple[str | None, str | None]:
    """IP address and device string for sessions and the audit trail."""
    forwarded = request.headers.get("x-forwarded-for")
    ip = forwarded.split(",")[0].strip() if forwarded else (
        request.client.host if request.client else None
    )
    device = (request.headers.get("user-agent") or "")[:255] or None
    return (ip[:45] if ip else None), device
