from __future__ import annotations

from typing import Any

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, Field
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.api.deps import get_current_user
from app.core.security import utc_now
from app.database.models import DeviceToken, NotificationHistory, User
from app.database.session import get_db
from app.services.notification_service import (
    get_or_create_notification_preferences,
    send_user_notification,
)

router = APIRouter(tags=["notifications"])


class DeviceRegisterRequest(BaseModel):
    token: str = Field(min_length=16, max_length=512)
    platform: str = Field(default="android", pattern="^(android|ios|web)$")
    device_name: str | None = Field(default=None, max_length=128)
    app_version: str | None = Field(default=None, max_length=32)


class NotificationPreferenceUpdate(BaseModel):
    push_enabled: bool | None = None
    job_completed_enabled: bool | None = None
    job_failed_enabled: bool | None = None
    verification_required_enabled: bool | None = None
    sound_enabled: bool | None = None
    hide_address_on_lock_screen: bool | None = None
    quiet_hours_start: str | None = Field(default=None, max_length=8)
    quiet_hours_end: str | None = Field(default=None, max_length=8)


@router.post("/api/devices/register", status_code=201)
def register_device_token(
    body: DeviceRegisterRequest,
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> dict[str, Any]:
    """Register or refresh an FCM/APNs push token for the authenticated user."""
    now = utc_now()
    existing = db.scalar(select(DeviceToken).where(DeviceToken.token == body.token))
    if existing:
        existing.user_id = user.user_id
        existing.platform = body.platform
        existing.device_name = body.device_name or existing.device_name
        existing.app_version = body.app_version or existing.app_version
        existing.is_active = True
        existing.last_seen_at = now
        token_row = existing
    else:
        token_row = DeviceToken(
            user_id=user.user_id,
            token=body.token,
            platform=body.platform,
            device_name=body.device_name,
            app_version=body.app_version,
            is_active=True,
            last_seen_at=now,
        )
        db.add(token_row)

    db.commit()
    db.refresh(token_row)
    return {
        "token_id": token_row.token_id,
        "platform": token_row.platform,
        "is_active": token_row.is_active,
        "last_seen_at": token_row.last_seen_at.isoformat() if token_row.last_seen_at else None,
    }


@router.delete("/api/devices/{token}", status_code=204)
def unregister_device_token(
    token: str,
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> None:
    row = db.scalar(
        select(DeviceToken).where(
            DeviceToken.token == token,
            DeviceToken.user_id == user.user_id,
        )
    )
    if not row:
        raise HTTPException(status_code=404, detail="Device token not found.")
    row.is_active = False
    db.commit()


@router.get("/api/notifications/preferences")
def get_notification_preferences(
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> dict[str, Any]:
    pref = get_or_create_notification_preferences(db, user.user_id)
    db.commit()
    return {
        "push_enabled": pref.push_enabled,
        "job_completed_enabled": pref.job_completed_enabled,
        "job_failed_enabled": pref.job_failed_enabled,
        "verification_required_enabled": pref.verification_required_enabled,
        "sound_enabled": pref.sound_enabled,
        "hide_address_on_lock_screen": pref.hide_address_on_lock_screen,
        "quiet_hours_start": pref.quiet_hours_start,
        "quiet_hours_end": pref.quiet_hours_end,
    }


@router.patch("/api/notifications/preferences")
def update_notification_preferences(
    body: NotificationPreferenceUpdate,
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> dict[str, Any]:
    pref = get_or_create_notification_preferences(db, user.user_id)
    for field_name in (
        "push_enabled",
        "job_completed_enabled",
        "job_failed_enabled",
        "verification_required_enabled",
        "sound_enabled",
        "hide_address_on_lock_screen",
        "quiet_hours_start",
        "quiet_hours_end",
    ):
        val = getattr(body, field_name)
        if val is not None:
            setattr(pref, field_name, val)
    db.commit()
    db.refresh(pref)
    return {
        "push_enabled": pref.push_enabled,
        "job_completed_enabled": pref.job_completed_enabled,
        "job_failed_enabled": pref.job_failed_enabled,
        "verification_required_enabled": pref.verification_required_enabled,
        "sound_enabled": pref.sound_enabled,
        "hide_address_on_lock_screen": pref.hide_address_on_lock_screen,
        "quiet_hours_start": pref.quiet_hours_start,
        "quiet_hours_end": pref.quiet_hours_end,
    }


@router.get("/api/notifications/history")
def list_notification_history(
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> list[dict[str, Any]]:
    rows = db.scalars(
        select(NotificationHistory)
        .where(NotificationHistory.user_id == user.user_id)
        .order_by(NotificationHistory.created_at.desc())
        .limit(50)
    ).all()
    return [
        {
            "notification_id": r.notification_id,
            "job_id": r.job_id,
            "event_type": r.event_type,
            "title": r.title,
            "body": r.body,
            "payload": r.payload_json,
            "delivery_status": r.delivery_status,
            "created_at": r.created_at.isoformat() if r.created_at else None,
            "sent_at": r.sent_at.isoformat() if r.sent_at else None,
        }
        for r in rows
    ]


@router.post("/api/notifications/test")
def send_test_notification(
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> dict[str, Any]:
    pref = get_or_create_notification_preferences(db, user.user_id)
    now = utc_now()
    history = send_user_notification(
        db=db,
        user_id=user.user_id,
        event_id=f"test:{user.user_id}:{int(now.timestamp())}",
        event_type="job_completed",
        title="SpotLoc notifications are active",
        body="You'll get instant alerts here as soon as a Reel location is ready.",
        data_payload={
            "action": "open_alerts",
            "mascot_state": "detected",
            "sound_cue": "spotloc_detected" if pref.sound_enabled else "silent",
        },
    )
    return {
        "notification_id": history.notification_id,
        "delivery_status": history.delivery_status,
        "devices_targeted": history.devices_targeted,
        "devices_succeeded": history.devices_succeeded,
    }
