from __future__ import annotations

import os
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient

from app.core.config import reload_settings
from app.database.bootstrap import init_database
from app.database.models import AdminAccount, User
from app.database.session import get_session_factory, reset_database_engine
from app.main import create_app


@pytest.fixture()
def test_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    db_path = tmp_path / "spotloc_test.db"
    monkeypatch.setenv("SPOTLOC_ENV", "test")
    monkeypatch.setenv("DATABASE_URL", f"sqlite:///{db_path}")
    monkeypatch.setenv("SPOTLOC_SECRET_KEY", "test-only-signing-secret-key-at-least-48-bytes-long-xyz")
    monkeypatch.setenv("SPOTLOC_EMBEDDED_WORKER", "false")
    monkeypatch.setenv("SPOTLOC_ADMIN_EMAILS", "admin@spotloc.app")
    monkeypatch.setenv("FREE_REEL_LIMIT", "5")
    reload_settings()
    reset_database_engine(f"sqlite:///{db_path}")
    init_database()
    yield db_path


@pytest.fixture()
def client(test_env) -> TestClient:
    app = create_app()
    with TestClient(app) as c:
        yield c


def auth_headers(token: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {token}"}


def register_user(
    client: TestClient,
    email: str,
    password: str = "StrongPass1234!",
    ip: str | None = None,
) -> dict[str, Any]:
    headers = {"X-Forwarded-For": ip} if ip else {}
    resp = client.post(
        "/api/auth/register",
        json={"email": email, "password": password, "device_name": "Pytest Device", "platform": "android"},
        headers=headers,
    )
    assert resp.status_code == 201, resp.text
    return resp.json()
