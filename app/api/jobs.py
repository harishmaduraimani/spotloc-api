from __future__ import annotations

from typing import Any

from fastapi import APIRouter, Depends, Header, HTTPException
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.api.deps import get_current_user
from app.api.reels import AnalyzeRequest
from app.core.config import get_settings
from app.core.security import enforce_rate_limit, utc_now
from app.database.models import ReelJob, User
from app.database.session import get_db
from app.services.usage_service import record_usage
from app.workers.reel_worker import embedded_worker

router = APIRouter(prefix="/api/reel-jobs", tags=["reel-jobs"])


def _serialize_job_summary(job: ReelJob) -> dict[str, Any]:
    return {
        "job_id": job.job_id,
        "reel_url": job.reel_url,
        "status": job.status,
        "stage": job.stage,
        "error_message": job.error_message,
        "error_code": job.error_code,
        "attempt_count": job.attempt_count,
        "cache_hit": job.cache_hit,
        "created_at": job.created_at.isoformat() if job.created_at else None,
        "updated_at": job.updated_at.isoformat() if job.updated_at else None,
        "completed_at": job.completed_at.isoformat() if job.completed_at else None,
    }


@router.get("")
def list_reel_jobs(
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> list[dict[str, Any]]:
    rows = db.scalars(
        select(ReelJob)
        .where(ReelJob.user_id == user.user_id)
        .order_by(ReelJob.created_at.desc())
        .limit(50)
    ).all()
    return [_serialize_job_summary(r) for r in rows]


@router.post("", status_code=202)
def create_reel_job(
    body: AnalyzeRequest,
    idempotency_key: str | None = Header(default=None, alias="X-Idempotency-Key"),
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> dict[str, Any]:
    enforce_rate_limit(db, f"analyze:{user.user_id}", max_hits=10, period_seconds=3600)

    settings = get_settings()
    now = utc_now()
    should_notify_worker = False

    # Check explicit idempotency key first if provided
    existing: ReelJob | None = None
    if idempotency_key:
        existing = db.scalar(
            select(ReelJob).where(
                ReelJob.user_id == user.user_id,
                ReelJob.idempotency_key == idempotency_key[:128],
            )
        )

    if not existing:
        existing = db.scalar(
            select(ReelJob).where(
                ReelJob.user_id == user.user_id,
                ReelJob.reel_url == body.reel_url,
            )
        )

    if existing:
        if existing.status == "failed":
            existing.status = "queued"
            existing.stage = "queued"
            existing.result_json = None
            existing.error_message = None
            existing.error_code = None
            existing.attempt_count = 0
            existing.worker_id = None
            existing.locked_until = None
            existing.completed_at = None
            existing.updated_at = now
            should_notify_worker = True
        job = existing
    else:
        job = ReelJob(
            user_id=user.user_id,
            reel_url=body.reel_url,
            status="queued",
            stage="queued",
            max_attempts=settings.worker_max_attempts,
            idempotency_key=idempotency_key[:128] if idempotency_key else None,
        )
        db.add(job)
        db.flush()
        record_usage(
            db,
            user_id=user.user_id,
            action="reel_job_queued",
            resource_id=job.job_id,
            metadata={"reel_url": body.reel_url},
        )
        should_notify_worker = True

    db.commit()
    db.refresh(job)

    if should_notify_worker and settings.embedded_worker:
        embedded_worker.notify_new_job()

    return {
        "job_id": job.job_id,
        "status": job.status,
        "stage": job.stage,
    }


@router.get("/{job_id}")
def get_reel_job(
    job_id: str,
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> dict[str, Any]:
    job = db.scalar(
        select(ReelJob).where(
            ReelJob.job_id == job_id,
            ReelJob.user_id == user.user_id,
        )
    )
    if not job:
        raise HTTPException(status_code=404, detail="Reel job not found.")

    return {
        **_serialize_job_summary(job),
        "result": job.result_json,
    }
