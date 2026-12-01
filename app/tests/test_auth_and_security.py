from __future__ import annotations

import hashlib
import secrets
from datetime import timedelta

from sqlalchemy import select

from app.core.security import generate_opaque_token, hash_opaque_token, utc_now
from app.database.models import EmailVerificationToken, PasswordResetToken, User
from app.database.session import get_session_factory
from app.tests.conftest import auth_headers, register_user


def test_health_and_security_headers(client):
    resp = client.get("/health")
    assert resp.status_code == 200
    assert resp.json()["status"] == "ok"
    assert resp.headers["X-Content-Type-Options"] == "nosniff"
    assert resp.headers["X-Frame-Options"] == "DENY"
    assert "X-Request-ID" in resp.headers

    ready = client.get("/health/ready")
    assert ready.status_code == 200
    assert ready.json()["database"] == "ok"


def test_argon2_registration_and_legacy_pbkdf2_upgrade(client):
    reg = register_user(client, "alice@example.com", "MySecurePass99!", ip="10.0.0.1")
    assert reg["access_token"].startswith("v2.")
    assert reg["refresh_token"]
    assert reg["user"]["email"] == "alice@example.com"

    # Verify stored hash is Argon2id
    with get_session_factory()() as db:
        user = db.scalar(select(User).where(User.email == "alice@example.com"))
        assert user.password_hash.startswith("$argon2")

        # Now simulate a legacy v1 PBKDF2-SHA256 user migrated from SQLite
        salt = secrets.token_bytes(16)
        digest = hashlib.pbkdf2_hmac("sha256", b"LegacyPass1234!", salt, 310_000)
        legacy_hash = f"{salt.hex()}:{digest.hex()}"
        legacy_user = User(
            email="legacy@example.com",
            password_hash=legacy_hash,
            role="user",
            plan="free",
            subscription_status="active",
        )
        db.add(legacy_user)
        db.commit()

    # Legacy user logs in seamlessly
    login_resp = client.post(
        "/api/auth/login",
        json={"email": "legacy@example.com", "password": "LegacyPass1234!"},
        headers={"X-Forwarded-For": "10.0.0.2"},
    )
    assert login_resp.status_code == 200, login_resp.text
    assert login_resp.json()["access_token"].startswith("v2.")

    # Confirm password hash was transparently upgraded to Argon2id
    with get_session_factory()() as db:
        upgraded = db.scalar(select(User).where(User.email == "legacy@example.com"))
        assert upgraded.password_hash.startswith("$argon2")


def test_refresh_rotation_reuse_detection_and_logout_revocation(client):
    reg = register_user(client, "bob@example.com", "StrongPass1234!", ip="10.0.1.1")
    access1 = reg["access_token"]
    refresh1 = reg["refresh_token"]

    # Access /api/me works
    assert client.get("/api/me", headers=auth_headers(access1)).status_code == 200

    # Rotate refresh token
    rot = client.post("/api/auth/refresh", json={"refresh_token": refresh1})
    assert rot.status_code == 200, rot.text
    access2 = rot.json()["access_token"]
    refresh2 = rot.json()["refresh_token"]
    assert refresh2 != refresh1

    # Old access token (old session) is immediately revoked
    assert client.get("/api/me", headers=auth_headers(access1)).status_code == 401
    # New access token works
    assert client.get("/api/me", headers=auth_headers(access2)).status_code == 200

    # Reusing already-rotated refresh1 triggers reuse detection and revokes ALL sessions
    reuse = client.post("/api/auth/refresh", json={"refresh_token": refresh1})
    assert reuse.status_code == 401
    assert client.get("/api/me", headers=auth_headers(access2)).status_code == 401

    # Login fresh and verify explicit logout revokes access immediately
    login = client.post(
        "/api/auth/login",
        json={"email": "bob@example.com", "password": "StrongPass1234!"},
        headers={"X-Forwarded-For": "10.0.1.2"},
    ).json()
    assert client.post("/api/auth/logout", headers=auth_headers(login["access_token"])).status_code == 204
    assert client.get("/api/me", headers=auth_headers(login["access_token"])).status_code == 401


def test_password_reset_revokes_sessions_and_email_verification(client):
    reg = register_user(client, "carol@example.com", "InitialPass123!", ip="10.0.2.1")
    token = reg["access_token"]
    user_id = reg["user"]["user_id"]

    # Inject a valid verification token & reset token to verify both flows deterministically
    raw_verify = generate_opaque_token(36)
    raw_reset = generate_opaque_token(36)
    with get_session_factory()() as db:
        db.add(
            EmailVerificationToken(
                token_hash=hash_opaque_token(raw_verify),
                user_id=user_id,
                expires_at=utc_now() + timedelta(hours=1),
            )
        )
        db.add(
            PasswordResetToken(
                token_hash=hash_opaque_token(raw_reset),
                user_id=user_id,
                expires_at=utc_now() + timedelta(hours=1),
            )
        )
        db.commit()

    assert client.post("/api/auth/verify-email", json={"token": raw_verify}).status_code == 200
    me_after_verify = client.get("/api/me", headers=auth_headers(token)).json()
    assert me_after_verify["email_verified"] is True

    # Reset password -> revokes existing session
    reset_resp = client.post(
        "/api/auth/reset-password",
        json={"token": raw_reset, "new_password": "BrandNewPass999!"},
    )
    assert reset_resp.status_code == 200
    assert client.get("/api/me", headers=auth_headers(token)).status_code == 401

    # New password logs in cleanly
    login_new = client.post(
        "/api/auth/login",
        json={"email": "carol@example.com", "password": "BrandNewPass999!"},
    )
    assert login_new.status_code == 200


def test_cross_user_idor_isolation_and_data_export(client):
    u1 = register_user(client, "user1@example.com", "StrongPass1234!", ip="10.0.3.1")
    u2 = register_user(client, "user2@example.com", "StrongPass1234!", ip="10.0.3.2")

    save_resp = client.post(
        "/api/reels/save",
        headers=auth_headers(u1["access_token"]),
        json={
            "reel_url": "https://www.instagram.com/reel/DVTFZO1Enh5/",
            "business_name": "MoMo Hawker",
            "category": "Food Stall",
            "address": "1 Gandhi Road, Velachery, Chennai",
            "latitude": 12.986,
            "longitude": 80.227,
        },
    )
    assert save_resp.status_code == 201
    reel_id = save_resp.json()["reel_id"]

    # User 2 CANNOT see, edit, or delete User 1's saved location
    assert client.get("/api/reels", headers=auth_headers(u2["access_token"])).json() == []
    assert (
        client.patch(
            f"/api/reels/{reel_id}",
            headers=auth_headers(u2["access_token"]),
            json={"business_name": "Hacked"},
        ).status_code
        == 404
    )
    assert (
        client.delete(
            f"/api/reels/{reel_id}",
            headers=auth_headers(u2["access_token"]),
        ).status_code
        == 404
    )

    # User 1 creates a job; User 2 CANNOT read it
    job_resp = client.post(
        "/api/reel-jobs",
        headers=auth_headers(u1["access_token"]),
        json={"reel_url": "https://www.instagram.com/reel/DVTFZO1Enh5/"},
    )
    assert job_resp.status_code == 202
    job_id = job_resp.json()["job_id"]
    assert client.get(f"/api/reel-jobs/{job_id}", headers=auth_headers(u2["access_token"])).status_code == 404

    # User 1 exports their data
    export_resp = client.get("/api/me/export", headers=auth_headers(u1["access_token"]))
    assert export_resp.status_code == 200
    data = export_resp.json()
    assert data["account"]["email"] == "user1@example.com"
    assert len(data["saved_locations"]) == 1


def test_rate_limit_enforced_persistently(client):
    # Registration limit is 5/hour per IP -> 6th attempt from same IP returns 429
    for idx in range(5):
        resp = client.post(
            "/api/auth/register",
            json={"email": f"rl{idx}@example.com", "password": "StrongPass1234!"},
            headers={"X-Forwarded-For": "203.0.113.77"},
        )
        assert resp.status_code == 201

    sixth = client.post(
        "/api/auth/register",
        json={"email": "rl6@example.com", "password": "StrongPass1234!"},
        headers={"X-Forwarded-For": "203.0.113.77"},
    )
    assert sixth.status_code == 429
