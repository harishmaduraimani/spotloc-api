from __future__ import annotations

from typing import Any

from fastapi import APIRouter, Depends, HTTPException, Request
from pydantic import BaseModel, Field
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.api.deps import get_current_user, record_audit_log
from app.core.security import utc_now_iso, verify_password
from app.database.models import (
    DeviceToken,
    NotificationHistory,
    NotificationPreference,
    ReelJob,
    SavedLocation,
    User,
    UserPreference,
    UserProfile,
)
from app.database.session import get_db
from app.services.usage_service import get_user_quota_summary

router = APIRouter(tags=["users"])


class ProfileUpdateRequest(BaseModel):
    display_name: str | None = Field(default=None, max_length=120)
    city: str | None = Field(default=None, max_length=120)
    country: str | None = Field(default=None, max_length=120)
    timezone: str | None = Field(default=None, max_length=64)


class PreferenceUpdateRequest(BaseModel):
    nearby_notifications_enabled: bool
    proximity_radius_m: int = Field(default=1000, ge=100, le=10000)
    floating_assistant_enabled: bool | None = None
    mascot_enabled: bool | None = None
    sound_effects_enabled: bool | None = None


class DeleteAccountRequest(BaseModel):
    password: str = Field(min_length=10, max_length=128)


def _get_or_create_preferences(db: Session, user_id: str) -> UserPreference:
    pref = db.get(UserPreference, user_id)
    if not pref:
        pref = UserPreference(user_id=user_id)
        db.add(pref)
        db.commit()
        db.refresh(pref)
    return pref


def _get_or_create_profile(db: Session, user_id: str) -> UserProfile:
    prof = db.get(UserProfile, user_id)
    if not prof:
        prof = UserProfile(user_id=user_id)
        db.add(prof)
        db.commit()
        db.refresh(prof)
    return prof


@router.get("/api/me")
def get_me(
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> dict[str, Any]:
    quota = get_user_quota_summary(db, user)
    profile = _get_or_create_profile(db, user.user_id)
    return {
        "user_id": user.user_id,
        "email": user.email,
        "role": user.role,
        "plan": user.plan,
        "subscription_status": user.subscription_status,
        "email_verified": user.email_verified,
        "created_at": user.created_at.isoformat() if user.created_at else None,
        "profile": {
            "display_name": profile.display_name,
            "city": profile.city,
            "country": profile.country,
            "timezone": profile.timezone,
        },
        **quota,
    }


@router.patch("/api/me")
def update_me(
    body: ProfileUpdateRequest,
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> dict[str, Any]:
    profile = _get_or_create_profile(db, user.user_id)
    if body.display_name is not None:
        profile.display_name = body.display_name.strip() or None
    if body.city is not None:
        profile.city = body.city.strip() or None
    if body.country is not None:
        profile.country = body.country.strip() or None
    if body.timezone is not None:
        profile.timezone = body.timezone.strip() or "UTC"
    db.commit()
    db.refresh(profile)
    return {
        "user_id": user.user_id,
        "email": user.email,
        "profile": {
            "display_name": profile.display_name,
            "city": profile.city,
            "country": profile.country,
            "timezone": profile.timezone,
        },
    }


@router.get("/api/me/export")
def export_my_data(
    request: Request,
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> dict[str, Any]:
    """Export all user-owned account data (profile, preferences, saved locations, jobs, notifications)."""
    profile = _get_or_create_profile(db, user.user_id)
    pref = _get_or_create_preferences(db, user.user_id)
    notif_pref = db.get(NotificationPreference, user.user_id)

    saved = db.scalars(
        select(SavedLocation)
        .where(SavedLocation.user_id == user.user_id)
        .order_by(SavedLocation.created_at.desc())
    ).all()
    jobs = db.scalars(
        select(ReelJob)
        .where(ReelJob.user_id == user.user_id)
        .order_by(ReelJob.created_at.desc())
        .limit(200)
    ).all()
    notifications = db.scalars(
        select(NotificationHistory)
        .where(NotificationHistory.user_id == user.user_id)
        .order_by(NotificationHistory.created_at.desc())
        .limit(200)
    ).all()
    devices = db.scalars(
        select(DeviceToken).where(DeviceToken.user_id == user.user_id)
    ).all()

    record_audit_log(
        db,
        action="user.data_export",
        actor_user_id=user.user_id,
        target_type="user",
        target_id=user.user_id,
        request=request,
    )
    db.commit()

    return {
        "exported_at": utc_now_iso(),
        "account": {
            "user_id": user.user_id,
            "email": user.email,
            "plan": user.plan,
            "subscription_status": user.subscription_status,
            "email_verified": user.email_verified,
            "created_at": user.created_at.isoformat() if user.created_at else None,
        },
        "profile": {
            "display_name": profile.display_name,
            "city": profile.city,
            "country": profile.country,
            "timezone": profile.timezone,
        },
        "preferences": {
            "nearby_notifications_enabled": pref.nearby_notifications_enabled,
            "proximity_radius_m": pref.proximity_radius_m,
            "floating_assistant_enabled": pref.floating_assistant_enabled,
            "mascot_enabled": pref.mascot_enabled,
            "sound_effects_enabled": pref.sound_effects_enabled,
        },
        "notification_preferences": (
            {
                "push_enabled": notif_pref.push_enabled,
                "job_completed_enabled": notif_pref.job_completed_enabled,
                "job_failed_enabled": notif_pref.job_failed_enabled,
                "verification_required_enabled": notif_pref.verification_required_enabled,
                "sound_enabled": notif_pref.sound_enabled,
                "hide_address_on_lock_screen": notif_pref.hide_address_on_lock_screen,
            }
            if notif_pref
            else {}
        ),
        "saved_locations": [
            {
                "reel_id": s.reel_id,
                "reel_url": s.reel_url,
                "business_name": s.business_name,
                "category": s.category,
                "instagram_username": s.instagram_username,
                "address": s.address,
                "latitude": s.latitude,
                "longitude": s.longitude,
                "verification_status": s.verification_status,
                "user_confirmed": s.user_confirmed,
                "notes": s.notes,
                "created_at": s.created_at.isoformat() if s.created_at else None,
            }
            for s in saved
        ],
        "reel_jobs": [
            {
                "job_id": j.job_id,
                "reel_url": j.reel_url,
                "status": j.status,
                "stage": j.stage,
                "created_at": j.created_at.isoformat() if j.created_at else None,
            }
            for j in jobs
        ],
        "notifications": [
            {
                "notification_id": n.notification_id,
                "event_type": n.event_type,
                "title": n.title,
                "body": n.body,
                "delivery_status": n.delivery_status,
                "created_at": n.created_at.isoformat() if n.created_at else None,
            }
            for n in notifications
        ],
        "registered_devices_count": len(devices),
    }


@router.delete("/api/me", status_code=204)
def delete_account(
    body: DeleteAccountRequest,
    request: Request,
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> None:
    valid, _ = verify_password(body.password, user.password_hash)
    if not valid:
        raise HTTPException(status_code=401, detail="Password is incorrect.")

    record_audit_log(
        db,
        action="user.account_deleted",
        actor_user_id=user.user_id,
        target_type="user",
        target_id=user.user_id,
        request=request,
    )
    db.delete(user)
    db.commit()


@router.get("/api/preferences")
def get_preferences(
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> dict[str, Any]:
    pref = _get_or_create_preferences(db, user.user_id)
    return {
        "nearby_notifications_enabled": pref.nearby_notifications_enabled,
        "proximity_radius_m": pref.proximity_radius_m,
        "floating_assistant_enabled": pref.floating_assistant_enabled,
        "mascot_enabled": pref.mascot_enabled,
        "sound_effects_enabled": pref.sound_effects_enabled,
    }


@router.patch("/api/preferences")
def update_preferences(
    body: PreferenceUpdateRequest,
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> dict[str, Any]:
    pref = _get_or_create_preferences(db, user.user_id)
    pref.nearby_notifications_enabled = body.nearby_notifications_enabled
    pref.proximity_radius_m = body.proximity_radius_m
    if body.floating_assistant_enabled is not None:
        pref.floating_assistant_enabled = body.floating_assistant_enabled
    if body.mascot_enabled is not None:
        pref.mascot_enabled = body.mascot_enabled
    if body.sound_effects_enabled is not None:
        pref.sound_effects_enabled = body.sound_effects_enabled
    db.commit()
    db.refresh(pref)
    return {
        "nearby_notifications_enabled": pref.nearby_notifications_enabled,
        "proximity_radius_m": pref.proximity_radius_m,
        "floating_assistant_enabled": pref.floating_assistant_enabled,
        "mascot_enabled": pref.mascot_enabled,
        "sound_effects_enabled": pref.sound_effects_enabled,
    }
