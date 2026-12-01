from __future__ import annotations

import abc
import json
import logging
import re
import time
from dataclasses import dataclass
from typing import Any

import requests
from pydantic import BaseModel, Field, field_validator
from sqlalchemy.orm import Session

import spotloc_agent
from app.core.config import get_settings
from app.database.models import ApiUsage, ProcessingMetric

logger = logging.getLogger("spotloc.services.ai")


class PrimaryBusinessSchema(BaseModel):
    name: str | None = None
    name_status: str = "unknown"
    category: str | None = None
    instagram_username: str | None = None
    is_primary_location: bool = True


class LocationAnalysisSchema(BaseModel):
    original_address_text: str | None = None
    building_number: str | None = None
    street: str | None = None
    block: str | None = None
    locality: str | None = None
    city: str | None = None
    district: str | None = None
    state: str | None = None
    country: str | None = None
    postal_code: str | None = None
    reconstructed_address: str | None = None


class ConfidenceSchema(BaseModel):
    business_identity: float = 0.0
    street_address: float = 0.0
    locality: float = 0.0
    city: float = 0.0
    postal_code: float = 0.0

    @field_validator("*", mode="before")
    @classmethod
    def _clamp_score(cls, v: Any) -> float:
        try:
            num = float(v)
        except (TypeError, ValueError):
            return 0.0
        return max(0.0, min(1.0, num))


class VerificationSchema(BaseModel):
    business_verified: bool = False
    address_verified: bool = False
    coordinates_verified: bool = False
    status: str = "pending_external_research"


class AIAnalysisSchema(BaseModel):
    """Strict structured output contract for AI location intelligence."""

    primary_business: PrimaryBusinessSchema = Field(default_factory=PrimaryBusinessSchema)
    location_analysis: LocationAnalysisSchema = Field(default_factory=LocationAnalysisSchema)
    location_clues: list[dict[str, Any]] = Field(default_factory=list)
    other_places: list[Any] = Field(default_factory=list)
    creator: dict[str, Any] = Field(default_factory=dict)
    confidence: ConfidenceSchema = Field(default_factory=ConfidenceSchema)
    uncertainties: list[str] = Field(default_factory=list)
    browser_search_queries: list[str] = Field(default_factory=list)
    verification: VerificationSchema = Field(default_factory=VerificationSchema)
    reel_url: str | None = None


@dataclass
class AIProviderResult:
    analysis: dict[str, Any]
    provider: str
    model: str
    prompt_version: str
    prompt_tokens: int = 0
    completion_tokens: int = 0
    total_tokens: int = 0
    estimated_cost_usd: float = 0.0
    latency_ms: int = 0


def recover_and_parse_json(raw_text: str) -> dict[str, Any]:
    """
    Parse AI JSON output with resilient malformed-JSON recovery:
    1. Strip markdown code fences.
    2. Try direct json.loads.
    3. Extract outermost {...} JSON object.
    4. Remove trailing commas before closing } or ].
    """
    if not raw_text or not raw_text.strip():
        raise RuntimeError("AI provider returned an empty response.")

    cleaned = raw_text.strip()
    cleaned = re.sub(r"^```(?:json)?\s*", "", cleaned, flags=re.IGNORECASE)
    cleaned = re.sub(r"\s*```$", "", cleaned).strip()

    candidates = [cleaned]

    first_brace = cleaned.find("{")
    last_brace = cleaned.rfind("}")
    if first_brace != -1 and last_brace != -1 and last_brace > first_brace:
        extracted = cleaned[first_brace : last_brace + 1]
        if extracted not in candidates:
            candidates.append(extracted)

    # Also attempt trailing-comma repair on each candidate
    repaired = [re.sub(r",\s*([}\]])", r"\1", c) for c in candidates]
    for candidate in candidates + repaired:
        try:
            parsed = json.loads(candidate)
            if isinstance(parsed, dict):
                return parsed
        except json.JSONDecodeError:
            continue

    raise RuntimeError("AI provider returned malformed JSON that could not be recovered.")


def validate_and_sanitize_analysis(raw_dict: dict[str, Any], reel_url: str | None = None) -> dict[str, Any]:
    """
    Validate AI JSON output against AIAnalysisSchema and enforce SpotLoc's
    verification boundary: AI output MUST NEVER mark a business as verified.
    """
    # Coerce uncertainties to list[str] safely
    if isinstance(raw_dict.get("uncertainties"), list):
        raw_dict["uncertainties"] = [str(item) for item in raw_dict["uncertainties"] if item is not None]
    else:
        raw_dict["uncertainties"] = []

    if isinstance(raw_dict.get("browser_search_queries"), list):
        raw_dict["browser_search_queries"] = [
            str(item) for item in raw_dict["browser_search_queries"] if item is not None
        ]
    else:
        raw_dict["browser_search_queries"] = []

    validated = AIAnalysisSchema.model_validate(raw_dict)
    result = validated.model_dump()
    result["reel_url"] = reel_url or result.get("reel_url")

    # Hard security & truth guardrail: AI can never claim independent verification
    result["verification"] = {
        "business_verified": False,
        "address_verified": False,
        "coordinates_verified": False,
        "status": "pending_external_research",
    }
    return result


class LocationAIProvider(abc.ABC):
    """Replaceable interface for AI location extraction providers."""

    provider_name: str = "generic"

    @abc.abstractmethod
    def analyze_reel(self, reel_data: dict[str, Any]) -> AIProviderResult:
        """Analyze extracted Reel metadata and return validated structured JSON."""


class GeminiFlashProvider(LocationAIProvider):
    """Default SpotLoc 2.0 AI provider backed by Google Gemini Flash."""

    provider_name = "gemini"

    def __init__(self) -> None:
        settings = get_settings()
        self.api_key = settings.gemini_api_key
        self.model = settings.gemini_model
        self.timeout_seconds = settings.gemini_timeout_seconds
        self.max_retries = settings.gemini_max_retries
        self.prompt_version = settings.prompt_version
        self.input_cost_per_1m = settings.gemini_input_cost_per_1m_usd
        self.output_cost_per_1m = settings.gemini_output_cost_per_1m_usd

    def _estimate_cost(self, prompt_tokens: int, completion_tokens: int) -> float:
        return round(
            (prompt_tokens / 1_000_000.0) * self.input_cost_per_1m
            + (completion_tokens / 1_000_000.0) * self.output_cost_per_1m,
            8,
        )

    def analyze_reel(self, reel_data: dict[str, Any]) -> AIProviderResult:
        if not self.api_key:
            raise RuntimeError("GEMINI_API_KEY is missing from server environment.")
        if "\n" in self.api_key or "\r" in self.api_key:
            raise RuntimeError("GEMINI_API_KEY contains invalid newline characters.")

        prompt = spotloc_agent.create_prompt(reel_data)
        api_url = (
            "https://generativelanguage.googleapis.com/v1beta/"
            f"models/{self.model}:generateContent"
        )
        headers = {
            "Content-Type": "application/json",
            "x-goog-api-key": self.api_key,
        }
        payload = {
            "contents": [{"role": "user", "parts": [{"text": prompt}]}],
            "generationConfig": {
                "temperature": 0.1,
                "responseMimeType": "application/json",
                "maxOutputTokens": 4096,
            },
        }

        last_error: Exception | None = None
        for attempt in range(1, max(1, self.max_retries) + 1):
            started = time.monotonic()
            try:
                response = requests.post(
                    api_url,
                    headers=headers,
                    json=payload,
                    timeout=self.timeout_seconds,
                )
                latency_ms = int((time.monotonic() - started) * 1000)

                if response.status_code in {429, 500, 502, 503, 504} and attempt < self.max_retries:
                    backoff = min(2.0 ** attempt, 8.0)
                    logger.warning(
                        "Gemini transient HTTP %s on attempt %s/%s; retrying in %.1fs",
                        response.status_code,
                        attempt,
                        self.max_retries,
                        backoff,
                    )
                    time.sleep(backoff)
                    continue

                if not response.ok:
                    try:
                        err_body = response.json()
                        err_msg = err_body.get("error", {}).get("message") or "Unknown Gemini API error"
                    except ValueError:
                        err_msg = response.text[:500]
                    raise RuntimeError(f"Gemini API returned HTTP {response.status_code}: {err_msg}")

                response_data = response.json()
                candidates = response_data.get("candidates") or []
                if not candidates:
                    block_reason = response_data.get("promptFeedback", {}).get("blockReason")
                    raise RuntimeError(f"Gemini returned no candidates. Block reason: {block_reason or 'unknown'}")

                candidate = candidates[0]
                if candidate.get("finishReason") == "MAX_TOKENS":
                    raise RuntimeError("Gemini response was truncated because the output token limit was reached.")

                parts = candidate.get("content", {}).get("parts", [])
                output_text = "".join(
                    part.get("text", "") for part in parts if isinstance(part, dict)
                ).strip()

                parsed = recover_and_parse_json(output_text)
                validated = validate_and_sanitize_analysis(parsed, reel_url=reel_data.get("reel_url"))

                usage = response_data.get("usageMetadata") or {}
                prompt_tokens = int(usage.get("promptTokenCount") or 0)
                completion_tokens = int(usage.get("candidatesTokenCount") or 0)
                total_tokens = int(usage.get("totalTokenCount") or (prompt_tokens + completion_tokens))
                cost_usd = self._estimate_cost(prompt_tokens, completion_tokens)

                return AIProviderResult(
                    analysis=validated,
                    provider=self.provider_name,
                    model=self.model,
                    prompt_version=self.prompt_version,
                    prompt_tokens=prompt_tokens,
                    completion_tokens=completion_tokens,
                    total_tokens=total_tokens,
                    estimated_cost_usd=cost_usd,
                    latency_ms=latency_ms,
                )

            except (requests.exceptions.Timeout, requests.exceptions.ConnectionError) as exc:
                last_error = exc
                if attempt < self.max_retries:
                    time.sleep(min(2.0 ** attempt, 6.0))
                    continue
                raise RuntimeError(f"Gemini request failed: {type(exc).__name__}") from exc
            except Exception as exc:
                last_error = exc
                raise

        assert last_error is not None
        raise last_error


def get_ai_provider() -> LocationAIProvider:
    settings = get_settings()
    if settings.ai_provider == "gemini":
        return GeminiFlashProvider()
    # Future providers (OpenAI, Claude, local vLLM) can be plugged in here without touching callers
    raise RuntimeError(f"Unsupported AI_PROVIDER configured: {settings.ai_provider}")


def analyze_reel_with_telemetry(
    db: Session,
    reel_data: dict[str, Any],
    user_id: str | None = None,
    job_id: str | None = None,
    provider: LocationAIProvider | None = None,
) -> AIProviderResult:
    ai_provider = provider or get_ai_provider()
    started = time.monotonic()
    try:
        res = ai_provider.analyze_reel(reel_data)
    except Exception as exc:
        latency_ms = int((time.monotonic() - started) * 1000)
        db.add(
            ApiUsage(
                user_id=user_id,
                job_id=job_id,
                provider=ai_provider.provider_name,
                operation="analyze_reel",
                model_name=getattr(ai_provider, "model", None),
                latency_ms=latency_ms,
                success=False,
                cache_hit=False,
            )
        )
        db.add(
            ProcessingMetric(
                job_id=job_id,
                stage="analyzing",
                duration_ms=latency_ms,
                success=False,
                cache_hit=False,
                provider=ai_provider.provider_name,
                error_type=type(exc).__name__,
            )
        )
        db.commit()
        raise

    db.add(
        ApiUsage(
            user_id=user_id,
            job_id=job_id,
            provider=res.provider,
            operation="analyze_reel",
            model_name=res.model,
            prompt_tokens=res.prompt_tokens,
            completion_tokens=res.completion_tokens,
            total_tokens=res.total_tokens,
            latency_ms=res.latency_ms,
            estimated_cost_usd=res.estimated_cost_usd,
            success=True,
            cache_hit=False,
        )
    )
    db.add(
        ProcessingMetric(
            job_id=job_id,
            stage="analyzing",
            duration_ms=res.latency_ms,
            success=True,
            cache_hit=False,
            provider=res.provider,
        )
    )
    db.commit()
    return res
