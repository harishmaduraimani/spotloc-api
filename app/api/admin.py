from __future__ import annotations

from datetime import timedelta
from typing import Any

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from pydantic import BaseModel, Field
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.api.deps import record_audit_log, require_admin
from app.core.config import get_settings
from app.core.security import utc_now
from app.database.models import (
    ApiUsage,
    AuditLog,
    DeviceToken,
    NotificationHistory,
    ProcessingMetric,
    ReelJob,
    ReelSubmission,
    SavedLocation,
    SystemEvent,
    User,
)
from app.database.session import check_database_health, get_db
from app.workers.reel_worker import ACTIVE_STAGES, embedded_worker

router = APIRouter(prefix="/api/admin", tags=["admin"])


class AdminPlanUpdateRequest(BaseModel):
    plan: str = Field(pattern="^(free|premium)$")
    subscription_status: str = Field(default="active", pattern="^(active|canceled|past_due|trialing)$")
    custom_reel_limit: int | None = Field(default=None, ge=-1, le=100000)
    reason: str | None = Field(default=None, max_length=300)


@router.get("/overview")
def admin_overview(
    _admin: User = Depends(require_admin),
    db: Session = Depends(get_db),
) -> dict[str, Any]:
    """Real platform analytics sourced strictly from the primary SpotLoc database."""
    now = utc_now()
    day_ago = now - timedelta(days=1)
    week_ago = now - timedelta(days=7)
    month_ago = now - timedelta(days=30)

    total_users = db.scalar(select(func.count()).select_from(User)) or 0
    new_today = db.scalar(select(func.count()).select_from(User).where(User.created_at >= day_ago)) or 0
    new_week = db.scalar(select(func.count()).select_from(User).where(User.created_at >= week_ago)) or 0
    new_month = db.scalar(select(func.count()).select_from(User).where(User.created_at >= month_ago)) or 0

    dau = db.scalar(select(func.count()).select_from(User).where(User.last_active_at >= day_ago)) or 0
    wau = db.scalar(select(func.count()).select_from(User).where(User.last_active_at >= week_ago)) or 0
    mau = db.scalar(select(func.count()).select_from(User).where(User.last_active_at >= month_ago)) or 0

    free_users = db.scalar(select(func.count()).select_from(User).where(User.plan == "free")) or 0
    premium_users = db.scalar(select(func.count()).select_from(User).where(User.plan == "premium")) or 0
    total_saved = db.scalar(select(func.count()).select_from(SavedLocation)) or 0

    # Count free users who reached the 5-reel limit
    settings = get_settings()
    saves_by_user = db.execute(
        select(SavedLocation.user_id, func.count(SavedLocation.reel_id))
        .join(User, User.user_id == SavedLocation.user_id)
        .where(User.plan == "free")
        .group_by(SavedLocation.user_id)
    ).all()
    free_users_at_limit = sum(1 for _uid, cnt in saves_by_user if cnt >= settings.free_reel_limit)

    # Jobs by status
    job_rows = db.execute(
        select(ReelJob.status, func.count(ReelJob.job_id)).group_by(ReelJob.status)
    ).all()
    jobs_by_status = {status: count for status, count in job_rows}
    total_jobs = sum(jobs_by_status.values())
    cached_jobs = db.scalar(select(func.count()).select_from(ReelJob).where(ReelJob.cache_hit.is_(True))) or 0

    # Average stage latencies
    stage_rows = db.execute(
        select(
            ProcessingMetric.stage,
            func.avg(ProcessingMetric.duration_ms),
            func.count(ProcessingMetric.metric_id),
        ).group_by(ProcessingMetric.stage)
    ).all()
    avg_latencies_ms = {
        stage: {"avg_ms": round(float(avg_val or 0), 1), "samples": int(cnt)}
        for stage, avg_val, cnt in stage_rows
    }

    # External API usage & cost breakdown
    api_rows = db.execute(
        select(
            ApiUsage.provider,
            func.count(ApiUsage.api_usage_id),
            func.sum(ApiUsage.total_tokens),
            func.sum(ApiUsage.estimated_cost_usd),
        ).group_by(ApiUsage.provider)
    ).all()
    api_usage_summary = {
        provider: {
            "calls": int(calls or 0),
            "total_tokens": int(tokens or 0),
            "estimated_cost_usd": round(float(cost or 0.0), 6),
        }
        for provider, calls, tokens, cost in api_rows
    }

    # Notification delivery breakdown
    notif_rows = db.execute(
        select(
            NotificationHistory.delivery_status,
            func.count(NotificationHistory.notification_id),
        ).group_by(NotificationHistory.delivery_status)
    ).all()
    notifications_summary = {st: int(cnt) for st, cnt in notif_rows}

    active_devices = db.scalar(
        select(func.count()).select_from(DeviceToken).where(DeviceToken.is_active.is_(True))
    ) or 0
    cached_reels = db.scalar(select(func.count()).select_from(ReelSubmission)) or 0

    return {
        "generated_at": now.isoformat(),
        "users": {
            "total": total_users,
            "new_today": new_today,
            "new_7d": new_week,
            "new_30d": new_month,
            "dau": dau,
            "wau": wau,
            "mau": mau,
            "free_plan": free_users,
            "premium_plan": premium_users,
            "free_users_at_limit": free_users_at_limit,
        },
        "content": {
            "total_saved_locations": total_saved,
            "cached_public_reels": cached_reels,
            "active_push_devices": active_devices,
        },
        "jobs": {
            "total": total_jobs,
            "by_status": jobs_by_status,
            "cache_hits": cached_jobs,
            "cache_hit_rate": round((cached_jobs / total_jobs), 4) if total_jobs else 0.0,
        },
        "performance": {
            "stage_latencies_ms": avg_latencies_ms,
        },
        "api_usage": api_usage_summary,
        "notifications": notifications_summary,
    }


@router.get("/users")
def admin_list_users(
    limit: int = Query(default=50, ge=1, le=200),
    offset: int = Query(default=0, ge=0),
    _admin: User = Depends(require_admin),
    db: Session = Depends(get_db),
) -> dict[str, Any]:
    total = db.scalar(select(func.count()).select_from(User)) or 0
    users = db.scalars(
        select(User).order_by(User.created_at.desc()).limit(limit).offset(offset)
    ).all()

    user_ids = [u.user_id for u in users]
    save_counts: dict[str, int] = {}
    if user_ids:
        rows = db.execute(
            select(SavedLocation.user_id, func.count(SavedLocation.reel_id))
            .where(SavedLocation.user_id.in_(user_ids))
            .group_by(SavedLocation.user_id)
        ).all()
        save_counts = {uid: int(cnt) for uid, cnt in rows}

    return {
        "total": total,
        "limit": limit,
        "offset": offset,
        "items": [
            {
                "user_id": u.user_id,
                "email": u.email,
                "role": u.role,
                "plan": u.plan,
                "subscription_status": u.subscription_status,
                "custom_reel_limit": u.custom_reel_limit,
                "email_verified": u.email_verified,
                "is_active": u.is_active,
                "saved_reel_count": save_counts.get(u.user_id, 0),
                "last_active_at": u.last_active_at.isoformat() if u.last_active_at else None,
                "created_at": u.created_at.isoformat() if u.created_at else None,
            }
            for u in users
        ],
    }


@router.patch("/users/{user_id}/plan")
def admin_update_user_plan(
    user_id: str,
    body: AdminPlanUpdateRequest,
    request: Request,
    admin: User = Depends(require_admin),
    db: Session = Depends(get_db),
) -> dict[str, Any]:
    target = db.get(User, user_id)
    if not target:
        raise HTTPException(status_code=404, detail="User not found.")

    previous = {
        "plan": target.plan,
        "subscription_status": target.subscription_status,
        "custom_reel_limit": target.custom_reel_limit,
    }
    target.plan = body.plan
    target.subscription_status = body.subscription_status
    target.custom_reel_limit = body.custom_reel_limit

    record_audit_log(
        db,
        action="admin.user_plan_override",
        actor_user_id=admin.user_id,
        target_type="user",
        target_id=target.user_id,
        request=request,
        details={
            "previous": previous,
            "updated": {
                "plan": target.plan,
                "subscription_status": target.subscription_status,
                "custom_reel_limit": target.custom_reel_limit,
            },
            "reason": body.reason,
        },
    )
    db.commit()
    db.refresh(target)
    return {
        "user_id": target.user_id,
        "email": target.email,
        "plan": target.plan,
        "subscription_status": target.subscription_status,
        "custom_reel_limit": target.custom_reel_limit,
    }


@router.get("/jobs/failed")
def admin_failed_jobs(
    limit: int = Query(default=50, ge=1, le=200),
    _admin: User = Depends(require_admin),
    db: Session = Depends(get_db),
) -> list[dict[str, Any]]:
    rows = db.scalars(
        select(ReelJob)
        .where(ReelJob.status == "failed")
        .order_by(ReelJob.updated_at.desc())
        .limit(limit)
    ).all()
    return [
        {
            "job_id": j.job_id,
            "user_id": j.user_id,
            "reel_url": j.reel_url,
            "status": j.status,
            "error_code": j.error_code,
            "error_message": j.error_message,
            "attempt_count": j.attempt_count,
            "created_at": j.created_at.isoformat() if j.created_at else None,
            "updated_at": j.updated_at.isoformat() if j.updated_at else None,
        }
        for j in rows
    ]


@router.get("/system-status")
def admin_system_status(
    _admin: User = Depends(require_admin),
    db: Session = Depends(get_db),
) -> dict[str, Any]:
    now = utc_now()
    queued_count = db.scalar(select(func.count()).select_from(ReelJob).where(ReelJob.status == "queued")) or 0
    active_count = db.scalar(select(func.count()).select_from(ReelJob).where(ReelJob.status.in_(ACTIVE_STAGES))) or 0
    stale_count = (
        db.scalar(
            select(func.count())
            .select_from(ReelJob)
            .where(ReelJob.status.in_(ACTIVE_STAGES), ReelJob.locked_until < now)
        )
        or 0
    )
    recent_events = db.scalars(
        select(SystemEvent).order_by(SystemEvent.created_at.desc()).limit(20)
    ).all()

    return {
        "database_healthy": check_database_health(),
        "embedded_worker_running": embedded_worker.is_running,
        "config": get_settings().safe_summary(),
        "queue": {
            "queued": queued_count,
            "in_progress": active_count,
            "stale_leases": stale_count,
        },
        "recent_events": [
            {
                "event_id": e.event_id,
                "severity": e.severity,
                "component": e.component,
                "event_type": e.event_type,
                "message": e.message,
                "created_at": e.created_at.isoformat() if e.created_at else None,
            }
            for e in recent_events
        ],
    }


@router.get("/audit-logs")
def admin_audit_logs(
    limit: int = Query(default=50, ge=1, le=200),
    _admin: User = Depends(require_admin),
    db: Session = Depends(get_db),
) -> list[dict[str, Any]]:
    rows = db.scalars(
        select(AuditLog).order_by(AuditLog.created_at.desc()).limit(limit)
    ).all()
    return [
        {
            "audit_id": r.audit_id,
            "actor_user_id": r.actor_user_id,
            "action": r.action,
            "target_type": r.target_type,
            "target_id": r.target_id,
            "ip_address": r.ip_address,
            "details": r.details_json,
            "created_at": r.created_at.isoformat() if r.created_at else None,
        }
        for r in rows
    ]
