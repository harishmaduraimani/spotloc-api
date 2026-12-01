from __future__ import annotations

import json
import threading
import time
from datetime import timedelta
from typing import Any

from sqlalchemy.orm import Session

import location_processor
from app.core.config import get_settings
from app.core.security import utc_now
from app.database.models import ApiUsage, GeocodeCache, ProcessingMetric

_geocode_lock = threading.Lock()
_last_geocode_at = 0.0


def geocode_address_cached(
    db: Session,
    address_data: dict[str, Any] | str,
    user_id: str | None = None,
    job_id: str | None = None,
) -> dict[str, Any]:
    """
    Geocode a normalized address using DB-backed GeocodeCache + rate-limited
    OpenStreetMap Nominatim 5-level fallback queries.
    """
    global _last_geocode_at

    if isinstance(address_data, dict):
        address = address_data.get("address") or ""
        cache_data = address_data
    else:
        address = address_data or ""
        cache_data = {"address": address}

    if not address.strip():
        return {
            "latitude": None,
            "longitude": None,
            "geocoding_status": "not_attempted",
            "display_name": None,
            "match_precision": None,
            "matched_query": None,
            "error": "Address is empty",
        }

    key = "geocode-v2:" + json.dumps(cache_data, sort_keys=True, ensure_ascii=False)
    cached = db.get(GeocodeCache, key)
    if cached and isinstance(cached.result_json, dict):
        cached_result = dict(cached.result_json)
        if cached_result.get("latitude") is not None and cached_result.get("longitude") is not None:
            db.add(
                ApiUsage(
                    user_id=user_id,
                    job_id=job_id,
                    provider="nominatim",
                    operation="geocode",
                    latency_ms=0,
                    success=True,
                    cache_hit=True,
                )
            )
            db.add(
                ProcessingMetric(
                    job_id=job_id,
                    stage="resolving_location",
                    duration_ms=0,
                    success=True,
                    cache_hit=True,
                    provider="geocode_cache",
                )
            )
            db.commit()
            return cached_result

        if cached_result.get("geocoding_status") == "not_found" and cached.created_at:
            created = cached.created_at
            now = utc_now()
            if created.tzinfo is None:
                created = created.replace(tzinfo=now.tzinfo)
            if created >= now - timedelta(minutes=30):
                return cached_result

    settings = get_settings()
    started = time.monotonic()
    with _geocode_lock:
        delay = settings.nominatim_min_interval_seconds - (time.monotonic() - _last_geocode_at)
        if delay > 0:
            time.sleep(delay)
        result = location_processor.geocode_address(cache_data, verbose=False)
        _last_geocode_at = time.monotonic()

    latency_ms = int((time.monotonic() - started) * 1000)

    if result.get("geocoding_status") in ("coordinates_found", "not_found"):
        existing = db.get(GeocodeCache, key)
        if existing:
            existing.result_json = result
            existing.created_at = utc_now()
        else:
            db.add(GeocodeCache(address_key=key, result_json=result, created_at=utc_now()))

    db.add(
        ApiUsage(
            user_id=user_id,
            job_id=job_id,
            provider="nominatim",
            operation="geocode",
            latency_ms=latency_ms,
            success=result.get("geocoding_status") != "error",
            cache_hit=False,
        )
    )
    db.add(
        ProcessingMetric(
            job_id=job_id,
            stage="resolving_location",
            duration_ms=latency_ms,
            success=result.get("geocoding_status") != "error",
            cache_hit=False,
            provider="nominatim",
        )
    )
    db.commit()
    return result
