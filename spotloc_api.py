"""
Backward-compatible Render / Uvicorn entrypoint for SpotLoc 2.0.

Preserves `uvicorn spotloc_api:app` while delegating all routes, security,
database models, AI providers, and persistent workers to the modular `app/` package.
"""
from __future__ import annotations

from app.main import app, create_app

__all__ = ["app", "create_app"]
