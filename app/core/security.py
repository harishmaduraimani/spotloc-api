from __future__ import annotations

import base64
import hashlib
import hmac
import json
import re
import secrets
import time
from datetime import datetime, timezone
from typing import Any
from urllib.parse import urlparse

from argon2 import PasswordHasher
from argon2.exceptions import InvalidHashError, VerificationError, VerifyMismatchError
from fastapi import HTTPException, Request
from sqlalchemy import delete, func, select
from sqlalchemy.orm import Session

from app.core.config import get_settings

_argon2 = PasswordHasher(
    time_cost=3,
    memory_cost=65536,
    parallelism=2,
    hash_len=32,
    salt_len=16,
)

ALLOWED_INSTAGRAM_HOSTS = {
    "instagram.com",
    "www.instagram.com",
    "m.instagram.com",
    "instagr.am",
    "www.instagr.am",
}


def utc_now() -> datetime:
    return datetime.now(timezone.utc)


def utc_now_iso() -> str:
    return utc_now().isoformat()


def hash_password(password: str) -> str:
    """Hash a password with Argon2id."""
    return _argon2.hash(password)


def _hash_legacy_pbkdf2(password: str, salt: bytes) -> str:
    digest = hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"), salt, 310_000)
    return f"{salt.hex()}:{digest.hex()}"


def verify_password(password: str, encoded: str) -> tuple[bool, bool]:
    """
    Verify password against Argon2id or legacy PBKDF2-SHA256 hash.
    Returns (is_valid, needs_rehash).
    """
    if not encoded or not isinstance(encoded, str):
        return False, False

    if encoded.startswith("$argon2"):
        try:
            _argon2.verify(encoded, password)
            return True, _argon2.check_needs_rehash(encoded)
        except (VerifyMismatchError, VerificationError, InvalidHashError):
            return False, False

    # Legacy SpotLoc v1 PBKDF2-SHA256 format: "<salt_hex>:<digest_hex>"
    if ":" in encoded:
        try:
            salt_hex, digest_hex = encoded.split(":", 1)
            expected = _hash_legacy_pbkdf2(password, bytes.fromhex(salt_hex))
            if hmac.compare_digest(expected, f"{salt_hex}:{digest_hex}"):
                return True, True  # Transparently upgrade to Argon2id on login
        except (ValueError, TypeError):
            return False, False

    return False, False


def hash_opaque_token(raw_token: str) -> str:
    """Return SHA-256 hex digest for storing refresh/reset/verification tokens."""
    return hashlib.sha256(raw_token.encode("utf-8")).hexdigest()


def generate_opaque_token(nbytes: int = 36) -> str:
    return secrets.token_urlsafe(nbytes)


def _sign_hmac(message: str) -> str:
    secret = get_settings().secret_key.encode("utf-8")
    return hmac.new(secret, message.encode("utf-8"), hashlib.sha256).hexdigest()


def issue_access_token(
    user_id: str,
    session_id: str | None = None,
    role: str = "user",
    ttl_seconds: int | None = None,
) -> str:
    """Issue an HMAC-SHA256 signed SpotLoc 2.0 access token."""
    ttl = ttl_seconds if ttl_seconds is not None else get_settings().access_token_ttl_seconds
    payload = {
        "uid": user_id,
        "sid": session_id,
        "role": role,
        "iat": int(time.time()),
        "exp": int(time.time()) + ttl,
    }
    encoded_bytes = base64.urlsafe_b64encode(
        json.dumps(payload, separators=(",", ":"), sort_keys=True).encode("utf-8")
    ).rstrip(b"=")
    body = f"v2.{encoded_bytes.decode('ascii')}"
    sig = _sign_hmac(body)
    return f"{body}.{sig}"


def decode_access_token(token: str) -> dict[str, Any]:
    """Decode and verify a SpotLoc v2 or legacy v1 access token."""
    if not token or "." not in token:
        raise ValueError("Invalid token format")

    # v2 format: v2.<b64payload>.<hmac>
    if token.startswith("v2."):
        parts = token.split(".")
        if len(parts) != 3:
            raise ValueError("Malformed v2 token")
        body = f"{parts[0]}.{parts[1]}"
        signature = parts[2]
        expected = _sign_hmac(body)
        if not hmac.compare_digest(signature, expected):
            raise ValueError("Invalid token signature")
        padded = parts[1] + "=" * (-len(parts[1]) % 4)
        payload = json.loads(base64.urlsafe_b64decode(padded.encode("ascii")).decode("utf-8"))
        if int(payload.get("exp", 0)) < int(time.time()):
            raise ValueError("Token expired")
        return {
            "user_id": payload["uid"],
            "session_id": payload.get("sid"),
            "role": payload.get("role", "user"),
            "exp": int(payload["exp"]),
            "version": 2,
        }

    # Legacy v1 format: <user_id>.<expires>.<hmac>
    user_id, expiry, signature = token.rsplit(".", 2)
    payload_str = f"{user_id}.{expiry}"
    expected = _sign_hmac(payload_str)
    if int(expiry) < int(time.time()) or not hmac.compare_digest(signature, expected):
        raise ValueError("Legacy token expired or invalid")
    return {
        "user_id": user_id,
        "session_id": None,
        "role": "user",
        "exp": int(expiry),
        "version": 1,
    }


def canonicalize_instagram_reel_url(value: str) -> str:
    """Validate and canonicalize a public Instagram Reel/Post URL."""
    raw = (value or "").strip()
    parsed = urlparse(raw)
    host = (parsed.hostname or "").lower().rstrip(".")
    if (
        parsed.scheme not in {"http", "https"}
        or host not in ALLOWED_INSTAGRAM_HOSTS
        or not re.search(r"/(reel|reels|p)/[^/]+", parsed.path)
    ):
        raise ValueError("Enter a valid public Instagram Reel URL.")
    match = re.search(r"/(reel|reels|p)/([A-Za-z0-9_-]+)", parsed.path)
    if not match:
        raise ValueError("Enter a valid public Instagram Reel URL.")
    kind = "reel" if match.group(1) in {"reel", "reels"} else "p"
    shortcode = match.group(2)
    return f"https://www.instagram.com/{kind}/{shortcode}/"


def get_client_ip(request: Request) -> str:
    """Extract client IP safely respecting SPOTLOC_TRUST_PROXY."""
    settings = get_settings()
    if settings.trust_proxy:
        xff = request.headers.get("x-forwarded-for")
        if xff:
            first_ip = xff.split(",")[0].strip()
            if first_ip:
                return first_ip
        real_ip = request.headers.get("x-real-ip")
        if real_ip and real_ip.strip():
            return real_ip.strip()
    return request.client.host if request.client else "unknown"


def enforce_rate_limit(
    db: Session,
    bucket_key: str,
    max_hits: int,
    period_seconds: int,
) -> None:
    """
    Persistent DB-backed sliding-window rate limiter.
    Works across multiple Uvicorn workers and survives restarts.
    """
    from app.database.models import RateLimitEntry

    now_ts = int(time.time())
    cutoff_ts = now_ts - period_seconds

    # Prune expired entries for this key
    db.execute(
        delete(RateLimitEntry).where(
            RateLimitEntry.bucket_key == bucket_key,
            RateLimitEntry.hit_ts <= cutoff_ts,
        )
    )

    current_count = db.scalar(
        select(func.count())
        .select_from(RateLimitEntry)
        .where(
            RateLimitEntry.bucket_key == bucket_key,
            RateLimitEntry.hit_ts > cutoff_ts,
        )
    ) or 0

    if current_count >= max_hits:
        db.commit()
        raise HTTPException(
            status_code=429,
            detail="Too many requests. Please try again shortly.",
        )

    db.add(RateLimitEntry(bucket_key=bucket_key, hit_ts=now_ts))
    db.commit()
