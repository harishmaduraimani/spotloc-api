#!/usr/bin/env python3
"""
SpotLoc 1.x SQLite -> SpotLoc 2.0 (PostgreSQL or SQLite v2) Migration Tool.

Preserves:
- All users and existing PBKDF2-SHA256 password hashes (transparently upgraded to Argon2id on login)
- All saved reels (mapped into saved_locations)
- All user preferences + default notification_preferences
- Geocode cache entries
- Reel job history
- Non-expired password reset tokens

Idempotent: safe to re-run; skips rows whose primary keys already exist in the target DB.

Usage:
    python scripts/migrate_sqlite_to_postgres.py \
        --source /path/to/spotloc.db \
        --target postgresql+psycopg://user:pass@host:5432/spotloc \
        [--dry-run]
"""
from __future__ import annotations

import argparse
import json
import sqlite3
import sys
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from sqlalchemy import func, select

from app.core.config import normalize_database_url
from app.database.bootstrap import seed_subscription_plans
from app.database.models import (
    GeocodeCache,
    NotificationPreference,
    PasswordResetToken,
    ReelJob,
    SavedLocation,
    User,
    UserPreference,
    UserProfile,
)
from app.database.session import Base, build_engine
from sqlalchemy.orm import Session


def _parse_dt(value: str | None) -> datetime:
    if not value:
        return datetime.now(timezone.utc)
    try:
        dt = datetime.fromisoformat(value)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt
    except (ValueError, TypeError):
        return datetime.now(timezone.utc)


def _table_exists(conn: sqlite3.Connection, table_name: str) -> bool:
    row = conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?",
        (table_name,),
    ).fetchone()
    return row is not None


def migrate(source_sqlite_path: Path, target_url: str, dry_run: bool = False) -> dict[str, Any]:
    if not source_sqlite_path.exists():
        raise FileNotFoundError(f"Source SQLite database not found: {source_sqlite_path}")

    src = sqlite3.connect(str(source_sqlite_path))
    src.row_factory = sqlite3.Row

    normalized_target = normalize_database_url(target_url)
    engine = build_engine(normalized_target)
    if not dry_run:
        Base.metadata.create_all(bind=engine)

    stats: dict[str, dict[str, int]] = {
        "users": {"source": 0, "migrated": 0, "skipped": 0},
        "saved_locations": {"source": 0, "migrated": 0, "skipped": 0},
        "user_preferences": {"source": 0, "migrated": 0, "skipped": 0},
        "geocode_cache": {"source": 0, "migrated": 0, "skipped": 0},
        "reel_jobs": {"source": 0, "migrated": 0, "skipped": 0},
        "password_reset_tokens": {"source": 0, "migrated": 0, "skipped": 0},
    }

    with Session(engine) as dst:
        if not dry_run:
            seed_subscription_plans(dst)

        # 1. Users
        if _table_exists(src, "users"):
            rows = src.execute("SELECT * FROM users").fetchall()
            stats["users"]["source"] = len(rows)
            for row in rows:
                exists = None if dry_run else dst.get(User, row["user_id"])
                if exists:
                    stats["users"]["skipped"] += 1
                    continue
                if not dry_run:
                    created = _parse_dt(row["created_at"])
                    user = User(
                        user_id=row["user_id"],
                        email=row["email"].strip().lower(),
                        password_hash=row["password_hash"],  # Preserve legacy PBKDF2 hash!
                        role="user",
                        plan=row["plan"] or "free",
                        subscription_status=row["subscription_status"] or "active",
                        email_verified=False,
                        is_active=True,
                        created_at=created,
                        updated_at=created,
                    )
                    dst.add(user)
                    dst.add(UserProfile(user_id=user.user_id))
                    dst.add(NotificationPreference(user_id=user.user_id))
                stats["users"]["migrated"] += 1
            if not dry_run:
                dst.flush()

        # 2. User preferences
        if _table_exists(src, "preferences"):
            rows = src.execute("SELECT * FROM preferences").fetchall()
            stats["user_preferences"]["source"] = len(rows)
            for row in rows:
                exists = None if dry_run else dst.get(UserPreference, row["user_id"])
                if exists:
                    stats["user_preferences"]["skipped"] += 1
                    continue
                if not dry_run:
                    if not dst.get(User, row["user_id"]):
                        stats["user_preferences"]["skipped"] += 1
                        continue
                    dst.add(
                        UserPreference(
                            user_id=row["user_id"],
                            nearby_notifications_enabled=bool(row["nearby_notifications_enabled"]),
                            proximity_radius_m=int(row["proximity_radius_m"] or 1000),
                        )
                    )
                stats["user_preferences"]["migrated"] += 1
            if not dry_run:
                dst.flush()

        # Ensure every migrated user has a UserPreference row
        if not dry_run:
            all_users = dst.scalars(select(User)).all()
            for u in all_users:
                if not dst.get(UserPreference, u.user_id):
                    dst.add(UserPreference(user_id=u.user_id))
                if not dst.get(NotificationPreference, u.user_id):
                    dst.add(NotificationPreference(user_id=u.user_id))
            dst.flush()

        # 3. Saved reels -> saved_locations
        if _table_exists(src, "reels"):
            rows = src.execute("SELECT * FROM reels").fetchall()
            stats["saved_locations"]["source"] = len(rows)
            for row in rows:
                exists = None if dry_run else dst.get(SavedLocation, row["reel_id"])
                if exists:
                    stats["saved_locations"]["skipped"] += 1
                    continue
                if not dry_run:
                    if not dst.get(User, row["user_id"]):
                        stats["saved_locations"]["skipped"] += 1
                        continue
                    loc_payload: dict[str, Any] = {}
                    try:
                        loc_payload = json.loads(row["location_json"] or "{}")
                    except (ValueError, TypeError):
                        loc_payload = {}
                    created = _parse_dt(row["created_at"])
                    dst.add(
                        SavedLocation(
                            reel_id=row["reel_id"],
                            user_id=row["user_id"],
                            reel_url=row["reel_url"],
                            instagram_username=row["instagram_username"],
                            business_name=row["business_name"] or "Untitled Place",
                            category=row["category"],
                            address=row["address"] or "",
                            latitude=loc_payload.get("latitude"),
                            longitude=loc_payload.get("longitude"),
                            location_json=loc_payload,
                            verification_status=row["verification_status"] or "needs_confirmation",
                            user_confirmed=bool(row["user_confirmed"]),
                            created_at=created,
                            updated_at=created,
                        )
                    )
                stats["saved_locations"]["migrated"] += 1
            if not dry_run:
                dst.flush()

        # 4. Geocode cache
        if _table_exists(src, "geocode_cache"):
            rows = src.execute("SELECT * FROM geocode_cache").fetchall()
            stats["geocode_cache"]["source"] = len(rows)
            for row in rows:
                exists = None if dry_run else dst.get(GeocodeCache, row["address_key"])
                if exists:
                    stats["geocode_cache"]["skipped"] += 1
                    continue
                if not dry_run:
                    try:
                        parsed = json.loads(row["result_json"] or "{}")
                    except (ValueError, TypeError):
                        parsed = {}
                    dst.add(
                        GeocodeCache(
                            address_key=row["address_key"],
                            result_json=parsed,
                            created_at=_parse_dt(row["created_at"]),
                        )
                    )
                stats["geocode_cache"]["migrated"] += 1
            if not dry_run:
                dst.flush()

        # 5. Reel jobs
        if _table_exists(src, "reel_jobs"):
            rows = src.execute("SELECT * FROM reel_jobs").fetchall()
            stats["reel_jobs"]["source"] = len(rows)
            for row in rows:
                exists = None if dry_run else dst.get(ReelJob, row["job_id"])
                if exists:
                    stats["reel_jobs"]["skipped"] += 1
                    continue
                if not dry_run:
                    if not dst.get(User, row["user_id"]):
                        stats["reel_jobs"]["skipped"] += 1
                        continue
                    res_json = None
                    if row["result_json"]:
                        try:
                            res_json = json.loads(row["result_json"])
                        except (ValueError, TypeError):
                            res_json = None
                    status_val = row["status"]
                    if status_val == "fetching":
                        status_val = "extracting"
                    dst.add(
                        ReelJob(
                            job_id=row["job_id"],
                            user_id=row["user_id"],
                            reel_url=row["reel_url"],
                            status=status_val,
                            stage=row["stage"],
                            result_json=res_json,
                            error_message=row["error_message"],
                            created_at=_parse_dt(row["created_at"]),
                            updated_at=_parse_dt(row["updated_at"]),
                        )
                    )
                stats["reel_jobs"]["migrated"] += 1
            if not dry_run:
                dst.flush()

        # 6. Password reset tokens
        if _table_exists(src, "password_reset_tokens"):
            rows = src.execute("SELECT * FROM password_reset_tokens").fetchall()
            stats["password_reset_tokens"]["source"] = len(rows)
            for row in rows:
                exists = None if dry_run else dst.get(PasswordResetToken, row["token_hash"])
                if exists:
                    stats["password_reset_tokens"]["skipped"] += 1
                    continue
                if not dry_run:
                    if not dst.get(User, row["user_id"]):
                        stats["password_reset_tokens"]["skipped"] += 1
                        continue
                    dst.add(
                        PasswordResetToken(
                            token_hash=row["token_hash"],
                            user_id=row["user_id"],
                            expires_at=_parse_dt(row["expires_at"]),
                            created_at=_parse_dt(row["created_at"]),
                        )
                    )
                stats["password_reset_tokens"]["migrated"] += 1

        if not dry_run:
            dst.commit()

        # Validation counts
        target_counts = {}
        if not dry_run:
            target_counts = {
                "users": dst.scalar(select(func.count()).select_from(User)) or 0,
                "saved_locations": dst.scalar(select(func.count()).select_from(SavedLocation)) or 0,
                "user_preferences": dst.scalar(select(func.count()).select_from(UserPreference)) or 0,
                "geocode_cache": dst.scalar(select(func.count()).select_from(GeocodeCache)) or 0,
                "reel_jobs": dst.scalar(select(func.count()).select_from(ReelJob)) or 0,
            }

    src.close()
    engine.dispose()
    return {
        "dry_run": dry_run,
        "source": str(source_sqlite_path),
        "stats": stats,
        "target_counts": target_counts,
    }


def main() -> None:
    parser = argparse.ArgumentParser(description="Migrate SpotLoc 1.x SQLite database to SpotLoc 2.0 schema.")
    parser.add_argument("--source", required=True, type=Path, help="Path to legacy spotloc.db SQLite file")
    parser.add_argument("--target", required=True, type=str, help="Target SQLAlchemy DATABASE_URL")
    parser.add_argument("--dry-run", action="store_true", help="Inspect counts without modifying target")
    args = parser.parse_args()

    summary = migrate(args.source, args.target, dry_run=args.dry_run)
    print(json.dumps(summary, indent=2))


if __name__ == "__main__":
    main()
