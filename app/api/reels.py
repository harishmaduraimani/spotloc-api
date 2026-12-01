from __future__ import annotations

import json
from typing import Any

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, Field, field_validator
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.api.deps import get_current_user
from app.core.security import canonicalize_instagram_reel_url, enforce_rate_limit
from app.database.models import SavedLocation, User
from app.database.session import get_db
from app.services.pipeline_service import run_reel_pipeline
from app.services.usage_service import (
    enforce_save_quota,
    get_user_quota_summary,
    record_usage,
)

router = APIRouter(prefix="/api/reels", tags=["reels"])


class AnalyzeRequest(BaseModel):
    reel_url: str = Field(min_length=12, max_length=2048)

    @field_validator("reel_url")
    @classmethod
    def validate_url(cls, value: str) -> str:
        return canonicalize_instagram_reel_url(value)


class SaveReelRequest(BaseModel):
    reel_url: str = Field(min_length=12, max_length=2048)
    business_name: str = Field(min_length=1, max_length=200)
    category: str | None = Field(default=None, max_length=100)
    instagram_username: str | None = Field(default=None, max_length=100)
    address: str = Field(min_length=1, max_length=1000)
    latitude: float | None = Field(default=None, ge=-90, le=90)
    longitude: float | None = Field(default=None, ge=-180, le=180)
    verification_status: str = Field(
        default="needs_confirmation",
        pattern="^(needs_confirmation|user_confirmed|user_review_required)$",
    )
    user_confirmed: bool = False
    notes: str | None = Field(default=None, max_length=1000)
    business_id: str | None = Field(default=None, max_length=64)
    location_id: str | None = Field(default=None, max_length=64)

    @field_validator("reel_url")
    @classmethod
    def validate_url(cls, value: str) -> str:
        return canonicalize_instagram_reel_url(value)


class PatchReelRequest(BaseModel):
    business_name: str | None = Field(default=None, min_length=1, max_length=200)
    category: str | None = Field(default=None, max_length=100)
    instagram_username: str | None = Field(default=None, max_length=100)
    address: str | None = Field(default=None, min_length=1, max_length=1000)
    latitude: float | None = Field(default=None, ge=-90, le=90)
    longitude: float | None = Field(default=None, ge=-180, le=180)
    verification_status: str | None = Field(
        default=None,
        pattern="^(needs_confirmation|user_confirmed|user_review_required)$",
    )
    user_confirmed: bool | None = None
    notes: str | None = Field(default=None, max_length=1000)


def _serialize_saved_location(row: SavedLocation) -> dict[str, Any]:
    loc_dict = dict(row.location_json) if isinstance(row.location_json, dict) else {}
    loc_dict.setdefault("reel_url", row.reel_url)
    loc_dict.setdefault("business_name", row.business_name)
    loc_dict.setdefault("category", row.category)
    loc_dict.setdefault("instagram_username", row.instagram_username)
    loc_dict.setdefault("address", row.address)
    loc_dict.setdefault("latitude", row.latitude)
    loc_dict.setdefault("longitude", row.longitude)
    loc_dict["user_confirmed"] = bool(row.user_confirmed)
    loc_dict["verification_status"] = row.verification_status

    return {
        "reel_id": row.reel_id,
        "reel_url": row.reel_url,
        "instagram_username": row.instagram_username,
        "business_name": row.business_name,
        "category": row.category,
        "address": row.address,
        "latitude": row.latitude,
        "longitude": row.longitude,
        "location_json": json.dumps(loc_dict),
        "location": loc_dict,
        "verification_status": row.verification_status,
        "user_confirmed": bool(row.user_confirmed),
        "notes": row.notes,
        "created_at": row.created_at.isoformat() if row.created_at else None,
        "updated_at": row.updated_at.isoformat() if row.updated_at else None,
    }


@router.post("/analyze")
def analyze_reel(
    body: AnalyzeRequest,
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> dict[str, Any]:
    enforce_rate_limit(db, f"analyze:{user.user_id}", max_hits=10, period_seconds=3600)
    result, _sub_id, _cache_hit = run_reel_pipeline(
        db=db,
        canonical_reel_url=body.reel_url,
        user_id=user.user_id,
    )
    record_usage(db, user.user_id, action="reel_analyze_sync", metadata={"reel_url": body.reel_url})
    db.commit()
    return result


@router.get("")
def list_reels(
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> list[dict[str, Any]]:
    rows = db.scalars(
        select(SavedLocation)
        .where(SavedLocation.user_id == user.user_id)
        .order_by(SavedLocation.created_at.desc())
    ).all()
    return [_serialize_saved_location(r) for r in rows]


@router.post("/save", status_code=201)
def save_reel(
    body: SaveReelRequest,
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> dict[str, Any]:
    duplicate = db.scalar(
        select(SavedLocation).where(
            SavedLocation.user_id == user.user_id,
            SavedLocation.reel_url == body.reel_url,
        )
    )
    if duplicate:
        raise HTTPException(status_code=409, detail="You have already saved this Reel.")

    # Backend-authoritative quota enforcement (never trust client-side checks)
    enforce_save_quota(db, user)

    verification_status = "user_confirmed" if body.user_confirmed else body.verification_status
    values = body.model_dump()
    values["verification_status"] = verification_status
    values["user_confirmed"] = bool(body.user_confirmed)

    saved = SavedLocation(
        user_id=user.user_id,
        business_id=body.business_id,
        location_id=body.location_id,
        reel_url=body.reel_url,
        instagram_username=body.instagram_username,
        business_name=body.business_name.strip(),
        category=body.category,
        address=body.address.strip(),
        latitude=body.latitude,
        longitude=body.longitude,
        location_json=values,
        verification_status=verification_status,
        user_confirmed=bool(body.user_confirmed),
        notes=body.notes,
    )
    db.add(saved)
    db.flush()

    record_usage(
        db,
        user_id=user.user_id,
        action="reel_save",
        resource_id=saved.reel_id,
        metadata={"reel_url": body.reel_url},
    )
    db.commit()
    db.refresh(saved)

    quota = get_user_quota_summary(db, user)
    return {
        "reel_id": saved.reel_id,
        "created_at": saved.created_at.isoformat() if saved.created_at else None,
        **quota,
    }


@router.patch("/{reel_id}")
def update_saved_reel(
    reel_id: str,
    body: PatchReelRequest,
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> dict[str, Any]:
    """In-place edit of a saved location without deleting/re-saving or affecting quota."""
    row = db.scalar(
        select(SavedLocation).where(
            SavedLocation.reel_id == reel_id,
            SavedLocation.user_id == user.user_id,
        )
    )
    if not row:
        raise HTTPException(status_code=404, detail="Saved Reel not found.")

    loc_dict = dict(row.location_json) if isinstance(row.location_json, dict) else {}

    if body.business_name is not None:
        row.business_name = body.business_name.strip()
        loc_dict["business_name"] = row.business_name
    if body.category is not None:
        row.category = body.category.strip() or None
        loc_dict["category"] = row.category
    if body.instagram_username is not None:
        row.instagram_username = body.instagram_username.strip() or None
        loc_dict["instagram_username"] = row.instagram_username
    if body.address is not None:
        row.address = body.address.strip()
        loc_dict["address"] = row.address
    if body.latitude is not None:
        row.latitude = body.latitude
        loc_dict["latitude"] = body.latitude
    if body.longitude is not None:
        row.longitude = body.longitude
        loc_dict["longitude"] = body.longitude
    if body.notes is not None:
        row.notes = body.notes
        loc_dict["notes"] = body.notes
    if body.user_confirmed is not None:
        row.user_confirmed = bool(body.user_confirmed)
        loc_dict["user_confirmed"] = row.user_confirmed
        if row.user_confirmed:
            row.verification_status = "user_confirmed"
    if body.verification_status is not None and not (body.user_confirmed is True):
        row.verification_status = body.verification_status
    loc_dict["verification_status"] = row.verification_status

    row.location_json = loc_dict
    db.commit()
    db.refresh(row)
    return _serialize_saved_location(row)


@router.delete("/{reel_id}", status_code=204)
def delete_reel(
    reel_id: str,
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> None:
    row = db.scalar(
        select(SavedLocation).where(
            SavedLocation.reel_id == reel_id,
            SavedLocation.user_id == user.user_id,
        )
    )
    if not row:
        raise HTTPException(status_code=404, detail="Saved Reel not found.")
    db.delete(row)
    db.commit()
