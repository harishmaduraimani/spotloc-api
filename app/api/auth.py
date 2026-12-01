from __future__ import annotations

import logging
from datetime import timedelta
from typing import Any

from fastapi import APIRouter, Depends, HTTPException, Request
from pydantic import BaseModel, EmailStr, Field
from sqlalchemy import delete, select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.api.deps import AuthContext, get_auth_context, get_current_user, record_audit_log
from app.core.config import get_settings
from app.core.security import (
    enforce_rate_limit,
    generate_opaque_token,
    get_client_ip,
    hash_opaque_token,
    hash_password,
    issue_access_token,
    utc_now,
    verify_password,
)
from app.database.models import (
    AdminAccount,
    EmailVerificationToken,
    NotificationPreference,
    PasswordResetToken,
    User,
    UserPreference,
    UserProfile,
    UserSession,
)
from app.database.session import get_db
from app.services.email_service import (
    is_smtp_configured,
    send_password_reset_email,
    send_verification_email,
)

logger = logging.getLogger("spotloc.api.auth")

router = APIRouter(prefix="/api/auth", tags=["auth"])


class CredentialsRequest(BaseModel):
    email: EmailStr
    password: str = Field(min_length=10, max_length=128)
    device_name: str | None = Field(default=None, max_length=120)
    platform: str | None = Field(default=None, max_length=32)


class RefreshRequest(BaseModel):
    refresh_token: str = Field(min_length=24, max_length=512)


class LogoutRequest(BaseModel):
    refresh_token: str | None = Field(default=None, max_length=512)


class ForgotPasswordRequest(BaseModel):
    email: EmailStr


class ResetPasswordRequest(BaseModel):
    token: str = Field(min_length=24, max_length=256)
    new_password: str = Field(min_length=10, max_length=128)


class VerifyEmailRequest(BaseModel):
    token: str = Field(min_length=24, max_length=256)


def _ensure_utc(dt):
    if dt is None:
        return None
    if dt.tzinfo is None:
        return dt.replace(tzinfo=utc_now().tzinfo)
    return dt


def _serialize_user_basic(user: User) -> dict[str, Any]:
    return {
        "user_id": user.user_id,
        "email": user.email,
        "role": user.role,
        "plan": user.plan,
        "subscription_status": user.subscription_status,
        "email_verified": user.email_verified,
    }


def _create_session_and_tokens(
    db: Session,
    user: User,
    request: Request,
    device_name: str | None = None,
    platform: str | None = None,
) -> dict[str, Any]:
    settings = get_settings()
    raw_refresh = generate_opaque_token(40)
    refresh_hash = hash_opaque_token(raw_refresh)
    now = utc_now()
    expires_at = now + timedelta(days=settings.refresh_token_ttl_days)

    session = UserSession(
        user_id=user.user_id,
        refresh_token_hash=refresh_hash,
        device_name=device_name,
        platform=platform,
        ip_address=get_client_ip(request),
        user_agent=(request.headers.get("user-agent") or "")[:512] or None,
        expires_at=expires_at,
        last_used_at=now,
    )
    db.add(session)
    db.flush()

    access_token = issue_access_token(
        user_id=user.user_id,
        session_id=session.session_id,
        role=user.role,
    )
    return {
        "access_token": access_token,
        "refresh_token": raw_refresh,
        "session_id": session.session_id,
        "token_type": "bearer",
        "expires_in": settings.access_token_ttl_seconds,
        "user": _serialize_user_basic(user),
    }


@router.post("/register", status_code=201)
def register(
    body: CredentialsRequest,
    request: Request,
    db: Session = Depends(get_db),
) -> dict[str, Any]:
    client_ip = get_client_ip(request)
    enforce_rate_limit(db, f"register:{client_ip}", max_hits=5, period_seconds=3600)

    settings = get_settings()
    normalized_email = body.email.strip().lower()
    is_bootstrap_admin = normalized_email in settings.admin_emails
    now = utc_now()

    user = User(
        email=normalized_email,
        password_hash=hash_password(body.password),
        role="admin" if is_bootstrap_admin else "user",
        plan="free",
        subscription_status="active",
        email_verified=False,
        is_active=True,
        last_active_at=now,
    )
    db.add(user)
    try:
        db.flush()
    except IntegrityError:
        db.rollback()
        raise HTTPException(
            status_code=409,
            detail="An account with this email already exists.",
        )

    db.add(UserProfile(user_id=user.user_id))
    db.add(UserPreference(user_id=user.user_id))
    db.add(NotificationPreference(user_id=user.user_id))

    if is_bootstrap_admin:
        db.add(
            AdminAccount(
                user_id=user.user_id,
                permission_level="superadmin",
                is_active=True,
                granted_by="env_bootstrap",
            )
        )

    # Create email verification token (sent automatically if SMTP is configured)
    raw_verify_token = generate_opaque_token(36)
    db.add(
        EmailVerificationToken(
            token_hash=hash_opaque_token(raw_verify_token),
            user_id=user.user_id,
            expires_at=now + timedelta(hours=24),
        )
    )

    tokens = _create_session_and_tokens(
        db,
        user,
        request,
        device_name=body.device_name,
        platform=body.platform,
    )
    record_audit_log(
        db,
        action="user.register",
        actor_user_id=user.user_id,
        target_type="user",
        target_id=user.user_id,
        request=request,
    )
    db.commit()

    if is_smtp_configured():
        try:
            send_verification_email(user.email, raw_verify_token)
        except Exception as exc:
            logger.warning("Verification email delivery failed (%s)", type(exc).__name__)

    return tokens


@router.post("/login")
def login(
    body: CredentialsRequest,
    request: Request,
    db: Session = Depends(get_db),
) -> dict[str, Any]:
    client_ip = get_client_ip(request)
    enforce_rate_limit(db, f"login:{client_ip}", max_hits=10, period_seconds=900)

    normalized_email = body.email.strip().lower()
    user = db.scalar(select(User).where(User.email == normalized_email))
    if not user or not user.is_active:
        raise HTTPException(status_code=401, detail="Email or password is incorrect.")

    valid, needs_rehash = verify_password(body.password, user.password_hash)
    if not valid:
        raise HTTPException(status_code=401, detail="Email or password is incorrect.")

    # Transparently upgrade legacy PBKDF2-SHA256 hashes to Argon2id on successful login
    if needs_rehash:
        user.password_hash = hash_password(body.password)

    user.last_active_at = utc_now()
    tokens = _create_session_and_tokens(
        db,
        user,
        request,
        device_name=body.device_name,
        platform=body.platform,
    )
    record_audit_log(
        db,
        action="user.login",
        actor_user_id=user.user_id,
        target_type="user",
        target_id=user.user_id,
        request=request,
        details={"password_upgraded": needs_rehash},
    )
    db.commit()
    return tokens


@router.post("/refresh")
def refresh_session(
    body: RefreshRequest,
    request: Request,
    db: Session = Depends(get_db),
) -> dict[str, Any]:
    """Rotate refresh token and issue a new short-lived access token."""
    client_ip = get_client_ip(request)
    enforce_rate_limit(db, f"refresh:{client_ip}", max_hits=60, period_seconds=900)

    token_hash = hash_opaque_token(body.refresh_token)
    session = db.scalar(select(UserSession).where(UserSession.refresh_token_hash == token_hash))
    if not session:
        raise HTTPException(status_code=401, detail="Refresh token is invalid. Sign in again.")

    now = utc_now()
    if session.revoked_at is not None:
        # Refresh token reuse detected -> revoke all sessions for this user immediately
        db.execute(
            update(UserSession)
            .where(UserSession.user_id == session.user_id, UserSession.revoked_at.is_(None))
            .values(revoked_at=now)
        )
        record_audit_log(
            db,
            action="auth.refresh_reuse_detected",
            actor_user_id=session.user_id,
            target_type="session",
            target_id=session.session_id,
            request=request,
        )
        db.commit()
        raise HTTPException(
            status_code=401,
            detail="Session refresh token was already used. Please sign in again.",
        )

    if _ensure_utc(session.expires_at) <= now:
        session.revoked_at = now
        db.commit()
        raise HTTPException(status_code=401, detail="Session expired. Please sign in again.")

    user = db.get(User, session.user_id)
    if not user or not user.is_active:
        raise HTTPException(status_code=401, detail="Account is no longer active.")

    # Revoke old session and rotate to a new refresh token
    session.revoked_at = now
    user.last_active_at = now
    new_tokens = _create_session_and_tokens(
        db,
        user,
        request,
        device_name=session.device_name,
        platform=session.platform,
    )
    db.commit()
    return new_tokens


@router.post("/logout", status_code=204)
def logout(
    body: LogoutRequest | None = None,
    ctx: AuthContext = Depends(get_auth_context),
    request: Request = None,
    db: Session = Depends(get_db),
) -> None:
    now = utc_now()
    if ctx.session_id:
        sess = db.get(UserSession, ctx.session_id)
        if sess and sess.user_id == ctx.user.user_id and sess.revoked_at is None:
            sess.revoked_at = now

    if body and body.refresh_token:
        token_hash = hash_opaque_token(body.refresh_token)
        sess = db.scalar(
            select(UserSession).where(
                UserSession.refresh_token_hash == token_hash,
                UserSession.user_id == ctx.user.user_id,
            )
        )
        if sess and sess.revoked_at is None:
            sess.revoked_at = now

    record_audit_log(
        db,
        action="user.logout",
        actor_user_id=ctx.user.user_id,
        target_type="session",
        target_id=ctx.session_id,
        request=request,
    )
    db.commit()


@router.post("/logout-all", status_code=204)
def logout_all(
    ctx: AuthContext = Depends(get_auth_context),
    request: Request = None,
    db: Session = Depends(get_db),
) -> None:
    now = utc_now()
    db.execute(
        update(UserSession)
        .where(UserSession.user_id == ctx.user.user_id, UserSession.revoked_at.is_(None))
        .values(revoked_at=now)
    )
    record_audit_log(
        db,
        action="user.logout_all",
        actor_user_id=ctx.user.user_id,
        target_type="user",
        target_id=ctx.user.user_id,
        request=request,
    )
    db.commit()


@router.post("/forgot-password")
def forgot_password(
    body: ForgotPasswordRequest,
    request: Request,
    db: Session = Depends(get_db),
) -> dict[str, str]:
    client_ip = get_client_ip(request)
    enforce_rate_limit(db, f"password-reset:{client_ip}", max_hits=5, period_seconds=3600)

    if not is_smtp_configured():
        raise HTTPException(
            status_code=503,
            detail="Password recovery email is not configured on this SpotLoc server.",
        )

    normalized_email = body.email.strip().lower()
    user = db.scalar(select(User).where(User.email == normalized_email))
    if not user:
        return {"message": "If an account exists for that email, a reset link has been sent."}

    raw_token = generate_opaque_token(36)
    token_hash = hash_opaque_token(raw_token)
    now = utc_now()

    db.execute(delete(PasswordResetToken).where(PasswordResetToken.user_id == user.user_id))
    db.add(
        PasswordResetToken(
            token_hash=token_hash,
            user_id=user.user_id,
            expires_at=now + timedelta(hours=1),
        )
    )
    db.commit()

    try:
        send_password_reset_email(user.email, raw_token)
    except Exception as exc:
        logger.error("Password reset email failed (%s)", type(exc).__name__)
        db.execute(delete(PasswordResetToken).where(PasswordResetToken.token_hash == token_hash))
        db.commit()
        raise HTTPException(
            status_code=503,
            detail="SpotLoc could not send the reset email. Try again later or contact support.",
        ) from exc

    return {"message": "If an account exists for that email, a reset link has been sent."}


@router.post("/reset-password")
def reset_password(
    body: ResetPasswordRequest,
    request: Request,
    db: Session = Depends(get_db),
) -> dict[str, str]:
    token_hash = hash_opaque_token(body.token)
    now = utc_now()

    token_row = db.get(PasswordResetToken, token_hash)
    if not token_row or _ensure_utc(token_row.expires_at) <= now:
        raise HTTPException(
            status_code=400,
            detail="This password reset link is invalid or has expired. Request a new one.",
        )

    user = db.get(User, token_row.user_id)
    if not user:
        raise HTTPException(status_code=400, detail="Account no longer exists.")

    user.password_hash = hash_password(body.new_password)
    db.execute(delete(PasswordResetToken).where(PasswordResetToken.user_id == user.user_id))
    # Revoke ALL active sessions on password reset
    db.execute(
        update(UserSession)
        .where(UserSession.user_id == user.user_id, UserSession.revoked_at.is_(None))
        .values(revoked_at=now)
    )
    record_audit_log(
        db,
        action="user.password_reset",
        actor_user_id=user.user_id,
        target_type="user",
        target_id=user.user_id,
        request=request,
    )
    db.commit()
    return {"message": "Your password was reset. Sign in with your new password."}


@router.post("/verify-email")
def verify_email(
    body: VerifyEmailRequest,
    request: Request,
    db: Session = Depends(get_db),
) -> dict[str, str]:
    token_hash = hash_opaque_token(body.token)
    now = utc_now()
    row = db.get(EmailVerificationToken, token_hash)
    if not row or _ensure_utc(row.expires_at) <= now:
        raise HTTPException(status_code=400, detail="Verification link is invalid or expired.")

    user = db.get(User, row.user_id)
    if not user:
        raise HTTPException(status_code=400, detail="Account not found.")

    user.email_verified = True
    db.execute(delete(EmailVerificationToken).where(EmailVerificationToken.user_id == user.user_id))
    record_audit_log(
        db,
        action="user.email_verified",
        actor_user_id=user.user_id,
        target_type="user",
        target_id=user.user_id,
        request=request,
    )
    db.commit()
    return {"message": "Email verified successfully."}


@router.post("/resend-verification")
def resend_verification(
    request: Request,
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> dict[str, str]:
    enforce_rate_limit(db, f"verify-email:{user.user_id}", max_hits=3, period_seconds=3600)
    if user.email_verified:
        return {"message": "Your email is already verified."}
    if not is_smtp_configured():
        raise HTTPException(
            status_code=503,
            detail="Verification email is not configured on this server.",
        )

    raw_token = generate_opaque_token(36)
    db.execute(delete(EmailVerificationToken).where(EmailVerificationToken.user_id == user.user_id))
    db.add(
        EmailVerificationToken(
            token_hash=hash_opaque_token(raw_token),
            user_id=user.user_id,
            expires_at=utc_now() + timedelta(hours=24),
        )
    )
    db.commit()

    try:
        send_verification_email(user.email, raw_token)
    except Exception as exc:
        raise HTTPException(status_code=503, detail="Could not send verification email.") from exc

    return {"message": "Verification email sent."}
