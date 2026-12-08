import importlib

import pytest
from httpx import ASGITransport, AsyncClient

import src
from src.config import Settings, settings

DOCS_PATHS = ["/docs", "/redoc", "/openapi.json", "/docs/openapi.json"]


def _app_for(environment: str, monkeypatch):
    """The app is built at import time, so rebuild it under the given environment."""
    monkeypatch.setattr(src, "app", src.app)  # restores the original app on teardown
    monkeypatch.setattr(settings, "environment", environment)
    return importlib.reload(src).app


async def _status(app, path: str) -> int:
    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://localhost") as client:
        return (await client.get(path)).status_code


@pytest.mark.asyncio
@pytest.mark.parametrize("path", DOCS_PATHS)
async def test_docs_hidden_in_production(monkeypatch, path):
    assert await _status(_app_for("production", monkeypatch), path) == 404


@pytest.mark.asyncio
@pytest.mark.parametrize("path", ["/docs", "/redoc", "/docs/openapi.json"])
async def test_docs_served_in_development(monkeypatch, path):
    assert await _status(_app_for("development", monkeypatch), path) == 200


def test_environment_defaults_to_production():
    assert Settings.model_fields["environment"].default == "production"
