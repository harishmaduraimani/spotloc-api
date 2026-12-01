"""SpotLoc 2.0 initial multi-user schema (19 entities + supporting tables).

Revision ID: 20261201_0001
Revises:
Create Date: 2026-12-01 00:00:00
"""
from __future__ import annotations

from alembic import op

from app.database import models  # noqa: F401
from app.database.session import Base

revision = "20261201_0001"
down_revision = None
branch_labels = None
depends_on = None


def upgrade() -> None:
    bind = op.get_bind()
    Base.metadata.create_all(bind=bind)


def downgrade() -> None:
    bind = op.get_bind()
    Base.metadata.drop_all(bind=bind)
