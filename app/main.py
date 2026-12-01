from __future__ import annotations

import logging
import time
import uuid
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any

from fastapi import FastAPI, Request, Response
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse, JSONResponse

from app import __version__
from app.api.admin import router as admin_router
from app.api.auth import router as auth_router
from app.api.jobs import router as jobs_router
from app.api.notifications import router as notifications_router
from app.api.reels import router as reels_router
from app.api.users import router as users_router
from app.core.config import get_settings
from app.core.logging import configure_logging, request_id_ctx, user_id_ctx
from app.database.bootstrap import init_database
from app.database.session import check_database_health, get_session_factory
from app.workers.reel_worker import embedded_worker, recover_stale_jobs

logger = logging.getLogger("spotloc.main")
STATIC_DIR = Path(__file__).resolve().parent / "static"


@asynccontextmanager
async def lifespan(_app: FastAPI):
    configure_logging()
    settings = get_settings()
    init_database()

    # Recover any jobs orphaned by a previous server crash/redeploy
    with get_session_factory()() as db:
        recover_stale_jobs(db, worker_id="startup")

    if settings.embedded_worker:
        embedded_worker.start()

    logger.info("SpotLoc API v%s started (env=%s)", __version__, settings.env)
    try:
        yield
    finally:
        if settings.embedded_worker:
            embedded_worker.stop()


def create_app() -> FastAPI:
    settings = get_settings()
    app = FastAPI(
        title="SpotLoc API",
        version=__version__,
        lifespan=lifespan,
    )

    app.add_middleware(
        CORSMiddleware,
        allow_origins=settings.cors_origins,
        allow_credentials=True,
        allow_methods=["GET", "POST", "PATCH", "DELETE", "OPTIONS"],
        allow_headers=["Authorization", "Content-Type", "X-Idempotency-Key", "X-Request-ID"],
    )

    @app.middleware("http")
    async def security_and_correlation_middleware(request: Request, call_next):
        req_id = request.headers.get("x-request-id") or uuid.uuid4().hex[:16]
        tok_req = request_id_ctx.set(req_id)
        tok_user = user_id_ctx.set(None)
        started = time.monotonic()
        try:
            response: Response = await call_next(request)
        finally:
            duration_ms = int((time.monotonic() - started) * 1000)
            logger.info(
                "%s %s completed in %dms",
                request.method,
                request.url.path,
                duration_ms,
            )
            request_id_ctx.reset(tok_req)
            user_id_ctx.reset(tok_user)

        response.headers["X-Request-ID"] = req_id
        response.headers["X-Content-Type-Options"] = "nosniff"
        response.headers["X-Frame-Options"] = "DENY"
        response.headers["Referrer-Policy"] = "strict-origin-when-cross-origin"
        response.headers["Permissions-Policy"] = "camera=(), microphone=(), geolocation=()"
        if settings.is_production:
            response.headers["Strict-Transport-Security"] = "max-age=31536000; includeSubDomains"
        return response

    @app.get("/health")
    def health() -> dict[str, str]:
        return {"status": "ok", "version": __version__}

    @app.get("/health/ready")
    def readiness() -> Response:
        db_ok = check_database_health()
        status_code = 200 if db_ok else 503
        payload: dict[str, Any] = {
            "status": "ready" if db_ok else "degraded",
            "version": __version__,
            "database": "ok" if db_ok else "error",
            "embedded_worker": embedded_worker.is_running,
        }
        return JSONResponse(status_code=status_code, content=payload)

    @app.get("/admin", include_in_schema=False)
    def admin_dashboard() -> FileResponse:
        return FileResponse(STATIC_DIR / "admin.html", media_type="text/html")

    app.include_router(auth_router)
    app.include_router(users_router)
    app.include_router(reels_router)
    app.include_router(jobs_router)
    app.include_router(notifications_router)
    app.include_router(admin_router)

    return app


app = create_app()
