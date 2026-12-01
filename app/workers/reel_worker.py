from __future__ import annotations

import logging
import os
import signal
import socket
import threading
import time
import uuid
from datetime import timedelta
from typing import Any

from fastapi import HTTPException
from sqlalchemy import select, update
from sqlalchemy.orm import Session

from app.core.config import get_settings
from app.core.logging import configure_logging, job_id_ctx, user_id_ctx
from app.core.security import utc_now
from app.database.bootstrap import init_database
from app.database.models import ReelJob, SystemEvent
from app.database.session import get_session_factory
from app.services.apify_service import ReelExtractorProvider
from app.services.gemini_service import LocationAIProvider
from app.services.notification_service import (
    build_job_notification_content,
    get_or_create_notification_preferences,
    send_user_notification,
)
from app.services.pipeline_service import run_reel_pipeline

logger = logging.getLogger("spotloc.worker")

ACTIVE_STAGES = (
    "extracting",
    "analyzing",
    "resolving_location",
    "saving_result",
    "notifying",
    "fetching",  # legacy v1 stage compatibility
)

TERMINAL_STATUSES = ("completed", "partially_completed", "failed")


def recover_stale_jobs(db: Session, worker_id: str = "recovery") -> int:
    """
    Recover jobs whose worker crashed or whose lease expired.
    - If attempt_count < max_attempts: re-queue for retry.
    - Otherwise: mark failed with a user-friendly message.
    """
    now = utc_now()
    stale_jobs = db.scalars(
        select(ReelJob).where(
            ReelJob.status.in_(ACTIVE_STAGES),
            (ReelJob.locked_until.is_(None)) | (ReelJob.locked_until < now),
        )
    ).all()

    recovered = 0
    for job in stale_jobs:
        if job.attempt_count < job.max_attempts:
            job.status = "queued"
            job.stage = "queued"
            job.worker_id = None
            job.locked_until = None
            job.updated_at = now
            db.add(
                SystemEvent(
                    severity="warning",
                    component="reel_worker",
                    event_type="job_recovered",
                    message=f"Re-queued stale job {job.job_id} after expired worker lease",
                    metadata_json={
                        "job_id": job.job_id,
                        "attempt_count": job.attempt_count,
                        "recovered_by": worker_id,
                    },
                )
            )
        else:
            job.status = "failed"
            job.stage = "failed"
            job.worker_id = None
            job.locked_until = None
            job.error_code = "worker_timeout"
            job.error_message = "Reel processing timed out after multiple attempts. Please try again."
            job.completed_at = now
            job.updated_at = now
            db.add(
                SystemEvent(
                    severity="error",
                    component="reel_worker",
                    event_type="job_exhausted",
                    message=f"Marked stale job {job.job_id} failed after {job.attempt_count} attempts",
                    metadata_json={"job_id": job.job_id, "recovered_by": worker_id},
                )
            )
        recovered += 1

    if recovered:
        db.commit()
        logger.warning("Recovered %d stale Reel jobs", recovered)
    return recovered


def claim_next_job(db: Session, worker_id: str) -> ReelJob | None:
    """
    Atomically claim the oldest queued job with a lease deadline.
    Uses SELECT ... FOR UPDATE SKIP LOCKED on PostgreSQL and an atomic
    conditional UPDATE on SQLite.
    """
    settings = get_settings()
    now = utc_now()
    lease_until = now + timedelta(seconds=settings.worker_lease_seconds)
    dialect = db.bind.dialect.name if db.bind is not None else "sqlite"

    if dialect == "postgresql":
        job = db.scalar(
            select(ReelJob)
            .where(ReelJob.status == "queued")
            .order_by(ReelJob.created_at.asc())
            .with_for_update(skip_locked=True)
            .limit(1)
        )
        if not job:
            return None
        job.status = "extracting"
        job.stage = "extracting"
        job.worker_id = worker_id
        job.locked_until = lease_until
        job.attempt_count = (job.attempt_count or 0) + 1
        job.started_at = job.started_at or now
        job.updated_at = now
        db.commit()
        db.refresh(job)
        return job

    # SQLite atomic claim loop
    candidates = db.scalars(
        select(ReelJob.job_id)
        .where(ReelJob.status == "queued")
        .order_by(ReelJob.created_at.asc())
        .limit(5)
    ).all()

    for candidate_id in candidates:
        res = db.execute(
            update(ReelJob)
            .where(ReelJob.job_id == candidate_id, ReelJob.status == "queued")
            .values(
                status="extracting",
                stage="extracting",
                worker_id=worker_id,
                locked_until=lease_until,
                attempt_count=ReelJob.attempt_count + 1,
                started_at=now,
                updated_at=now,
            )
        )
        db.commit()
        if res.rowcount == 1:
            return db.get(ReelJob, candidate_id)

    return None


def _extend_lease_and_set_stage(db: Session, job_id: str, stage: str) -> None:
    settings = get_settings()
    now = utc_now()
    lease_until = now + timedelta(seconds=settings.worker_lease_seconds)
    db.execute(
        update(ReelJob)
        .where(ReelJob.job_id == job_id)
        .values(status=stage, stage=stage, locked_until=lease_until, updated_at=now)
    )
    db.commit()


def process_claimed_job(
    db: Session,
    job: ReelJob,
    extractor: ReelExtractorProvider | None = None,
    ai_provider: LocationAIProvider | None = None,
) -> ReelJob:
    """Execute the full pipeline for an already-claimed ReelJob and dispatch push notifications."""
    tok_job = job_id_ctx.set(job.job_id)
    tok_user = user_id_ctx.set(job.user_id)

    try:
        def on_stage(stage: str) -> None:
            _extend_lease_and_set_stage(db, job.job_id, stage)

        result_payload, submission_id, cache_hit = run_reel_pipeline(
            db=db,
            canonical_reel_url=job.reel_url,
            user_id=job.user_id,
            job_id=job.job_id,
            progress_callback=on_stage,
            extractor=extractor,
            ai_provider=ai_provider,
        )

        coords = result_payload.get("coordinates") or {}
        final_status = (
            "completed"
            if coords.get("latitude") is not None and coords.get("longitude") is not None
            else "partially_completed"
        )

        # Transition to notifying stage before pushing notification
        _extend_lease_and_set_stage(db, job.job_id, "notifying")

        pref = get_or_create_notification_preferences(db, job.user_id)
        title, body, event_type, data_payload = build_job_notification_content(
            job_id=job.job_id,
            status=final_status,
            result=result_payload,
            error_message=None,
            hide_address_on_lock_screen=pref.hide_address_on_lock_screen,
            sound_enabled=pref.sound_enabled,
        )
        send_user_notification(
            db=db,
            user_id=job.user_id,
            event_id=f"job:{job.job_id}:attempt:{job.attempt_count}:{final_status}",
            event_type=event_type,
            title=title,
            body=body,
            data_payload=data_payload,
            job_id=job.job_id,
        )

        now = utc_now()
        db.execute(
            update(ReelJob)
            .where(ReelJob.job_id == job.job_id)
            .values(
                status=final_status,
                stage="completed",
                submission_id=submission_id,
                result_json=result_payload,
                cache_hit=cache_hit,
                error_message=None,
                error_code=None,
                worker_id=None,
                locked_until=None,
                completed_at=now,
                updated_at=now,
            )
        )
        db.commit()

    except HTTPException as exc:
        detail = (
            exc.detail
            if isinstance(exc.detail, str)
            else "Reel analysis could not be completed. Please try again."
        )
        retryable = exc.status_code in {502, 503, 504}
        _handle_job_failure(db, job, detail, f"http_{exc.status_code}", retryable=retryable)

    except Exception as exc:
        logger.exception("Unhandled error while processing job %s: %s", job.job_id, type(exc).__name__)
        _handle_job_failure(
            db,
            job,
            "SpotLoc could not analyze this Reel. Please try again.",
            type(exc).__name__,
            retryable=True,
        )
    finally:
        job_id_ctx.reset(tok_job)
        user_id_ctx.reset(tok_user)

    db.expire_all()
    refreshed = db.get(ReelJob, job.job_id)
    assert refreshed is not None
    return refreshed


def _handle_job_failure(
    db: Session,
    job: ReelJob,
    error_message: str,
    error_code: str,
    retryable: bool,
) -> None:
    now = utc_now()
    current = db.get(ReelJob, job.job_id)
    if not current:
        return

    if retryable and current.attempt_count < current.max_attempts:
        current.status = "queued"
        current.stage = "queued"
        current.error_message = error_message
        current.error_code = error_code
        current.worker_id = None
        current.locked_until = None
        current.updated_at = now
        db.commit()
        logger.warning(
            "Re-queued job %s after retryable error (%s, attempt %d/%d)",
            current.job_id,
            error_code,
            current.attempt_count,
            current.max_attempts,
        )
        return

    current.status = "failed"
    current.stage = "failed"
    current.error_message = error_message
    current.error_code = error_code
    current.worker_id = None
    current.locked_until = None
    current.completed_at = now
    current.updated_at = now
    db.commit()

    pref = get_or_create_notification_preferences(db, current.user_id)
    title, body, event_type, data_payload = build_job_notification_content(
        job_id=current.job_id,
        status="failed",
        result=None,
        error_message=error_message,
        hide_address_on_lock_screen=pref.hide_address_on_lock_screen,
        sound_enabled=pref.sound_enabled,
    )
    send_user_notification(
        db=db,
        user_id=current.user_id,
        event_id=f"job:{current.job_id}:attempt:{current.attempt_count}:failed",
        event_type=event_type,
        title=title,
        body=body,
        data_payload=data_payload,
        job_id=current.job_id,
    )


def run_once(
    worker_id: str | None = None,
    extractor: ReelExtractorProvider | None = None,
    ai_provider: LocationAIProvider | None = None,
) -> ReelJob | None:
    """Recover stale jobs if any, claim one queued job, and process it."""
    wid = worker_id or f"worker-{socket.gethostname()}-{os.getpid()}"
    session_factory = get_session_factory()
    with session_factory() as db:
        recover_stale_jobs(db, worker_id=wid)
        job = claim_next_job(db, worker_id=wid)
        if not job:
            return None
        return process_claimed_job(db, job, extractor=extractor, ai_provider=ai_provider)


class EmbeddedWorkerManager:
    """Optional in-process daemon worker for single-instance Render/local deployments."""

    def __init__(self) -> None:
        self._stop_event = threading.Event()
        self._wake_event = threading.Event()
        self._thread: threading.Thread | None = None
        self.worker_id = f"embedded-{socket.gethostname()}-{os.getpid()}-{uuid.uuid4().hex[:6]}"

    def start(self) -> None:
        if self._thread and self._thread.is_alive():
            return
        self._stop_event.clear()
        self._thread = threading.Thread(
            target=self._loop,
            name="spotloc-reel-worker",
            daemon=True,
        )
        self._thread.start()
        logger.info("Started embedded Reel worker %s", self.worker_id)

    def notify_new_job(self) -> None:
        self._wake_event.set()

    def stop(self, timeout: float = 5.0) -> None:
        self._stop_event.set()
        self._wake_event.set()
        if self._thread and self._thread.is_alive():
            self._thread.join(timeout=timeout)
        logger.info("Stopped embedded Reel worker %s", self.worker_id)

    @property
    def is_running(self) -> bool:
        return bool(self._thread and self._thread.is_alive())

    def _loop(self) -> None:
        settings = get_settings()
        poll_interval = max(0.5, settings.worker_poll_interval_seconds)
        last_recovery = 0.0
        while not self._stop_event.is_set():
            try:
                now = time.monotonic()
                session_factory = get_session_factory()
                with session_factory() as db:
                    if now - last_recovery >= 30.0:
                        recover_stale_jobs(db, worker_id=self.worker_id)
                        last_recovery = now
                    job = claim_next_job(db, worker_id=self.worker_id)
                    if job:
                        process_claimed_job(db, job)
                        continue
            except Exception:
                logger.exception("Embedded worker loop iteration failed")

            self._wake_event.wait(timeout=poll_interval)
            self._wake_event.clear()


embedded_worker = EmbeddedWorkerManager()


def run_standalone_worker() -> None:
    """Entrypoint for dedicated background worker process: `python -m app.workers.reel_worker`."""
    configure_logging()
    init_database()
    settings = get_settings()
    worker_id = f"standalone-{socket.gethostname()}-{os.getpid()}-{uuid.uuid4().hex[:6]}"
    stop = threading.Event()

    def _handle_sig(signum: int, _frame: Any) -> None:
        logger.info("Worker %s received signal %d, shutting down cleanly", worker_id, signum)
        stop.set()

    signal.signal(signal.SIGTERM, _handle_sig)
    signal.signal(signal.SIGINT, _handle_sig)

    logger.info("Standalone SpotLoc Reel worker %s started", worker_id)
    last_recovery = 0.0
    while not stop.is_set():
        try:
            now = time.monotonic()
            session_factory = get_session_factory()
            with session_factory() as db:
                if now - last_recovery >= 30.0:
                    recover_stale_jobs(db, worker_id=worker_id)
                    last_recovery = now
                job = claim_next_job(db, worker_id=worker_id)
                if job:
                    process_claimed_job(db, job)
                    continue
        except Exception:
            logger.exception("Standalone worker iteration error")
        stop.wait(timeout=max(0.5, settings.worker_poll_interval_seconds))


if __name__ == "__main__":
    run_standalone_worker()
