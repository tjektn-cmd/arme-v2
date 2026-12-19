"""Shared pytest fixtures for ARME v2."""

from __future__ import annotations

from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from arme_v2.config import Settings
from arme_v2.main import create_app


@pytest.fixture()
def settings(tmp_path: Path) -> Settings:
    data_dir = tmp_path / "data"
    data_dir.mkdir(parents=True, exist_ok=True)
    return Settings(
        data_dir=data_dir,
        db_path=data_dir / "arme_v2_test.db",
        api_token="test-secret-token-12345",
        token_auto_generated=False,
        daily_spend_cap_usd=100.0,
        disk_max_percent=95.0,
        watchdog_interval_seconds=3600,
    )


@pytest.fixture()
def client(settings: Settings):
    app = create_app(settings)
    with TestClient(app) as tc:
        yield tc


@pytest.fixture()
def auth_headers(settings: Settings) -> dict[str, str]:
    return {"Authorization": f"Bearer {settings.api_token}"}
