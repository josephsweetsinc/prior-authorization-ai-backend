"""Tests for main.py's FastAPI app configuration (docs/OpenAPI gating)."""

import importlib

import pytest

import main
from config.settings import Settings


@pytest.fixture(autouse=True)
def _reset_settings_cache_and_main():
    """Rebuild main.app from the real test environment after each test.

    Settings.load() is memoized per-process, so a test that monkeypatches
    ENV and reloads main would otherwise leave later tests importing
    `from main import app` with a stale, prod-configured app.
    """
    yield
    Settings.load.cache_clear()
    importlib.reload(main)


def test_docs_disabled_in_prod(monkeypatch):
    """Prod must not expose the OpenAPI schema or docs UIs.

    This app handles Medicare MBIs, DOBs and other PHI - leaving every
    route and schema publicly browsable in prod is the bug being fixed.
    """
    monkeypatch.setenv('ENV', 'prod')
    Settings.load.cache_clear()
    importlib.reload(main)

    assert main.app.docs_url is None
    assert main.app.redoc_url is None
    assert main.app.openapi_url is None


def test_docs_enabled_outside_prod(monkeypatch):
    """Non-prod environments keep docs available for development."""
    monkeypatch.setenv('ENV', 'dev')
    Settings.load.cache_clear()
    importlib.reload(main)

    assert main.app.docs_url == '/docs'
    assert main.app.redoc_url == '/redoc'
    assert main.app.openapi_url == '/openapi.json'
