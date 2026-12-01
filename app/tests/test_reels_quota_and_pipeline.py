from __future__ import annotations

from datetime import timedelta
from typing import Any

import requests

import location_processor
from app.core.security import utc_now
from app.database.models import ReelJob
from app.database.session import get_session_factory
from app.services.apify_service import ReelExtractorProvider
from app.services.gemini_service import (
    AIProviderResult,
    LocationAIProvider,
    recover_and_parse_json,
    validate_and_sanitize_analysis,
)
from app.tests.conftest import auth_headers, register_user
from app.workers.reel_worker import recover_stale_jobs, run_once


class FakeExtractor(ReelExtractorProvider):
    provider_name = "apify"

    def __init__(self) -> None:
        self.calls = 0

    def extract(self, reel_url: str) -> dict[str, Any]:
        self.calls += 1
        return {
            "reel_url": reel_url,
            "reel_id": "3842438631219427449",
            "caption": "Best momos at MoMo Hawker, 1 Gandhi Road, Velachery, Chennai 600042",
            "hashtags": ["chennaifood", "velachery"],
            "creator": {"username": "mr.foodieengineer", "name": "Prasanth"},
            "thumbnail": "https://cdn.example.com/thumb.jpg",
            "video_url": None,
            "tagged_users": [],
            "location": {"name": "Velachery, Chennai", "address": None},
            "timestamp": "2026-01-01T00:00:00Z",
        }


class FakeAIProvider(LocationAIProvider):
    provider_name = "gemini"

    def __init__(self, include_address: bool = True) -> None:
        self.calls = 0
        self.include_address = include_address

    def analyze_reel(self, reel_data: dict[str, Any]) -> AIProviderResult:
        self.calls += 1
        raw = {
            "primary_business": {
                "name": "MoMo Hawker",
                "name_status": "explicit",
                "category": "Food Stall / Restaurant",
                "instagram_username": "momohawker",
            },
            "location_analysis": (
                {
                    "original_address_text": "1, Gandhi Road, Velachery, Chennai, Tamil Nadu 600042",
                    "building_number": "1",
                    "street": "Gandhi Road",
                    "locality": "Velachery",
                    "city": "Chennai",
                    "state": "Tamil Nadu",
                    "country": "India",
                    "postal_code": "600042",
                }
                if self.include_address
                else {}
            ),
            "confidence": {
                "business_identity": 1.0,
                "street_address": 0.9,
                "locality": 1.0,
                "city": 1.0,
                "postal_code": 1.0,
            },
            # Attempt to claim verified=True -> sanitizer MUST force False!
            "verification": {
                "business_verified": True,
                "address_verified": True,
                "coordinates_verified": True,
                "status": "verified",
            },
        }
        validated = validate_and_sanitize_analysis(raw, reel_url=reel_data.get("reel_url"))
        return AIProviderResult(
            analysis=validated,
            provider="gemini",
            model="gemini-3.1-flash-lite",
            prompt_version="2.0.0",
            prompt_tokens=400,
            completion_tokens=200,
            total_tokens=600,
            estimated_cost_usd=0.00009,
            latency_ms=420,
        )


def test_five_reel_free_limit_and_in_place_patch(client):
    u = register_user(client, "quota@example.com", ip="10.1.0.1")
    hdrs = auth_headers(u["access_token"])

    saved_ids = []
    for i in range(5):
        resp = client.post(
            "/api/reels/save",
            headers=hdrs,
            json={
                "reel_url": f"https://www.instagram.com/reel/CODE00000{i}/",
                "business_name": f"Place {i}",
                "category": "Cafe",
                "address": f"{i + 1} Main St, Chennai",
                "latitude": 13.0 + i * 0.01,
                "longitude": 80.2,
            },
        )
        assert resp.status_code == 201, resp.text
        saved_ids.append(resp.json()["reel_id"])

    # 6th save MUST be blocked authoritatively with 402 free_limit_reached
    sixth = client.post(
        "/api/reels/save",
        headers=hdrs,
        json={
            "reel_url": "https://www.instagram.com/reel/CODE000006/",
            "business_name": "Sixth Place",
            "address": "6 Main St, Chennai",
        },
    )
    assert sixth.status_code == 402
    assert sixth.json()["detail"]["code"] == "free_limit_reached"

    # In-place PATCH edit works even at 5/5 limit without touching quota!
    patch_resp = client.patch(
        f"/api/reels/{saved_ids[0]}",
        headers=hdrs,
        json={
            "business_name": "Place 0 Updated",
            "user_confirmed": True,
            "notes": "Visited on Saturday",
        },
    )
    assert patch_resp.status_code == 200
    patched = patch_resp.json()
    assert patched["business_name"] == "Place 0 Updated"
    assert patched["user_confirmed"] is True
    assert patched["verification_status"] == "user_confirmed"
    assert patched["notes"] == "Visited on Saturday"


def test_ai_malformed_json_recovery_and_verification_guardrail():
    messy_output = """Here is the extracted JSON:
    ```json
    {
      "primary_business": {"name": "Filter Coffee Co", "category": "Cafe",},
      "location_analysis": {"city": "Chennai",},
      "confidence": {"business_identity": 1.5, "city": -0.2},
      "verification": {"business_verified": true, "address_verified": true}
    }
    ```
    Hope that helps!"""
    parsed = recover_and_parse_json(messy_output)
    clean = validate_and_sanitize_analysis(parsed, reel_url="https://www.instagram.com/reel/ABC123/")
    assert clean["primary_business"]["name"] == "Filter Coffee Co"
    # Confidence scores clamped to [0, 1]
    assert clean["confidence"]["business_identity"] == 1.0
    assert clean["confidence"]["city"] == 0.0
    # Verification MUST NEVER be True from AI alone
    assert clean["verification"]["business_verified"] is False
    assert clean["verification"]["address_verified"] is False
    assert clean["verification"]["coordinates_verified"] is False


def test_geocoder_network_exception_no_unbound_local_error(monkeypatch):
    def fake_get(*_args, **_kwargs):
        raise requests.exceptions.ConnectionError("Simulated network outage")

    monkeypatch.setattr(location_processor.requests, "get", fake_get)
    monkeypatch.setattr(location_processor, "wait_for_nominatim", lambda: None)
    res = location_processor.geocode_address({"address": "1 Gandhi Road, Chennai", "city": "Chennai"}, verbose=False)
    assert res["geocoding_status"] == "error"
    assert res["latitude"] is None


def test_worker_pipeline_public_cache_and_stale_job_recovery(client, monkeypatch):
    def fake_geocode(address_data, verbose=False):
        return {
            "latitude": 12.9860077,
            "longitude": 80.2277152,
            "geocoding_status": "coordinates_found",
            "display_name": "Gandhi Road, Velachery, Chennai, Tamil Nadu, 600042, India",
            "match_precision": "street",
            "matched_query": "Gandhi Road, Velachery, Chennai",
            "error": None,
        }

    monkeypatch.setattr(location_processor, "geocode_address", fake_geocode)

    u1 = register_user(client, "worker1@example.com", ip="10.2.0.1")
    u2 = register_user(client, "worker2@example.com", ip="10.2.0.2")

    extractor = FakeExtractor()
    ai = FakeAIProvider()

    # User 1 queues a Reel job
    j1 = client.post(
        "/api/reel-jobs",
        headers=auth_headers(u1["access_token"]),
        json={"reel_url": "https://www.instagram.com/reel/DVTFZO1Enh5/?igsh=tracking"},
    ).json()

    processed1 = run_once(worker_id="test-worker-1", extractor=extractor, ai_provider=ai)
    assert processed1 is not None
    assert processed1.status == "completed"
    assert extractor.calls == 1
    assert ai.calls == 1

    res1 = client.get(f"/api/reel-jobs/{j1['job_id']}", headers=auth_headers(u1["access_token"])).json()
    assert res1["status"] == "completed"
    assert res1["result"]["business"]["name"] == "MoMo Hawker"
    assert res1["result"]["geocoding"]["match_precision"] == "street"
    assert res1["result"]["verification"]["business_verified"] is False

    # User 2 submits the SAME public Reel -> served from public cache with ZERO extra Apify/Gemini calls!
    j2 = client.post(
        "/api/reel-jobs",
        headers=auth_headers(u2["access_token"]),
        json={"reel_url": "https://www.instagram.com/reel/DVTFZO1Enh5/"},
    ).json()
    processed2 = run_once(worker_id="test-worker-1", extractor=extractor, ai_provider=ai)
    assert processed2 is not None
    assert processed2.status == "completed"
    assert processed2.cache_hit is True
    assert extractor.calls == 1  # Zero extra Apify calls!
    assert ai.calls == 1  # Zero extra Gemini calls!

    # Test crash recovery: simulate a job stuck in 'analyzing' with an expired lease
    with get_session_factory()() as db:
        stuck = ReelJob(
            user_id=u1["user_id"] if "user_id" in u1 else u1["user"]["user_id"],
            reel_url="https://www.instagram.com/reel/STUCK12345/",
            status="analyzing",
            stage="analyzing",
            worker_id="dead-worker",
            attempt_count=1,
            max_attempts=3,
            locked_until=utc_now() - timedelta(minutes=10),
        )
        db.add(stuck)
        db.commit()
        stuck_id = stuck.job_id

        recovered = recover_stale_jobs(db, worker_id="recovery-test")
        assert recovered == 1
        refreshed = db.get(ReelJob, stuck_id)
        assert refreshed.status == "queued"
        assert refreshed.worker_id is None
