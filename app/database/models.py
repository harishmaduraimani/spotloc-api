from __future__ import annotations

import secrets
from datetime import datetime, timezone
from typing import Any

from sqlalchemy import (
    JSON,
    Boolean,
    DateTime,
    Float,
    ForeignKey,
    Index,
    Integer,
    String,
    Text,
    UniqueConstraint,
)
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.database.session import Base


def _utcnow() -> datetime:
    return datetime.now(timezone.utc)


def _new_id(prefix: str = "") -> str:
    raw = secrets.token_urlsafe(18)
    return f"{prefix}{raw}" if prefix else raw


# ---------------------------------------------------------------------------
# 1. users
# ---------------------------------------------------------------------------
class User(Base):
    __tablename__ = "users"

    user_id: Mapped[str] = mapped_column(String(64), primary_key=True, default=_new_id)
    email: Mapped[str] = mapped_column(String(320), unique=True, nullable=False, index=True)
    password_hash: Mapped[str] = mapped_column(String(256), nullable=False)
    role: Mapped[str] = mapped_column(String(32), nullable=False, default="user")
    plan: Mapped[str] = mapped_column(String(32), nullable=False, default="free")
    subscription_status: Mapped[str] = mapped_column(String(32), nullable=False, default="active")
    custom_reel_limit: Mapped[int | None] = mapped_column(Integer, nullable=True)
    email_verified: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    is_active: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True)
    last_active_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True, index=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, default=_utcnow, index=True)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, default=_utcnow, onupdate=_utcnow)

    profile: Mapped[UserProfile | None] = relationship(back_populates="user", uselist=False, cascade="all, delete-orphan")
    sessions: Mapped[list[UserSession]] = relationship(back_populates="user", cascade="all, delete-orphan")
    preference: Mapped[UserPreference | None] = relationship(back_populates="user", uselist=False, cascade="all, delete-orphan")
    notification_preference: Mapped[NotificationPreference | None] = relationship(back_populates="user", uselist=False, cascade="all, delete-orphan")
    admin_account: Mapped[AdminAccount | None] = relationship(back_populates="user", uselist=False, cascade="all, delete-orphan")


# ---------------------------------------------------------------------------
# 2. user_profiles
# ---------------------------------------------------------------------------
class UserProfile(Base):
    __tablename__ = "user_profiles"

    user_id: Mapped[str] = mapped_column(String(64), ForeignKey("users.user_id", ondelete="CASCADE"), primary_key=True)
    display_name: Mapped[str | None] = mapped_column(String(120), nullable=True)
    avatar_url: Mapped[str | None] = mapped_column(String(1024), nullable=True)
    city: Mapped[str | None] = mapped_column(String(120), nullable=True)
    country: Mapped[str | None] = mapped_column(String(120), nullable=True)
    timezone: Mapped[str | None] = mapped_column(String(64), nullable=True, default="UTC")
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, default=_utcnow)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, default=_utcnow, onupdate=_utcnow)

    user: Mapped[User] = relationship(back_populates="profile")


# ---------------------------------------------------------------------------
# 3. user_sessions (rotating hashed refresh tokens + revocation)
# ---------------------------------------------------------------------------
class UserSession(Base):
    __tablename__ = "user_sessions"

    session_id: Mapped[str] = mapped_column(String(64), primary_key=True, default=lambda: _new_id("sess_"))
    user_id: Mapped[str] = mapped_column(String(64), ForeignKey("users.user_id", ondelete="CASCADE"), nullable=False, index=True)
    refresh_token_hash: Mapped[str] = mapped_column(String(128), unique=True, nullable=False, index=True)
    device_name: Mapped[str | None] = mapped_column(String(120), nullable=True)
    platform: Mapped[str | None] = mapped_column(String(32), nullable=True)
    ip_address: Mapped[str | None] = mapped_column(String(64), nullable=True)
    user_agent: Mapped[str | None] = mapped_column(String(512), nullable=True)
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, index=True)
    revoked_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    last_used_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, default=_utcnow)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, default=_utcnow)

    user: Mapped[User] = relationship(back_populates="sessions")


# ---------------------------------------------------------------------------
# 4. reel_submissions (public Reel extraction & AI analysis cache)
# ---------------------------------------------------------------------------
class ReelSubmission(Base):
    __tablename__ = "reel_submissions"

    submission_id: Mapped[str] = mapped_column(String(64), primary_key=True, default=lambda: _new_id("sub_"))
    canonical_reel_url: Mapped[str] = mapped_column(String(2048), nullable=False, index=True)
    instagram_reel_id: Mapped[str | None] = mapped_column(String(128), nullable=True, index=True)
    cache_version: Mapped[str] = mapped_column(String(32), nullable=False, default="v2.0")
    prompt_version: Mapped[str] = mapped_column(String(32), nullable=False, default="2.0.0")
    raw_reel_json: Mapped[dict[str, Any] | None] = mapped_column(JSON, nullable=True)
    analysis_json: Mapped[dict[str, Any] | None] = mapped_column(JSON, nullable=True)
    result_json: Mapped[dict[str, Any] | None] = mapped_column(JSON, nullable=True)
    cache_hits: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    expires_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True, index=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, default=_utcnow)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, default=_utcnow, onupdate=_utcnow)

    __table_args__ = (
        UniqueConstraint("canonical_reel_url", "cache_version", name="uq_reel_submissions_url_ver"),
    )


# ---------------------------------------------------------------------------
# 5. reel_jobs (persistent worker queue with atomic lease locking)
# ---------------------------------------------------------------------------
class ReelJob(Base):
    __tablename__ = "reel_jobs"

    job_id: Mapped[str] = mapped_column(String(64), primary_key=True, default=_new_id)
    user_id: Mapped[str] = mapped_column(String(64), ForeignKey("users.user_id", ondelete="CASCADE"), nullable=False, index=True)
    submission_id: Mapped[str | None] = mapped_column(String(64), ForeignKey("reel_submissions.submission_id", ondelete="SET NULL"), nullable=True)
    reel_url: Mapped[str] = mapped_column(String(2048), nullable=False)
    status: Mapped[str] = mapped_column(String(32), nullable=False, default="queued", index=True)
    stage: Mapped[str] = mapped_column(String(32), nullable=False, default="queued")
    result_json: Mapped[dict[str, Any] | None] = mapped_column(JSON, nullable=True)
    error_message: Mapped[str | None] = mapped_column(Text, nullable=True)
    error_code: Mapped[str | None] = mapped_column(String(64), nullable=True)
    attempt_count: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    max_attempts: Mapped[int] = mapped_column(Integer, nullable=False, default=3)
    worker_id: Mapped[str | None] = mapped_column(String(128), nullable=True)
    locked_until: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True, index=True)
    idempotency_key: Mapped[str | None] = mapped_column(String(128), nullable=True, index=True)
    cache_hit: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    started_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    completed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, default=_utcnow, index=True)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, default=_utcnow, onupdate=_utcnow)

    __table_args__ = (
        UniqueConstraint("user_id", "reel_url", name="uq_reel_jobs_user_url"),
        Index("ix_reel_jobs_status_locked", "status", "locked_until"),
        Index("ix_reel_jobs_user_created", "user_id", "created_at"),
    )


# ---------------------------------------------------------------------------
# 6. extracted_businesses
# ---------------------------------------------------------------------------
class ExtractedBusiness(Base):
    __tablename__ = "extracted_businesses"

    business_id: Mapped[str] = mapped_column(String(64), primary_key=True, default=lambda: _new_id("biz_"))
    submission_id: Mapped[str | None] = mapped_column(String(64), ForeignKey("reel_submissions.submission_id", ondelete="SET NULL"), nullable=True, index=True)
    name: Mapped[str | None] = mapped_column(String(256), nullable=True, index=True)
    name_status: Mapped[str] = mapped_column(String(32), nullable=False, default="candidate")
    category: Mapped[str | None] = mapped_column(String(128), nullable=True)
    instagram_username: Mapped[str | None] = mapped_column(String(128), nullable=True)
    confidence_score: Mapped[float | None] = mapped_column(Float, nullable=True)
    business_verified: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, default=_utcnow)


# ---------------------------------------------------------------------------
# 7. locations
# ---------------------------------------------------------------------------
class Location(Base):
    __tablename__ = "locations"

    location_id: Mapped[str] = mapped_column(String(64), primary_key=True, default=lambda: _new_id("loc_"))
    business_id: Mapped[str | None] = mapped_column(String(64), ForeignKey("extracted_businesses.business_id", ondelete="SET NULL"), nullable=True, index=True)
    original_address_text: Mapped[str | None] = mapped_column(Text, nullable=True)
    full_address: Mapped[str | None] = mapped_column(Text, nullable=True)
    building_number: Mapped[str | None] = mapped_column(String(64), nullable=True)
    street: Mapped[str | None] = mapped_column(String(256), nullable=True)
    block: Mapped[str | None] = mapped_column(String(128), nullable=True)
    locality: Mapped[str | None] = mapped_column(String(256), nullable=True)
    city: Mapped[str | None] = mapped_column(String(128), nullable=True, index=True)
    district: Mapped[str | None] = mapped_column(String(128), nullable=True)
    state: Mapped[str | None] = mapped_column(String(128), nullable=True)
    country: Mapped[str | None] = mapped_column(String(128), nullable=True)
    postal_code: Mapped[str | None] = mapped_column(String(32), nullable=True)
    latitude: Mapped[float | None] = mapped_column(Float, nullable=True)
    longitude: Mapped[float | None] = mapped_column(Float, nullable=True)
    geocoding_status: Mapped[str] = mapped_column(String(32), nullable=False, default="not_attempted")
    geocoding_provider: Mapped[str | None] = mapped_column(String(64), nullable=True)
    geocoding_display_name: Mapped[str | None] = mapped_column(Text, nullable=True)
    match_precision: Mapped[str | None] = mapped_column(String(32), nullable=True)
    matched_query: Mapped[str | None] = mapped_column(Text, nullable=True)
    postal_code_conflict: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    address_verified: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    coordinates_verified: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, default=_utcnow)


# ---------------------------------------------------------------------------
# 8. saved_locations (maps to /api/reels v1 & v2 endpoints)
# ---------------------------------------------------------------------------
class SavedLocation(Base):
    __tablename__ = "saved_locations"

    reel_id: Mapped[str] = mapped_column(String(64), primary_key=True, default=_new_id)
    user_id: Mapped[str] = mapped_column(String(64), ForeignKey("users.user_id", ondelete="CASCADE"), nullable=False, index=True)
    business_id: Mapped[str | None] = mapped_column(String(64), ForeignKey("extracted_businesses.business_id", ondelete="SET NULL"), nullable=True)
    location_id: Mapped[str | None] = mapped_column(String(64), ForeignKey("locations.location_id", ondelete="SET NULL"), nullable=True)
    reel_url: Mapped[str] = mapped_column(String(2048), nullable=False)
    instagram_username: Mapped[str | None] = mapped_column(String(128), nullable=True)
    business_name: Mapped[str] = mapped_column(String(256), nullable=False)
    category: Mapped[str | None] = mapped_column(String(128), nullable=True)
    address: Mapped[str] = mapped_column(Text, nullable=False)
    latitude: Mapped[float | None] = mapped_column(Float, nullable=True)
    longitude: Mapped[float | None] = mapped_column(Float, nullable=True)
    location_json: Mapped[dict[str, Any]] = mapped_column(JSON, nullable=False, default=dict)
    verification_status: Mapped[str] = mapped_column(String(32), nullable=False, default="needs_confirmation")
    user_confirmed: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    notes: Mapped[str | None] = mapped_column(Text, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, default=_utcnow, index=True)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, default=_utcnow, onupdate=_utcnow)

    __table_args__ = (
        UniqueConstraint("user_id", "reel_url", name="uq_saved_locations_user_url"),
        Index("ix_saved_locations_user_created", "user_id", "created_at"),
    )


# ---------------------------------------------------------------------------
# 9. user_preferences
# ---------------------------------------------------------------------------
class UserPreference(Base):
    __tablename__ = "user_preferences"

    user_id: Mapped[str] = mapped_column(String(64), ForeignKey("users.user_id", ondelete="CASCADE"), primary_key=True)
    nearby_notifications_enabled: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    proximity_radius_m: Mapped[int] = mapped_column(Integer, nullable=False, default=1000)
    floating_assistant_enabled: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    mascot_enabled: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True)
    sound_effects_enabled: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, default=_utcnow, onupdate=_utcnow)

    user: Mapped[User] = relationship(back_populates="preference")


# ---------------------------------------------------------------------------
# 10. notification_preferences
# ---------------------------------------------------------------------------
class NotificationPreference(Base):
    __tablename__ = "notification_preferences"

    user_id: Mapped[str] = mapped_column(String(64), ForeignKey("users.user_id", ondelete="CASCADE"), primary_key=True)
    push_enabled: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True)
    job_completed_enabled: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True)
    job_failed_enabled: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True)
    verification_required_enabled: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True)
    sound_enabled: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True)
    hide_address_on_lock_screen: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    quiet_hours_start: Mapped[str | None] = mapped_column(String(8), nullable=True)
    quiet_hours_end: Mapped[str | None] = mapped_column(String(8), nullable=True)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, default=_utcnow, onupdate=_utcnow)

    user: Mapped[User] = relationship(back_populates="notification_preference")


# ---------------------------------------------------------------------------
# 11. device_tokens (multi-device FCM / APNs tokens)
# ---------------------------------------------------------------------------
class DeviceToken(Base):
    __tablename__ = "device_tokens"

    token_id: Mapped[str] = mapped_column(String(64), primary_key=True, default=lambda: _new_id("dev_"))
    user_id: Mapped[str] = mapped_column(String(64), ForeignKey("users.user_id", ondelete="CASCADE"), nullable=False, index=True)
    token: Mapped[str] = mapped_column(String(512), unique=True, nullable=False, index=True)
    platform: Mapped[str] = mapped_column(String(32), nullable=False, default="android")
    device_name: Mapped[str | None] = mapped_column(String(128), nullable=True)
    app_version: Mapped[str | None] = mapped_column(String(32), nullable=True)
    is_active: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True)
    last_seen_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, default=_utcnow)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, default=_utcnow)


# ---------------------------------------------------------------------------
# 12. notification_history (delivery audit + event_id deduplication)
# ---------------------------------------------------------------------------
class NotificationHistory(Base):
    __tablename__ = "notification_history"

    notification_id: Mapped[str] = mapped_column(String(64), primary_key=True, default=lambda: _new_id("ntf_"))
    user_id: Mapped[str] = mapped_column(String(64), ForeignKey("users.user_id", ondelete="CASCADE"), nullable=False, index=True)
    job_id: Mapped[str | None] = mapped_column(String(64), ForeignKey("reel_jobs.job_id", ondelete="SET NULL"), nullable=True, index=True)
    event_id: Mapped[str] = mapped_column(String(128), unique=True, nullable=False, index=True)
    event_type: Mapped[str] = mapped_column(String(64), nullable=False)
    title: Mapped[str] = mapped_column(String(200), nullable=False)
    body: Mapped[str] = mapped_column(Text, nullable=False)
    payload_json: Mapped[dict[str, Any]] = mapped_column(JSON, nullable=False, default=dict)
    channel: Mapped[str] = mapped_column(String(32), nullable=False, default="fcm")
    delivery_status: Mapped[str] = mapped_column(String(32), nullable=False, default="queued", index=True)
    devices_targeted: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    devices_succeeded: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    error_message: Mapped[str | None] = mapped_column(Text, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, default=_utcnow, index=True)
    sent_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)


# ---------------------------------------------------------------------------
# 13. usage_records (quota & plan tracking)
# ---------------------------------------------------------------------------
class UsageRecord(Base):
    __tablename__ = "usage_records"

    usage_id: Mapped[str] = mapped_column(String(64), primary_key=True, default=lambda: _new_id("usg_"))
    user_id: Mapped[str] = mapped_column(String(64), ForeignKey("users.user_id", ondelete="CASCADE"), nullable=False, index=True)
    action: Mapped[str] = mapped_column(String(64), nullable=False, index=True)
    resource_id: Mapped[str | None] = mapped_column(String(64), nullable=True)
    quantity: Mapped[int] = mapped_column(Integer, nullable=False, default=1)
    metadata_json: Mapped[dict[str, Any]] = mapped_column(JSON, nullable=False, default=dict)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, default=_utcnow, index=True)


# ---------------------------------------------------------------------------
# 14. subscription_plans
# ---------------------------------------------------------------------------
class SubscriptionPlan(Base):
    __tablename__ = "subscription_plans"

    plan_code: Mapped[str] = mapped_column(String(32), primary_key=True)
    display_name: Mapped[str] = mapped_column(String(64), nullable=False)
    monthly_price_usd: Mapped[float] = mapped_column(Float, nullable=False, default=0.0)
    reel_save_limit: Mapped[int | None] = mapped_column(Integer, nullable=True)
    daily_analysis_limit: Mapped[int | None] = mapped_column(Integer, nullable=True)
    features_json: Mapped[dict[str, Any]] = mapped_column(JSON, nullable=False, default=dict)
    is_active: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, default=_utcnow)


# ---------------------------------------------------------------------------
# 15. admin_accounts (explicit server-side RBAC registry)
# ---------------------------------------------------------------------------
class AdminAccount(Base):
    __tablename__ = "admin_accounts"

    admin_id: Mapped[str] = mapped_column(String(64), primary_key=True, default=lambda: _new_id("adm_"))
    user_id: Mapped[str] = mapped_column(String(64), ForeignKey("users.user_id", ondelete="CASCADE"), unique=True, nullable=False)
    permission_level: Mapped[str] = mapped_column(String(32), nullable=False, default="superadmin")
    is_active: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True)
    granted_by: Mapped[str | None] = mapped_column(String(64), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, default=_utcnow)

    user: Mapped[User] = relationship(back_populates="admin_account")


# ---------------------------------------------------------------------------
# 16. audit_logs (immutable security & admin action trail)
# ---------------------------------------------------------------------------
class AuditLog(Base):
    __tablename__ = "audit_logs"

    audit_id: Mapped[str] = mapped_column(String(64), primary_key=True, default=lambda: _new_id("aud_"))
    actor_user_id: Mapped[str | None] = mapped_column(String(64), nullable=True, index=True)
    action: Mapped[str] = mapped_column(String(128), nullable=False, index=True)
    target_type: Mapped[str | None] = mapped_column(String(64), nullable=True)
    target_id: Mapped[str | None] = mapped_column(String(64), nullable=True)
    ip_address: Mapped[str | None] = mapped_column(String(64), nullable=True)
    details_json: Mapped[dict[str, Any]] = mapped_column(JSON, nullable=False, default=dict)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, default=_utcnow, index=True)


# ---------------------------------------------------------------------------
# 17. processing_metrics (stage latencies & pipeline observability)
# ---------------------------------------------------------------------------
class ProcessingMetric(Base):
    __tablename__ = "processing_metrics"

    metric_id: Mapped[str] = mapped_column(String(64), primary_key=True, default=lambda: _new_id("met_"))
    job_id: Mapped[str | None] = mapped_column(String(64), ForeignKey("reel_jobs.job_id", ondelete="SET NULL"), nullable=True, index=True)
    stage: Mapped[str] = mapped_column(String(64), nullable=False, index=True)
    duration_ms: Mapped[int] = mapped_column(Integer, nullable=False)
    success: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True)
    cache_hit: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    provider: Mapped[str | None] = mapped_column(String(64), nullable=True)
    error_type: Mapped[str | None] = mapped_column(String(128), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, default=_utcnow, index=True)


# ---------------------------------------------------------------------------
# 18. api_usage (Apify, Gemini, Nominatim, FCM usage & cost telemetry)
# ---------------------------------------------------------------------------
class ApiUsage(Base):
    __tablename__ = "api_usage"

    api_usage_id: Mapped[str] = mapped_column(String(64), primary_key=True, default=lambda: _new_id("api_"))
    user_id: Mapped[str | None] = mapped_column(String(64), nullable=True, index=True)
    job_id: Mapped[str | None] = mapped_column(String(64), nullable=True, index=True)
    provider: Mapped[str] = mapped_column(String(64), nullable=False, index=True)
    operation: Mapped[str] = mapped_column(String(64), nullable=False)
    model_name: Mapped[str | None] = mapped_column(String(128), nullable=True)
    prompt_tokens: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    completion_tokens: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    total_tokens: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    latency_ms: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    estimated_cost_usd: Mapped[float] = mapped_column(Float, nullable=False, default=0.0)
    success: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True)
    cache_hit: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, default=_utcnow, index=True)


# ---------------------------------------------------------------------------
# 19. system_events (worker heartbeats, recovery, alerts)
# ---------------------------------------------------------------------------
class SystemEvent(Base):
    __tablename__ = "system_events"

    event_id: Mapped[str] = mapped_column(String(64), primary_key=True, default=lambda: _new_id("evt_"))
    severity: Mapped[str] = mapped_column(String(16), nullable=False, default="info", index=True)
    component: Mapped[str] = mapped_column(String(64), nullable=False, index=True)
    event_type: Mapped[str] = mapped_column(String(64), nullable=False)
    message: Mapped[str] = mapped_column(Text, nullable=False)
    metadata_json: Mapped[dict[str, Any]] = mapped_column(JSON, nullable=False, default=dict)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, default=_utcnow, index=True)


# ---------------------------------------------------------------------------
# Supporting infrastructure tables (geocode cache, reset/verify tokens, rate limits)
# ---------------------------------------------------------------------------
class GeocodeCache(Base):
    __tablename__ = "geocode_cache"

    address_key: Mapped[str] = mapped_column(String(1024), primary_key=True)
    result_json: Mapped[dict[str, Any]] = mapped_column(JSON, nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, default=_utcnow, index=True)


class PasswordResetToken(Base):
    __tablename__ = "password_reset_tokens"

    token_hash: Mapped[str] = mapped_column(String(128), primary_key=True)
    user_id: Mapped[str] = mapped_column(String(64), ForeignKey("users.user_id", ondelete="CASCADE"), nullable=False, index=True)
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, default=_utcnow)


class EmailVerificationToken(Base):
    __tablename__ = "email_verification_tokens"

    token_hash: Mapped[str] = mapped_column(String(128), primary_key=True)
    user_id: Mapped[str] = mapped_column(String(64), ForeignKey("users.user_id", ondelete="CASCADE"), nullable=False, index=True)
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, default=_utcnow)


class RateLimitEntry(Base):
    __tablename__ = "rate_limit_entries"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    bucket_key: Mapped[str] = mapped_column(String(256), nullable=False, index=True)
    hit_ts: Mapped[int] = mapped_column(Integer, nullable=False, index=True)

    __table_args__ = (Index("ix_rate_limit_bucket_ts", "bucket_key", "hit_ts"),)
