from __future__ import annotations

from typing import Any

from fastapi import HTTPException
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.core.config import get_settings
from app.database.models import SavedLocation, SubscriptionPlan, UsageRecord, User


def resolve_user_reel_limit(db: Session, user: User) -> int | None:
    """
    Resolve the authoritative saved-reel limit for a user:
    1. Admin-configured custom_reel_limit (if set: >=0 caps saves, -1 means unlimited)
    2. SubscriptionPlan.reel_save_limit from subscription_plans
    3. Fallback to settings.free_reel_limit (5) for free plan, None for premium
    """
    if user.custom_reel_limit is not None:
        return None if user.custom_reel_limit < 0 else user.custom_reel_limit

    plan_row = db.get(SubscriptionPlan, user.plan)
    if plan_row is not None:
        return plan_row.reel_save_limit

    if user.plan == "premium":
        return None
    return get_settings().free_reel_limit


def get_user_quota_summary(db: Session, user: User) -> dict[str, Any]:
    saved_count = (
        db.scalar(
            select(func.count())
            .select_from(SavedLocation)
            .where(SavedLocation.user_id == user.user_id)
        )
        or 0
    )
    limit = resolve_user_reel_limit(db, user)
    remaining = None if limit is None else max(0, limit - saved_count)
    return {
        "saved_reel_count": saved_count,
        "reel_limit": limit,
        "remaining_saves": remaining,
    }


def enforce_save_quota(db: Session, user: User) -> dict[str, Any]:
    """Enforce backend-authoritative free-plan save limit (5 Reels by default)."""
    summary = get_user_quota_summary(db, user)
    limit = summary["reel_limit"]
    saved_count = summary["saved_reel_count"]

    if limit is not None and saved_count >= limit:
        raise HTTPException(
            status_code=402,
            detail={
                "code": "free_limit_reached",
                "message": (
                    f"You've reached your free SpotLoc limit! "
                    f"You have saved {saved_count} out of {limit} Reels. Upgrade your "
                    f"subscription to discover and save more places."
                ),
            },
        )
    return summary


def record_usage(
    db: Session,
    user_id: str,
    action: str,
    resource_id: str | None = None,
    quantity: int = 1,
    metadata: dict[str, Any] | None = None,
) -> None:
    db.add(
        UsageRecord(
            user_id=user_id,
            action=action,
            resource_id=resource_id,
            quantity=quantity,
            metadata_json=metadata or {},
        )
    )
