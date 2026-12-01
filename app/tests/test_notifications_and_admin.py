from __future__ import annotations

import hashlib
import json
import secrets
import sqlite3
from pathlib import Path

from app.core.security import utc_now_iso
from app.database.session import get_session_factory
from app.services.notification_service import (
    build_job_notification_content,
    send_user_notification,
)
from app.tests.conftest import auth_headers, register_user
from scripts.migrate_sqlite_to_postgres import migrate


def test_device_registration_deduplication_and_lockscreen_privacy(client):
    u = register_user(client, "pushuser@example.com", ip="10.3.0.1")
    hdrs = auth_headers(u["access_token"])
    user_id = u["user"]["user_id"]

    # Register Android FCM token
    reg = client.post(
        "/api/devices/register",
        headers=hdrs,
        json={
            "token": "fcm_device_token_example_1234567890",
            "platform": "android",
            "device_name": "Pixel 8",
            "app_version": "2.0.0",
        },
    )
    assert reg.status_code == 201

    # Enable lock-screen address privacy
    pref_resp = client.patch(
        "/api/notifications/preferences",
        headers=hdrs,
        json={"hide_address_on_lock_screen": True, "sound_enabled": True},
    )
    assert pref_resp.status_code == 200
    assert pref_resp.json()["hide_address_on_lock_screen"] is True

    # Build notification content -> address MUST NOT appear in body when lock-screen privacy is enabled
    sample_result = {
        "business": {"name": "MoMo Hawker"},
        "address": {"full_address": "1 Gandhi Road, Velachery, Chennai 600042"},
        "coordinates": {"latitude": 12.986, "longitude": 80.227},
        "verification": {"status": "user_review_required"},
    }
    title, body, evt_type, payload = build_job_notification_content(
        job_id="job_123",
        status="completed",
        result=sample_result,
        error_message=None,
        hide_address_on_lock_screen=True,
        sound_enabled=True,
    )
    assert "MoMo Hawker" in title
    assert "Gandhi Road" not in body
    assert payload["mascot_state"] == "detected"

    # Send notification twice with same event_id -> deduplicated!
    with get_session_factory()() as db:
        h1 = send_user_notification(
            db, user_id, "evt_dedup_1", evt_type, title, body, payload
        )
        h2 = send_user_notification(
            db, user_id, "evt_dedup_1", evt_type, title, body, payload
        )
        assert h1.notification_id == h2.notification_id

    history = client.get("/api/notifications/history", headers=hdrs).json()
    assert len(history) == 1

    # Unregister device on logout
    unreg = client.delete(
        "/api/devices/fcm_device_token_example_1234567890",
        headers=hdrs,
    )
    assert unreg.status_code == 204


def test_admin_rbac_analytics_and_plan_override(client):
    regular = register_user(client, "regular@example.com", ip="10.4.0.1")
    admin = register_user(client, "admin@spotloc.app", ip="10.4.0.2")

    # Regular user MUST be rejected with 403 on all admin routes
    for path in (
        "/api/admin/overview",
        "/api/admin/users",
        "/api/admin/jobs/failed",
        "/api/admin/system-status",
        "/api/admin/audit-logs",
    ):
        assert client.get(path, headers=auth_headers(regular["access_token"])).status_code == 403

    # Bootstrap admin gets real DB analytics
    overview = client.get("/api/admin/overview", headers=auth_headers(admin["access_token"]))
    assert overview.status_code == 200
    data = overview.json()
    assert data["users"]["total"] == 2
    assert data["users"]["dau"] >= 2

    # Admin upgrades regular user to premium with audit trail
    target_uid = regular["user"]["user_id"]
    up = client.patch(
        f"/api/admin/users/{target_uid}/plan",
        headers=auth_headers(admin["access_token"]),
        json={"plan": "premium", "subscription_status": "active", "reason": "Beta tester upgrade"},
    )
    assert up.status_code == 200
    assert up.json()["plan"] == "premium"

    # Regular user now has unlimited saves
    me = client.get("/api/me", headers=auth_headers(regular["access_token"])).json()
    assert me["plan"] == "premium"
    assert me["reel_limit"] is None

    # Audit log recorded the override
    logs = client.get("/api/admin/audit-logs", headers=auth_headers(admin["access_token"])).json()
    assert any(entry["action"] == "admin.user_plan_override" for entry in logs)


def test_sqlite_v1_to_v2_migration_preserves_users_and_reels(tmp_path: Path):
    legacy_db = tmp_path / "legacy_v1.db"
    target_db = tmp_path / "migrated_v2.db"

    salt = secrets.token_bytes(16)
    digest = hashlib.pbkdf2_hmac("sha256", b"OldUserPass123!", salt, 310_000)
    legacy_hash = f"{salt.hex()}:{digest.hex()}"

    conn = sqlite3.connect(str(legacy_db))
    conn.executescript(
        """
        CREATE TABLE users (
            user_id TEXT PRIMARY KEY,
            email TEXT NOT NULL UNIQUE,
            password_hash TEXT NOT NULL,
            plan TEXT NOT NULL DEFAULT 'free',
            subscription_status TEXT NOT NULL DEFAULT 'active',
            created_at TEXT NOT NULL
        );
        CREATE TABLE reels (
            reel_id TEXT PRIMARY KEY,
            user_id TEXT NOT NULL,
            reel_url TEXT NOT NULL,
            instagram_username TEXT,
            business_name TEXT,
            category TEXT,
            address TEXT,
            location_json TEXT NOT NULL,
            verification_status TEXT NOT NULL DEFAULT 'needs_confirmation',
            user_confirmed INTEGER NOT NULL DEFAULT 0,
            created_at TEXT NOT NULL
        );
        CREATE TABLE preferences (
            user_id TEXT PRIMARY KEY,
            nearby_notifications_enabled INTEGER NOT NULL DEFAULT 0,
            proximity_radius_m INTEGER NOT NULL DEFAULT 1000
        );
        CREATE TABLE geocode_cache (
            address_key TEXT PRIMARY KEY,
            result_json TEXT NOT NULL,
            created_at TEXT NOT NULL
        );
        CREATE TABLE reel_jobs (
            job_id TEXT PRIMARY KEY,
            user_id TEXT NOT NULL,
            reel_url TEXT NOT NULL,
            status TEXT NOT NULL,
            stage TEXT NOT NULL,
            result_json TEXT,
            error_message TEXT,
            created_at TEXT NOT NULL,
            updated_at TEXT NOT NULL
        );
        """
    )
    now = utc_now_iso()
    conn.execute(
        "INSERT INTO users VALUES (?, ?, ?, 'free', 'active', ?)",
        ("uid_legacy_1", "migrated@example.com", legacy_hash, now),
    )
    conn.execute("INSERT INTO preferences VALUES (?, 1, 2000)", ("uid_legacy_1",))
    conn.execute(
        "INSERT INTO reels VALUES (?, ?, ?, ?, ?, ?, ?, ?, 'user_confirmed', 1, ?)",
        (
            "reel_legacy_1",
            "uid_legacy_1",
            "https://www.instagram.com/reel/DVTFZO1Enh5/",
            "momohawker",
            "MoMo Hawker",
            "Food",
            "1 Gandhi Road, Chennai",
            json.dumps({"latitude": 12.986, "longitude": 80.227}),
            now,
        ),
    )
    conn.commit()
    conn.close()

    summary = migrate(legacy_db, f"sqlite:///{target_db}", dry_run=False)
    assert summary["stats"]["users"]["migrated"] == 1
    assert summary["stats"]["saved_locations"]["migrated"] == 1
    assert summary["target_counts"]["users"] == 1
    assert summary["target_counts"]["saved_locations"] == 1

    # Re-running migration is idempotent (0 duplicates)
    summary2 = migrate(legacy_db, f"sqlite:///{target_db}", dry_run=False)
    assert summary2["stats"]["users"]["skipped"] == 1
    assert summary2["stats"]["saved_locations"]["skipped"] == 1
