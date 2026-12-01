from __future__ import annotations

import logging
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.core.config import get_settings
from app.database.models import AdminAccount, SubscriptionPlan, User
from app.database.session import Base, get_engine, get_session_factory

logger = logging.getLogger("spotloc.bootstrap")


def init_database() -> None:
    """Create tables if they do not exist and seed reference subscription plans."""
    engine = get_engine()
    Base.metadata.create_all(bind=engine)
    session_factory = get_session_factory()
    with session_factory() as db:
        seed_subscription_plans(db)
        sync_bootstrap_admins(db)


def seed_subscription_plans(db: Session) -> None:
    settings = get_settings()
    defaults = [
        {
            "plan_code": "free",
            "display_name": "Free",
            "monthly_price_usd": 0.0,
            "reel_save_limit": settings.free_reel_limit,
            "daily_analysis_limit": 20,
            "features_json": {
                "push_notifications": True,
                "floating_assistant": True,
                "export_data": True,
            },
        },
        {
            "plan_code": "premium",
            "display_name": "SpotLoc Pro",
            "monthly_price_usd": 4.99,
            "reel_save_limit": None,
            "daily_analysis_limit": 200,
            "features_json": {
                "push_notifications": True,
                "floating_assistant": True,
                "export_data": True,
                "priority_processing": True,
            },
        },
    ]

    changed = False
    for plan_data in defaults:
        existing = db.get(SubscriptionPlan, plan_data["plan_code"])
        if not existing:
            db.add(SubscriptionPlan(**plan_data))
            changed = True
    if changed:
        db.commit()


def sync_bootstrap_admins(db: Session) -> None:
    """Grant admin role to any existing user whose email is listed in SPOTLOC_ADMIN_EMAILS."""
    settings = get_settings()
    if not settings.admin_emails:
        return

    changed = False
    for email in settings.admin_emails:
        user = db.scalar(select(User).where(User.email == email))
        if not user:
            continue
        if user.role != "admin":
            user.role = "admin"
            changed = True
        admin_row = db.scalar(select(AdminAccount).where(AdminAccount.user_id == user.user_id))
        if not admin_row:
            db.add(
                AdminAccount(
                    user_id=user.user_id,
                    permission_level="superadmin",
                    is_active=True,
                    granted_by="env_bootstrap",
                )
            )
            changed = True
        elif not admin_row.is_active:
            admin_row.is_active = True
            changed = True

    if changed:
        db.commit()
        logger.info("Synchronized bootstrap admin accounts from SPOTLOC_ADMIN_EMAILS")
