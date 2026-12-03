from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Request, status
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.core.database import get_Db
from app.schemas.permission import PermissionResponse
from app.services import role_permission_service
from app.core.enums import AuditAction
from app.dependencies.permissions import ensure_can_grant, require_permission, require_any_permission
from app.dependencies.auth import AuthContext, client_meta, get_auth_context, require_tenant_access
from app.models.permission import Permission
from app.services.audit_service import log_audit


def _permission_key(db: Session, tenant_id: UUID, permission_id: UUID) -> str | None:
    return db.scalar(select(Permission.key).where(
        Permission.id == permission_id, Permission.tenant_id == tenant_id))


router = APIRouter(
    dependencies=[Depends(require_tenant_access)],
    prefix="/tenants/{tenant_id}/roles/{role_id}/permissions",
    tags=["Role Permissions"]
)


@router.post(
    "/{permission_id}",
    response_model=PermissionResponse,
    status_code=status.HTTP_201_CREATED
, dependencies=[Depends(require_permission("role.manage"))])
def assign_permission(
    tenant_id: UUID,
    role_id: UUID,
    permission_id: UUID,
    request: Request,
    ctx: AuthContext = Depends(get_auth_context),
    db: Session = Depends(get_Db)
):
    key = _permission_key(db, tenant_id, permission_id)
    if key is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Permission not found.")
    if key.startswith("platform."):
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN,
                            detail="Platform permissions cannot be granted to company roles.")
    ensure_can_grant(ctx, {key})
    ip, device = client_meta(request)
    log_audit(db, tenant_id, AuditAction.PERMISSION_CHANGED, "role", role_id, user_id=ctx.user_id,
              after_state={"granted": key}, ip_address=ip, device=device, commit=False)
    try:
        return role_permission_service.assign_permission_to_role(
            db=db,
            tenant_id=tenant_id,
            role_id=role_id,
            permission_id=permission_id
        )
    except ValueError as error:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=str(error)
        )


@router.get("/", response_model=list[PermissionResponse], dependencies=[Depends(require_any_permission("role.manage", "user.view"))])
def get_role_permissions(
    tenant_id: UUID,
    role_id: UUID,
    db: Session = Depends(get_Db)
):
    try:
        return role_permission_service.get_role_permissions(
            db=db,
            tenant_id=tenant_id,
            role_id=role_id
        )
    except ValueError as error:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=str(error)
        )



@router.delete(
    "/{permission_id}",
    status_code=status.HTTP_204_NO_CONTENT
, dependencies=[Depends(require_permission("role.manage"))])
def remove_permission(
    tenant_id: UUID,
    role_id: UUID,
    permission_id: UUID,
    request: Request,
    ctx: AuthContext = Depends(get_auth_context),
    db: Session = Depends(get_Db)
):
    key = _permission_key(db, tenant_id, permission_id)
    if key is not None:
        ensure_can_grant(ctx, {key})
        ip, device = client_meta(request)
        log_audit(db, tenant_id, AuditAction.PERMISSION_CHANGED, "role", role_id, user_id=ctx.user_id,
                  before_state={"revoked": key}, ip_address=ip, device=device, commit=False)
    removed = role_permission_service.remove_permission_from_role(
        db=db,
        tenant_id=tenant_id,
        role_id=role_id,
        permission_id=permission_id
    )

    if not removed:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Permission assignment not found."
        )

    return None