from __future__ import annotations

import abc
import logging
import time
from datetime import timedelta
from typing import Any

from apify_client import ApifyClient
from sqlalchemy import select
from sqlalchemy.orm import Session

import extract_reel
from app.core.config import get_settings
from app.core.security import utc_now
from app.database.models import ApiUsage, ProcessingMetric, ReelSubmission

logger = logging.getLogger("spotloc.services.apify")


class ReelExtractorProvider(abc.ABC):
    """Replaceable interface for Instagram Reel metadata extraction."""

    provider_name: str = "generic"

    @abc.abstractmethod
    def extract(self, reel_url: str) -> dict[str, Any]:
        """Extract normalized Reel metadata for a public Instagram Reel URL."""


class ApifyReelExtractor(ReelExtractorProvider):
    provider_name = "apify"

    def __init__(self) -> None:
        settings = get_settings()
        self.token = settings.apify_token
        self.actor_id = settings.apify_actor_id
        self.timeout_seconds = settings.apify_timeout_seconds
        self.max_retries = settings.apify_max_retries

    def extract(self, reel_url: str) -> dict[str, Any]:
        if not self.token:
            raise RuntimeError("APIFY_TOKEN is not configured on this server.")

        last_error: Exception | None = None
        for attempt in range(1, max(1, self.max_retries) + 1):
            try:
                client = ApifyClient(self.token)
                run = client.actor(self.actor_id).call(
                    run_input={
                        "resultsType": "reels",
                        "directUrls": [reel_url],
                        "resultsLimit": 1,
                    },
                    timeout_secs=self.timeout_seconds,
                    wait_secs=self.timeout_seconds,
                )

                if not run:
                    raise RuntimeError("Apify scraper timed out or returned no run object.")

                run_status = run.get("status") if isinstance(run, dict) else getattr(run, "status", None)
                dataset_id = (
                    run.get("defaultDatasetId")
                    if isinstance(run, dict)
                    else getattr(run, "default_dataset_id", None)
                )

                if run_status != "SUCCEEDED":
                    raise RuntimeError(f"Apify scraper failed. Status: {run_status}")

                if not dataset_id:
                    raise RuntimeError("No dataset ID returned by Apify.")

                items = list(client.dataset(dataset_id).iterate_items())
                if not items:
                    raise RuntimeError("No Reel data received. Check that the Reel is public.")

                return extract_reel.build_minimal_output(items[0], reel_url)

            except Exception as exc:
                last_error = exc
                lower_msg = str(exc).lower()
                # Do not retry auth/config errors
                if any(tok in lower_msg for tok in ("not configured", "unauthorized", "forbidden", "token")):
                    raise
                if attempt < self.max_retries:
                    backoff = min(2.0 ** attempt, 8.0)
                    logger.warning(
                        "Apify extraction attempt %s/%s failed (%s). Retrying in %.1fs",
                        attempt,
                        self.max_retries,
                        type(exc).__name__,
                        backoff,
                    )
                    time.sleep(backoff)

        assert last_error is not None
        raise last_error


def get_reel_extractor() -> ReelExtractorProvider:
    return ApifyReelExtractor()


def get_cached_submission(db: Session, canonical_url: str) -> ReelSubmission | None:
    """Return a valid, non-expired cached ReelSubmission if available."""
    settings = get_settings()
    submission = db.scalar(
        select(ReelSubmission).where(
            ReelSubmission.canonical_reel_url == canonical_url,
            ReelSubmission.cache_version == settings.reel_cache_version,
        )
    )
    if not submission:
        return None
    if submission.expires_at:
        exp = submission.expires_at
        now = utc_now()
        if exp.tzinfo is None:
            exp = exp.replace(tzinfo=now.tzinfo)
        if exp <= now:
            return None
    return submission


def extract_reel_with_cache(
    db: Session,
    canonical_url: str,
    user_id: str | None = None,
    job_id: str | None = None,
    extractor: ReelExtractorProvider | None = None,
) -> tuple[dict[str, Any], ReelSubmission | None, bool]:
    """
    Extract Reel metadata with versioned public-Reel caching and telemetry logging.
    Returns (reel_data, submission_row, was_cache_hit).
    """
    settings = get_settings()
    cached = get_cached_submission(db, canonical_url)
    if cached and cached.raw_reel_json:
        cached.cache_hits += 1
        db.add(
            ApiUsage(
                user_id=user_id,
                job_id=job_id,
                provider="apify",
                operation="extract_reel",
                latency_ms=0,
                estimated_cost_usd=0.0,
                success=True,
                cache_hit=True,
            )
        )
        db.add(
            ProcessingMetric(
                job_id=job_id,
                stage="extracting",
                duration_ms=0,
                success=True,
                cache_hit=True,
                provider="apify_cache",
            )
        )
        db.commit()
        return dict(cached.raw_reel_json), cached, True

    provider = extractor or get_reel_extractor()
    started = time.monotonic()
    try:
        reel_data = provider.extract(canonical_url)
        latency_ms = int((time.monotonic() - started) * 1000)
    except Exception as exc:
        latency_ms = int((time.monotonic() - started) * 1000)
        db.add(
            ApiUsage(
                user_id=user_id,
                job_id=job_id,
                provider=provider.provider_name,
                operation="extract_reel",
                latency_ms=latency_ms,
                estimated_cost_usd=0.0,
                success=False,
                cache_hit=False,
            )
        )
        db.add(
            ProcessingMetric(
                job_id=job_id,
                stage="extracting",
                duration_ms=latency_ms,
                success=False,
                cache_hit=False,
                provider=provider.provider_name,
                error_type=type(exc).__name__,
            )
        )
        db.commit()
        raise

    expires_at = utc_now() + timedelta(hours=settings.reel_cache_ttl_hours)
    existing = db.scalar(
        select(ReelSubmission).where(
            ReelSubmission.canonical_reel_url == canonical_url,
            ReelSubmission.cache_version == settings.reel_cache_version,
        )
    )
    if existing:
        existing.instagram_reel_id = str(reel_data.get("reel_id") or "") or existing.instagram_reel_id
        existing.raw_reel_json = reel_data
        existing.expires_at = expires_at
        submission = existing
    else:
        submission = ReelSubmission(
            canonical_reel_url=canonical_url,
            instagram_reel_id=str(reel_data.get("reel_id") or "") or None,
            cache_version=settings.reel_cache_version,
            prompt_version=settings.prompt_version,
            raw_reel_json=reel_data,
            expires_at=expires_at,
        )
        db.add(submission)

    db.add(
        ApiUsage(
            user_id=user_id,
            job_id=job_id,
            provider=provider.provider_name,
            operation="extract_reel",
            latency_ms=latency_ms,
            estimated_cost_usd=settings.apify_estimated_cost_per_run_usd,
            success=True,
            cache_hit=False,
        )
    )
    db.add(
        ProcessingMetric(
            job_id=job_id,
            stage="extracting",
            duration_ms=latency_ms,
            success=True,
            cache_hit=False,
            provider=provider.provider_name,
        )
    )
    db.commit()
    db.refresh(submission)
    return reel_data, submission, False
