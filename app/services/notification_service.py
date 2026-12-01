from __future__ import annotations

import base64
import json
import logging
import time
from pathlib import Path
from typing import Any

import requests
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import padding
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.core.config import get_settings
from app.core.security import utc_now
from app.database.models import (
    ApiUsage,
    DeviceToken,
    NotificationHistory,
    NotificationPreference,
)

logger = logging.getLogger("spotloc.services.notifications")

_oauth_cache: dict[str, Any] = {"access_token": None, "expires_at": 0.0, "project_id": None}


def _b64url(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode("ascii")


def _load_firebase_service_account() -> dict[str, Any] | None:
    settings = get_settings()
    if settings.firebase_service_account_json:
        try:
            return json.loads(settings.firebase_service_account_json)
        except ValueError:
            logger.error("FIREBASE_SERVICE_ACCOUNT_JSON is not valid JSON")
            return None

    if settings.firebase_service_account_path:
        path = Path(settings.firebase_service_account_path)
        if path.exists():
            try:
                return json.loads(path.read_text(encoding="utf-8"))
            except ValueError:
                logger.error("FIREBASE_SERVICE_ACCOUNT_PATH does not contain valid JSON")
                return None
    return None


def _get_fcm_access_token(service_account: dict[str, Any]) -> tuple[str, str]:
    """Mint & cache an OAuth2 access token for FCM HTTP v1 using the service account RSA key."""
    now = time.time()
    project_id = str(service_account.get("project_id") or "")
    if (
        _oauth_cache["access_token"]
        and _oauth_cache["project_id"] == project_id
        and now < _oauth_cache["expires_at"] - 60
    ):
        return _oauth_cache["access_token"], project_id

    client_email = service_account["client_email"]
    private_key_pem = service_account["private_key"].encode("utf-8")
    token_uri = service_account.get("token_uri") or "https://oauth2.googleapis.com/token"

    header = {"alg": "RS256", "typ": "JWT"}
    claims = {
        "iss": client_email,
        "scope": "https://www.googleapis.com/auth/firebase.messaging",
        "aud": token_uri,
        "iat": int(now),
        "exp": int(now) + 3600,
    }
    signing_input = f"{_b64url(json.dumps(header).encode())}.{_b64url(json.dumps(claims).encode())}"
    private_key = serialization.load_pem_private_key(private_key_pem, password=None)
    signature = private_key.sign(signing_input.encode("ascii"), padding.PKCS1v15(), hashes.SHA256())
    assertion = f"{signing_input}.{_b64url(signature)}"

    resp = requests.post(
        token_uri,
        data={
            "grant_type": "urn:ietf:params:oauth:grant-type:jwt-bearer",
            "assertion": assertion,
        },
        timeout=15,
    )
    resp.raise_for_status()
    token_data = resp.json()
    access_token = token_data["access_token"]
    expires_in = int(token_data.get("expires_in", 3600))
    _oauth_cache["access_token"] = access_token
    _oauth_cache["expires_at"] = now + expires_in
    _oauth_cache["project_id"] = project_id
    return access_token, project_id


def get_or_create_notification_preferences(db: Session, user_id: str) -> NotificationPreference:
    pref = db.get(NotificationPreference, user_id)
    if not pref:
        pref = NotificationPreference(user_id=user_id)
        db.add(pref)
        db.flush()
    return pref


def build_job_notification_content(
    job_id: str,
    status: str,
    result: dict[str, Any] | None,
    error_message: str | None,
    hide_address_on_lock_screen: bool,
    sound_enabled: bool,
) -> tuple[str, str, str, dict[str, Any]]:
    """
    Build user-facing push notification title, body, event_type, and data payload.
    Respects lock-screen address privacy and never claims business verification.
    """
    if status == "failed":
        return (
            "Reel analysis couldn't finish",
            error_message or "Tap to review or retry this Reel in SpotLoc.",
            "job_failed",
            {
                "job_id": job_id,
                "status": "failed",
                "mascot_state": "error",
                "sound_cue": "spotloc_error" if sound_enabled else "silent",
                "action": "open_job",
            },
        )

    business = (result or {}).get("business") or {}
    address_obj = (result or {}).get("address") or {}
    coords = (result or {}).get("coordinates") or {}
    verification = (result or {}).get("verification") or {}

    biz_name = business.get("name") or "New place detected"
    full_address = (
        address_obj.get("full_address")
        or address_obj.get("original_address_text")
        or address_obj.get("reconstructed_address")
        or ""
    )
    has_coords = coords.get("latitude") is not None and coords.get("longitude") is not None
    needs_verify = (
        status == "partially_completed"
        or not has_coords
        or verification.get("postal_code_conflict")
        or verification.get("status") == "needs_confirmation"
    )

    if needs_verify:
        event_type = "verification_required"
        title = f"Review needed: {biz_name}"
        if hide_address_on_lock_screen:
            body = "SpotLoc detected a place — open the app to review and confirm details."
        else:
            body = (
                f"{full_address[:120]} — Verification pending. Tap to confirm on map."
                if full_address
                else "Tap to review address and pin coordinates on the map."
            )
        mascot_state = "verification_required"
        sound_cue = "spotloc_verify" if sound_enabled else "silent"
    else:
        event_type = "job_completed"
        title = f"Spot detected: {biz_name}"
        if hide_address_on_lock_screen:
            body = "Location detected (verification pending). Tap to view details in SpotLoc."
        else:
            body = (
                f"{full_address[:120]} • Verification pending"
                if full_address
                else "Location detected — tap to review and save."
            )
        mascot_state = "detected"
        sound_cue = "spotloc_completed" if sound_enabled else "silent"

    data_payload = {
        "job_id": job_id,
        "status": status,
        "business_name": biz_name,
        "verification_status": verification.get("status") or "user_review_required",
        "mascot_state": mascot_state,
        "sound_cue": sound_cue,
        "hide_address_on_lock_screen": str(hide_address_on_lock_screen).lower(),
        "action": "open_job",
    }
    return title, body, event_type, data_payload


def send_user_notification(
    db: Session,
    user_id: str,
    event_id: str,
    event_type: str,
    title: str,
    body: str,
    data_payload: dict[str, Any],
    job_id: str | None = None,
) -> NotificationHistory:
    """
    Send a deduplicated notification to all active devices of a user via FCM HTTP v1.
    Always records an audit row in notification_history.
    """
    # 1. Deduplication check via unique event_id
    existing = db.scalar(
        select(NotificationHistory).where(NotificationHistory.event_id == event_id)
    )
    if existing:
        return existing

    pref = get_or_create_notification_preferences(db, user_id)

    # 2. Check user notification preferences
    type_allowed = True
    if not pref.push_enabled:
        type_allowed = False
    elif event_type == "job_completed" and not pref.job_completed_enabled:
        type_allowed = False
    elif event_type == "job_failed" and not pref.job_failed_enabled:
        type_allowed = False
    elif event_type == "verification_required" and not pref.verification_required_enabled:
        type_allowed = False

    history = NotificationHistory(
        user_id=user_id,
        job_id=job_id,
        event_id=event_id,
        event_type=event_type,
        title=title,
        body=body,
        payload_json=data_payload,
        channel="fcm",
        delivery_status="queued",
    )
    db.add(history)

    if not type_allowed:
        history.delivery_status = "skipped_disabled"
        db.commit()
        return history

    tokens = db.scalars(
        select(DeviceToken).where(
            DeviceToken.user_id == user_id,
            DeviceToken.is_active.is_(True),
        )
    ).all()

    history.devices_targeted = len(tokens)
    if not tokens:
        history.delivery_status = "stored_no_devices"
        db.commit()
        return history

    service_account = _load_firebase_service_account()
    if not service_account:
        history.delivery_status = "skipped_unconfigured"
        history.error_message = "FCM credentials not configured on server; notification recorded for in-app feed."
        db.commit()
        return history

    # 3. Dispatch to FCM HTTP v1 per registered device token
    succeeded = 0
    last_error: str | None = None
    try:
        access_token, project_id = _get_fcm_access_token(service_account)
        fcm_url = f"https://fcm.googleapis.com/v1/projects/{project_id}/messages:send"
        headers = {
            "Authorization": f"Bearer {access_token}",
            "Content-Type": "application/json",
        }
        sound_cue = data_payload.get("sound_cue", "spotloc_completed")
        channel_id = (
            "spotloc_push_silent"
            if (not pref.sound_enabled or sound_cue == "silent")
            else "spotloc_push_alerts"
        )

        for device in tokens:
            started = time.monotonic()
            message_body: dict[str, Any] = {
                "message": {
                    "token": device.token,
                    "notification": {
                        "title": title,
                        "body": body,
                    },
                    "data": {k: str(v) for k, v in data_payload.items() if v is not None},
                    "android": {
                        "priority": "HIGH",
                        "notification": {
                            "channel_id": channel_id,
                            "sound": sound_cue if pref.sound_enabled and sound_cue != "silent" else None,
                            "visibility": "PRIVATE" if pref.hide_address_on_lock_screen else "PUBLIC",
                        },
                    },
                }
            }
            # Remove None sound key cleanly
            if message_body["message"]["android"]["notification"]["sound"] is None:
                del message_body["message"]["android"]["notification"]["sound"]

            try:
                resp = requests.post(fcm_url, headers=headers, json=message_body, timeout=10)
                latency_ms = int((time.monotonic() - started) * 1000)
                if resp.ok:
                    succeeded += 1
                    db.add(
                        ApiUsage(
                            user_id=user_id,
                            job_id=job_id,
                            provider="fcm",
                            operation="push_send",
                            latency_ms=latency_ms,
                            success=True,
                        )
                    )
                else:
                    err_text = resp.text[:300]
                    last_error = f"FCM HTTP {resp.status_code}: {err_text}"
                    # Deactivate permanently invalid tokens automatically
                    if resp.status_code in {400, 404} and (
                        "UNREGISTERED" in err_text or "INVALID_ARGUMENT" in err_text
                    ):
                        device.is_active = False
                    db.add(
                        ApiUsage(
                            user_id=user_id,
                            job_id=job_id,
                            provider="fcm",
                            operation="push_send",
                            latency_ms=latency_ms,
                            success=False,
                        )
                    )
            except requests.RequestException as exc:
                last_error = str(exc)

        history.devices_succeeded = succeeded
        history.sent_at = utc_now()
        if succeeded == len(tokens):
            history.delivery_status = "sent"
        elif succeeded > 0:
            history.delivery_status = "partial"
            history.error_message = last_error
        else:
            history.delivery_status = "failed"
            history.error_message = last_error

    except Exception as exc:
        logger.exception("FCM dispatch error for event_id=%s", event_id)
        history.delivery_status = "failed"
        history.error_message = str(exc)

    db.commit()
    return history
