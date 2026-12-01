from __future__ import annotations

import logging
import time
from typing import Any, Callable

from fastapi import HTTPException
from sqlalchemy.orm import Session

import location_processor
from app.core.config import get_settings
from app.database.models import ExtractedBusiness, Location, ProcessingMetric
from app.services.apify_service import (
    ReelExtractorProvider,
    extract_reel_with_cache,
    get_cached_submission,
)
from app.services.gemini_service import (
    LocationAIProvider,
    analyze_reel_with_telemetry,
)
from app.services.geocoding_service import geocode_address_cached

logger = logging.getLogger("spotloc.services.pipeline")


def safe_pipeline_error(error: Exception, stage: str) -> HTTPException:
    message = str(error).lower()

    if stage in {"extract", "extracting", "fetching"}:
        if any(k in message for k in ("apify_token", "not configured", "unauthorized", "forbidden")):
            return HTTPException(
                status_code=503,
                detail="Reel extraction is not available on this server right now. Please try again later.",
            )
        if "timeout" in message or "timed out" in message:
            return HTTPException(
                status_code=504,
                detail="Instagram took too long to respond. Please try this Reel again.",
            )
        return HTTPException(
            status_code=502,
            detail="Instagram could not provide this Reel to SpotLoc. Check that the Reel is public and try again.",
        )

    if any(k in message for k in ("connection", "refused", "ollama", "gemini_api_key")):
        return HTTPException(
            status_code=503,
            detail="SpotLoc's location analyzer is unavailable. Please try again later.",
        )

    if "timeout" in message or "timed out" in message:
        return HTTPException(
            status_code=504,
            detail="Location analysis took too long. Please try again.",
        )

    if "model" in message and ("not found" in message or "pull" in message):
        return HTTPException(
            status_code=503,
            detail="SpotLoc's location analyzer needs setup. Please try again later.",
        )

    return HTTPException(
        status_code=502,
        detail="SpotLoc could not analyze the place information in this Reel. Please try another public Reel.",
    )


def run_reel_pipeline(
    db: Session,
    canonical_reel_url: str,
    user_id: str | None = None,
    job_id: str | None = None,
    progress_callback: Callable[[str], None] | None = None,
    extractor: ReelExtractorProvider | None = None,
    ai_provider: LocationAIProvider | None = None,
) -> tuple[dict[str, Any], str | None, bool]:
    """
    Execute the complete SpotLoc 2.0 Reel-to-location pipeline:
      1. Check versioned public-Reel cache (zero Apify + Gemini cost on hit!)
      2. Extract Reel metadata (Apify + cache)
      3. Analyze Reel with AI provider (Gemini Flash + Pydantic validation)
      4. Resolve coordinates (Nominatim + DB cache)
      5. Persist normalized ExtractedBusiness & Location records

    Returns (result_payload, submission_id, full_cache_hit).
    """
    settings = get_settings()
    stage = "extracting"
    pipeline_started = time.monotonic()

    try:
        # Fast path: complete cached result for this public Reel + cache_version
        cached_sub = get_cached_submission(db, canonical_reel_url)
        if cached_sub and isinstance(cached_sub.result_json, dict) and cached_sub.prompt_version == settings.prompt_version:
            cached_sub.cache_hits += 1
            result_copy = dict(cached_sub.result_json)
            result_copy["cache_hit"] = True
            db.add(
                ProcessingMetric(
                    job_id=job_id,
                    stage="pipeline_total",
                    duration_ms=int((time.monotonic() - pipeline_started) * 1000),
                    success=True,
                    cache_hit=True,
                    provider="reel_cache",
                )
            )
            db.commit()
            return result_copy, cached_sub.submission_id, True

        # Stage 1: Extracting
        if progress_callback:
            progress_callback("extracting")

        reel, submission, _extract_cache_hit = extract_reel_with_cache(
            db=db,
            canonical_url=canonical_reel_url,
            user_id=user_id,
            job_id=job_id,
            extractor=extractor,
        )

        # Stage 2: Analyzing
        stage = "analyzing"
        if progress_callback:
            progress_callback("analyzing")

        ai_result = analyze_reel_with_telemetry(
            db=db,
            reel_data=reel,
            user_id=user_id,
            job_id=job_id,
            provider=ai_provider,
        )
        analysis = ai_result.analysis
        analysis["reel_url"] = reel.get("reel_url") or canonical_reel_url

        business = analysis.get("primary_business") or {}
        location = analysis.get("location_analysis") or {}

        normalized = location_processor.normalize_address(analysis)
        address = (
            normalized.get("address")
            or location.get("original_address_text")
            or location.get("reconstructed_address")
            or ""
        )

        # Stage 3: Resolving location
        stage = "resolving_location"
        if progress_callback:
            progress_callback("resolving_location")

        if address:
            coords = geocode_address_cached(
                db=db,
                address_data=normalized,
                user_id=user_id,
                job_id=job_id,
            )
        else:
            coords = {
                "latitude": None,
                "longitude": None,
                "geocoding_status": "not_attempted",
                "display_name": None,
                "match_precision": None,
                "matched_query": None,
            }

        postcode_conflict = bool(
            location.get("postal_code")
            and coords.get("display_name")
            and str(location["postal_code"]) not in str(coords["display_name"])
        )

        # Stage 4: Saving normalized entities
        stage = "saving_result"
        if progress_callback:
            progress_callback("saving_result")

        confidence = analysis.get("confidence") or {}
        verification_status = (
            "needs_confirmation"
            if postcode_conflict or not address or coords.get("latitude") is None
            else "user_review_required"
        )

        biz_row = ExtractedBusiness(
            submission_id=submission.submission_id if submission else None,
            name=business.get("name"),
            name_status=business.get("name_status") or "candidate",
            category=business.get("category"),
            instagram_username=business.get("instagram_username"),
            confidence_score=confidence.get("business_identity"),
            business_verified=False,
        )
        db.add(biz_row)
        db.flush()

        loc_row = Location(
            business_id=biz_row.business_id,
            original_address_text=location.get("original_address_text"),
            full_address=address or None,
            building_number=location.get("building_number"),
            street=location.get("street"),
            block=location.get("block"),
            locality=location.get("locality"),
            city=location.get("city"),
            district=location.get("district"),
            state=location.get("state"),
            country=location.get("country"),
            postal_code=location.get("postal_code"),
            latitude=coords.get("latitude"),
            longitude=coords.get("longitude"),
            geocoding_status=coords.get("geocoding_status") or "not_attempted",
            geocoding_provider="OpenStreetMap Nominatim",
            geocoding_display_name=coords.get("display_name"),
            match_precision=coords.get("match_precision"),
            matched_query=coords.get("matched_query"),
            postal_code_conflict=postcode_conflict,
            address_verified=False,
            coordinates_verified=False,
        )
        db.add(loc_row)

        result_payload: dict[str, Any] = {
            "reel_url": reel.get("reel_url") or canonical_reel_url,
            "reel_id": reel.get("reel_id"),
            "creator": reel.get("creator"),
            "thumbnail": reel.get("thumbnail"),
            "business_id": biz_row.business_id,
            "location_id": loc_row.location_id,
            "business": {
                "name": business.get("name"),
                "category": business.get("category"),
                "instagram_username": business.get("instagram_username"),
            },
            "address": {
                **location,
                "full_address": address,
            },
            "coordinates": {
                "latitude": coords.get("latitude"),
                "longitude": coords.get("longitude"),
            },
            "geocoding": {
                "status": coords.get("geocoding_status"),
                "display_name": coords.get("display_name"),
                "provider": "OpenStreetMap Nominatim",
                "match_precision": coords.get("match_precision"),
                "matched_query": coords.get("matched_query"),
            },
            "verification": {
                "business_verified": False,
                "address_verified": False,
                "coordinates_verified": False,
                "user_confirmed": False,
                "status": verification_status,
                "postal_code_conflict": postcode_conflict,
            },
            "confidence": confidence,
            "uncertainties": analysis.get("uncertainties", []),
            "prompt_version": ai_result.prompt_version,
            "ai_provider": ai_result.provider,
            "ai_model": ai_result.model,
            "cache_hit": False,
        }

        if submission:
            submission.analysis_json = analysis
            submission.result_json = result_payload
            submission.prompt_version = ai_result.prompt_version

        db.add(
            ProcessingMetric(
                job_id=job_id,
                stage="pipeline_total",
                duration_ms=int((time.monotonic() - pipeline_started) * 1000),
                success=True,
                cache_hit=False,
                provider=ai_result.provider,
            )
        )
        db.commit()
        return result_payload, (submission.submission_id if submission else None), False

    except HTTPException:
        raise
    except Exception as error:
        logger.exception(
            "Reel analysis failed during stage=%s error_type=%s",
            stage,
            type(error).__name__,
        )
        raise safe_pipeline_error(error, stage) from error
