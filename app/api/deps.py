from __future__ import annotations

from dataclasses import dataclass
from datetime import timedelta
from typing import Any

from fastapi import Depends, HTTPException, Request
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.core.logging import user_id_ctx
from app.core.security import decode_access_token, get_client_ip, utc_now
from app.database.models import AdminAccount, AuditLog, User, UserSession
from app.database.session import get_db

bearer_scheme = HTTPBearer(auto_error=False)


@dataclass
class AuthContext:
    user: User
    session_id: str | None


def _ensure_utc(dt):
    if dt is None:
        return None
    if dt.tzinfo is None:
        return dt.replace(tzinfo=utc_now().tzinfo)
    return dt


def get_auth_context(
    auth: HTTPAuthorizationCredentials | None = Depends(bearer_scheme),
    db: Session = Depends(get_db),
) -> AuthContext:
    if not auth or auth.scheme.lower() != "bearer":
        raise HTTPException(status_code=401, detail="Sign in to continue.")

    try:
        claims = decode_access_token(auth.credentials)
    except (ValueError, TypeError):
        raise HTTPException(
            status_code=401,
            detail="Your session has expired. Sign in again.",
        )

    user_id = claims["user_id"]
    session_id = claims.get("session_id")

    user = db.get(User, user_id)
    if not user or not user.is_active:
        raise HTTPException(status_code=401, detail="Your session is no longer valid.")

    # For v2 tokens tied to a session, enforce server-side revocation
    if session_id:
        session_row = db.get(UserSession, session_id)
        now = utc_now()
        if (
            not session_row
            or session_row.user_id != user.user_id
            or session_row.revoked_at is not None
            or (_ensure_utc(session_row.expires_at) is not None and _ensure_utc(session_row.expires_at) <= now)
        ):
            raise HTTPException(
                status_code=401,
                detail="Your session has been revoked or expired. Sign in again.",
            )

    # Throttled last_active_at heartbeat (at most once per 5 minutes) for accurate DAU/WAU/MAU
    now = utc_now()
    last_active = _ensure_utc(user.last_active_at)
    if last_active is None or (now - last_active) >= timedelta(minutes=5):
        user.last_active_at = now
        db.commit()

    user_id_ctx.set(user.user_id)
    return AuthContext(user=user, session_id=session_id)


def get_current_user(ctx: AuthContext = Depends(get_auth_context)) -> User:
    return ctx.user


def require_admin(
    ctx: AuthContext = Depends(get_auth_context),
    db: Session = Depends(get_db),
) -> User:
    """Strict server-side RBAC check requiring role='admin' AND an active admin_accounts entry."""
    user = ctx.user
    if user.role != "admin":
        raise HTTPException(status_code=403, detail="Administrator access required.")

    admin_row = db.scalar(
        select(AdminAccount).where(
            AdminAccount.user_id == user.user_id,
            AdminAccount.is_active.is_(True),
        )
    )
    if not admin_row:
        raise HTTPException(status_code=403, detail="Administrator account is not active.")
    return user


def record_audit_log(
    db: Session,
    action: str,
    actor_user_id: str | None = None,
    target_type: str | None = None,
    target_id: str | None = None,
    request: Request | None = None,
    details: dict[str, Any] | None = None,
) -> None:
    db.add(
        AuditLog(
            actor_user_id=actor_user_id,
            action=action,
            target_type=target_type,
            target_id=target_id,
            ip_address=get_client_ip(request) if request else None,
            details_json=details or {},
        )
    )
