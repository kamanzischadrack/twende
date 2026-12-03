"""Password hashing and token primitives.

- Passwords: Argon2id via pwdlib (PasswordHash.recommended()).
- Access tokens: short-lived JWTs carrying only identity claims
  (user, tenant, session). Roles and permissions are NOT trusted from the
  token; they are loaded from the database on every request.
- Refresh tokens: opaque random strings. Only their SHA-256 hash is stored.
"""
import hashlib
import secrets
from datetime import datetime, timedelta, timezone
from uuid import UUID

import jwt
from pwdlib import PasswordHash

from app.core.config import settings

password_hash = PasswordHash.recommended()

ACCESS_TOKEN_TYPE = "access"

# Used to keep login timing similar when the identifier does not exist.
_DUMMY_HASH = password_hash.hash("twende-timing-equaliser")


def hash_password(password: str) -> str:
    return password_hash.hash(password)


def verify_password(plain_password: str, hashed_password: str) -> bool:
    return password_hash.verify(plain_password, hashed_password)


def burn_password_check(plain_password: str) -> None:
    """Spend the same time as a real check when no account matched."""
    password_hash.verify(plain_password, _DUMMY_HASH)


def create_access_token(user_id: UUID, tenant_id: UUID, session_id: UUID) -> str:
    now = datetime.now(timezone.utc)
    payload = {
        "sub": str(user_id),
        "tid": str(tenant_id),
        "sid": str(session_id),
        "type": ACCESS_TOKEN_TYPE,
        "iat": now,
        "exp": now + timedelta(minutes=settings.ACCESS_TOKEN_EXPIRE_MINUTES),
    }
    return jwt.encode(payload, settings.JWT_SECRET_KEY, algorithm=settings.JWT_ALGORITHM)


def decode_access_token(token: str) -> dict:
    """Raises jwt.InvalidTokenError when invalid, expired or not an access token."""
    payload = jwt.decode(
        token,
        settings.JWT_SECRET_KEY,
        algorithms=[settings.JWT_ALGORITHM],
        options={"require": ["exp", "sub", "tid", "sid"]},
    )
    if payload.get("type") != ACCESS_TOKEN_TYPE:
        raise jwt.InvalidTokenError("Not an access token.")
    return payload


def generate_refresh_token() -> str:
    return secrets.token_urlsafe(48)


def hash_token(token: str) -> str:
    return hashlib.sha256(token.encode("utf-8")).hexdigest()
