"""Tests for main.py's FastAPI app configuration (docs/OpenAPI gating)."""

import importlib

import pytest

import main
from config.settings import Settings


@pytest.fixture(autouse=True)
def _reset_settings_cache_and_main():
    """Rebuild main.app from the real test environment after each test.

    Settings.load() is memoized per-process, so a test that monkeypatches
    DISABLE_DOCS and reloads main would otherwise leave later tests
    importing `from main import app` with a stale, docs-disabled app.
    """
    yield
    Settings.load.cache_clear()
    importlib.reload(main)


def test_docs_disabled_when_flag_set(monkeypatch):
    """DISABLE_DOCS=true must turn off the OpenAPI schema and docs UIs.

    This app handles Medicare MBIs, DOBs and other PHI - leaving every
    route and schema publicly browsable in prod is the bug being fixed.

    Gated on its own DISABLE_DOCS setting rather than ENV == 'prod':
    Prod's own .env has ENV=dev baked in (a separate, pre-existing
    mislabeling - services/aws/base.py also branches on this exact
    flag to pick AWS credentials, and Prod's EC2 instance has no IAM
    instance profile, so gating on ENV here would either do nothing or
    break S3 access, depending on which way that label eventually gets
    fixed).
    """
    monkeypatch.setenv('DISABLE_DOCS', 'true')
    Settings.load.cache_clear()
    importlib.reload(main)

    assert main.app.docs_url is None
    assert main.app.redoc_url is None
    assert main.app.openapi_url is None


def test_docs_enabled_by_default(monkeypatch):
    """Docs stay available unless DISABLE_DOCS is explicitly set."""
    monkeypatch.delenv('DISABLE_DOCS', raising=False)
    Settings.load.cache_clear()
    importlib.reload(main)

    assert main.app.docs_url == '/docs'
    assert main.app.redoc_url == '/redoc'
    assert main.app.openapi_url == '/openapi.json'
