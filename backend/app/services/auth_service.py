"""Authentication: verifying credentials and managing sessions.

Authorization (what a user may do) is not decided here; this module only
establishes identity, issues tokens and describes the signed-in user's
access for the client (`session_payload`).
"""
import uuid
from datetime import datetime, timedelta, timezone
from uuid import UUID

from sqlalchemy import func, select, update
from sqlalchemy.orm import Session

from app.core.config import settings
from app.core.enums import AuditAction, TenantStatus, UserStatus
from app.core.role_permission_catalog import ROLE_WORKSPACES
from app.core.security import (
    burn_password_check,
    create_access_token,
    generate_refresh_token,
    hash_password,
    hash_token,
    verify_password,
)
from app.dependencies.auth import AuthContext, load_auth_context
from app.dependencies.ownership import own_customer_id, own_driver_id
from app.models.branch import Branch
from app.models.tenant import Tenant
from app.models.user import User
from app.models.user_session import UserSession
from app.services.audit_service import log_audit


class AuthError(Exception):
    def __init__(self, status_code: int, detail: str, extra: dict | None = None):
        super().__init__(detail)
        self.status_code = status_code
        self.detail = detail
        self.extra = extra or {}


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _phone_variants(raw: str) -> set[str]:
    """Rwanda numbers are stored either as 07… or +2507…; accept both."""
    variants = {raw}
    if raw.startswith("+250") and len(raw) == 13:
        variants.add("0" + raw[4:])
    elif raw.startswith("0") and len(raw) == 10:
        variants.add("+250" + raw[1:])
    return variants


# ─── Credentials ─────────────────────────────────────────────────────────────

def authenticate(
    db: Session,
    identifier: str,
    password: str,
    tenant_id: UUID | None,
    ip: str | None,
    device: str | None,
) -> User:
    raw = identifier.strip()
    statement = select(User).where(
        User.phone.in_(_phone_variants(raw)) | (func.lower(User.email) == raw.lower())
    )
    if tenant_id is not None:
        statement = statement.where(User.tenant_id == tenant_id)
    candidates = db.scalars(statement).all()

    if not candidates:
        burn_password_check(password)
        raise AuthError(401, "Invalid login credentials.")

    now = _now()
    matches: list[User] = []
    locked = False
    for user in candidates:
        if user.locked_until and user.locked_until > now:
            locked = True
            continue
        if verify_password(password, user.password_hash):
            matches.append(user)
            continue
        user.failed_login_count = (user.failed_login_count or 0) + 1
        if user.failed_login_count >= settings.LOGIN_MAX_FAILED_ATTEMPTS:
            user.locked_until = now + timedelta(minutes=settings.LOGIN_LOCKOUT_MINUTES)
            user.failed_login_count = 0
        log_audit(db, user.tenant_id, AuditAction.LOGIN_FAILED, "user", user.id,
                  user_id=user.id, ip_address=ip, device=device, commit=False)
    db.commit()

    if not matches:
        if locked:
            raise AuthError(
                429,
                f"Too many failed attempts. Try again in {settings.LOGIN_LOCKOUT_MINUTES} minutes.",
            )
        raise AuthError(401, "Invalid login credentials.")

    tenants = {t.id: t for t in db.scalars(
        select(Tenant).where(Tenant.id.in_({u.tenant_id for u in matches}))
    ).all()}
    active = [u for u in matches if tenants[u.tenant_id].status == TenantStatus.ACTIVE]
    if not active:
        status_text = tenants[matches[0].tenant_id].status.value.lower().replace("_", " ")
        raise AuthError(403, f"Company account is {status_text}. Please contact Twende support.")

    if len(active) > 1:
        # The password was right for several companies: let the person choose.
        raise AuthError(
            409,
            "This account belongs to more than one company. Choose one to continue.",
            {"companies": [
                {"tenant_id": str(u.tenant_id), "name": tenants[u.tenant_id].name}
                for u in active
            ]},
        )

    user = active[0]
    if user.status != UserStatus.ACTIVE:
        raise AuthError(403, "User account is inactive or suspended.")
    user.failed_login_count = 0
    user.locked_until = None
    return user


# ─── Sessions ────────────────────────────────────────────────────────────────

def _start_session(
    db: Session,
    user: User,
    ip: str | None,
    device: str | None,
    family_id: UUID | None = None,
) -> tuple[UserSession, str]:
    refresh_token = generate_refresh_token()
    session = UserSession(
        tenant_id=user.tenant_id,
        user_id=user.id,
        family_id=family_id or uuid.uuid4(),
        refresh_token_hash=hash_token(refresh_token),
        expires_at=_now() + timedelta(days=settings.REFRESH_TOKEN_EXPIRE_DAYS),
        last_used_at=_now(),
        ip_address=ip,
        device=device,
    )
    db.add(session)
    db.flush()
    return session, refresh_token


def _token_bundle(db: Session, user: User, session: UserSession, refresh_token: str) -> dict:
    tenant = db.get(Tenant, user.tenant_id)
    ctx = load_auth_context(db, user, tenant, session.id)
    return {
        "access_token": create_access_token(user.id, user.tenant_id, session.id),
        "refresh_token": refresh_token,
        "token_type": "bearer",
        "expires_in": settings.ACCESS_TOKEN_EXPIRE_MINUTES * 60,
        "refresh_expires_at": session.expires_at,
        "session": session_payload(db, ctx),
    }


def login(
    db: Session,
    identifier: str,
    password: str,
    tenant_id: UUID | None,
    ip: str | None,
    device: str | None,
) -> dict:
    user = authenticate(db, identifier, password, tenant_id, ip, device)
    session, refresh_token = _start_session(db, user, ip, device)
    log_audit(db, user.tenant_id, AuditAction.LOGIN, "user_session", session.id,
              user_id=user.id, ip_address=ip, device=device, commit=False)
    bundle = _token_bundle(db, user, session, refresh_token)
    db.commit()
    return bundle


def start_session_for(db: Session, user: User, ip: str | None, device: str | None) -> dict:
    """Signs in a user that was just registered (no password re-check)."""
    session, refresh_token = _start_session(db, user, ip, device)
    log_audit(db, user.tenant_id, AuditAction.LOGIN, "user_session", session.id,
              user_id=user.id, ip_address=ip, device=device, commit=False)
    bundle = _token_bundle(db, user, session, refresh_token)
    db.commit()
    return bundle


def refresh_session(db: Session, refresh_token: str, ip: str | None, device: str | None) -> dict:
    """Rotates the refresh token. Reusing a rotated token revokes the family."""
    session = db.scalar(
        select(UserSession)
        .where(UserSession.refresh_token_hash == hash_token(refresh_token))
        .with_for_update()
    )
    if session is None:
        raise AuthError(401, "Your session has ended. Please sign in again.")

    now = _now()
    if session.revoked_at is not None:
        if session.replaced_by_id is not None:
            # A token that was already exchanged is being replayed: it may be
            # stolen. End every session of this login.
            _revoke(db, UserSession.family_id == session.family_id, "refresh_token_reuse")
            log_audit(db, session.tenant_id, AuditAction.TOKEN_REFRESH_REUSE, "user_session",
                      session.id, user_id=session.user_id, ip_address=ip, device=device,
                      commit=False)
            db.commit()
        raise AuthError(401, "Your session has ended. Please sign in again.")

    if session.expires_at <= now:
        raise AuthError(401, "Your session has expired. Please sign in again.")

    user = db.get(User, session.user_id)
    tenant = db.get(Tenant, session.tenant_id)
    if user is None or user.status != UserStatus.ACTIVE or tenant.status != TenantStatus.ACTIVE:
        _revoke(db, UserSession.id == session.id, "account_inactive")
        db.commit()
        raise AuthError(403, "Your account is not active.")

    new_session, new_refresh = _start_session(db, user, ip or session.ip_address,
                                              device or session.device, session.family_id)
    session.revoked_at = now
    session.revoke_reason = "rotated"
    session.replaced_by_id = new_session.id
    bundle = _token_bundle(db, user, new_session, new_refresh)
    db.commit()
    return bundle


def _revoke(db: Session, condition, reason: str) -> int:
    result = db.execute(
        update(UserSession)
        .where(condition, UserSession.revoked_at.is_(None))
        .values(revoked_at=_now(), revoke_reason=reason)
    )
    return result.rowcount or 0


def revoke_user_sessions(
    db: Session,
    tenant_id: UUID,
    user_id: UUID,
    reason: str,
    keep_session_id: UUID | None = None,
) -> int:
    """Ends a user's sessions (password change, suspension, deletion)."""
    condition = (UserSession.user_id == user_id) & (UserSession.tenant_id == tenant_id)
    if keep_session_id is not None:
        condition = condition & (UserSession.id != keep_session_id)
    return _revoke(db, condition, reason)


def logout(db: Session, ctx: AuthContext, everywhere: bool, ip: str | None, device: str | None) -> int:
    if everywhere:
        count = revoke_user_sessions(db, ctx.tenant_id, ctx.user_id, "logout_all")
    else:
        count = _revoke(db, UserSession.id == ctx.session_id, "logout")
    log_audit(db, ctx.tenant_id, AuditAction.LOGOUT, "user_session", ctx.session_id,
              user_id=ctx.user_id, ip_address=ip, device=device,
              after_state={"all_devices": everywhere}, commit=False)
    db.commit()
    return count


def change_password(
    db: Session,
    ctx: AuthContext,
    current_password: str,
    new_password: str,
    ip: str | None,
    device: str | None,
) -> None:
    if not verify_password(current_password, ctx.user.password_hash):
        raise AuthError(400, "Your current password is not correct.")
    if current_password == new_password:
        raise AuthError(400, "Choose a password different from the current one.")
    user = db.get(User, ctx.user_id)
    user.password_hash = hash_password(new_password)
    # Keep this device signed in; sign out every other device.
    revoke_user_sessions(db, ctx.tenant_id, ctx.user_id, "password_changed",
                         keep_session_id=ctx.session_id)
    log_audit(db, ctx.tenant_id, AuditAction.PASSWORD_CHANGE, "user", ctx.user_id,
              user_id=ctx.user_id, ip_address=ip, device=device, commit=False)
    db.commit()


# ─── What the client needs to know about the signed-in user ──────────────────

def session_payload(db: Session, ctx: AuthContext) -> dict:
    """Identity, company, roles, permissions, branches and workspaces.

    The client uses this to choose dashboards and hide features; the server
    still enforces every permission on every request.
    """
    user, tenant = ctx.user, ctx.tenant
    from app.services.permission_service import get_user_roles

    roles = get_user_roles(db, tenant.id, user.id)

    branch_query = select(Branch).where(Branch.tenant_id == tenant.id).order_by(Branch.name)
    if not ctx.all_branches:
        branch_query = branch_query.where(Branch.id.in_(ctx.branch_ids))
    branches = db.scalars(branch_query).all()

    workspaces = [
        {"key": key, "label": label, "role": code}
        for code, key, label in ROLE_WORKSPACES
        if code in ctx.role_codes and (code != "SYSTEM_ADMINISTRATOR" or ctx.is_platform_admin)
    ]
    if not workspaces and ctx.permissions:
        # Custom company roles without a dedicated workspace.
        workspaces = [{"key": "rental_workspace", "label": "Workspace", "role": None}]

    return {
        "user": {
            "id": str(user.id),
            "name": user.name,
            "email": user.email,
            "phone": user.phone,
            "status": user.status.value,
            "home_branch_id": str(user.branch_id) if user.branch_id else None,
            "two_factor_enabled": user.two_factor_enabled,
        },
        "tenant": {
            "id": str(tenant.id),
            "name": tenant.name,
            "country": tenant.country,
            "currency": tenant.currency,
            "is_platform": tenant.is_platform,
        },
        "roles": [{"code": r.code, "name": r.name} for r in roles],
        "permissions": sorted(ctx.permissions),
        "branches": [{"id": str(b.id), "name": b.name} for b in branches],
        "all_branches": ctx.all_branches,
        "is_platform_admin": ctx.is_platform_admin,
        "workspaces": workspaces,
        "default_workspace": workspaces[0]["key"] if workspaces else None,
        "customer_id": _str(own_customer_id(db, ctx)),
        "driver_id": _str(own_driver_id(db, ctx)),
    }


def _str(value) -> str | None:
    return str(value) if value else None
