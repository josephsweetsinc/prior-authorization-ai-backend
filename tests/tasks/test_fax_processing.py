"""Regression tests for Celery task-to-app binding.

@shared_task binds lazily to whichever Celery app is "current" in the
process calling .delay() - and paai_api's FastAPI process never
imports config.celery anywhere in its own import chain (main.py ->
config.router -> endpoints.fax -> services.fax.fax_service ->
tasks.fax_processing), so every .delay() call from inside a webhook
request was silently falling back to Celery's unconfigured built-in
default app (broker_url=None) instead of the Redis-configured
celery_app, failing with kombu.exceptions.OperationalError:
Connection refused - deterministically, not intermittently. These
tests assert the tasks are bound directly to celery_app instead,
which removes the ambiguity regardless of import order elsewhere.
"""

import sys

from config.celery import celery_app
from tasks.expiration_reminders import check_expiration_reminders
from tasks.fax_processing import process_inbound_fax
from tasks.user_tasks import deactivate_unapproved_providers


class TestTaskAppBinding:
    """Test suite asserting tasks bind to the configured celery_app."""

    def test_process_inbound_fax_bound_to_configured_app(self):
        assert process_inbound_fax.app is celery_app
        assert process_inbound_fax.app.conf.broker_url is not None
        assert process_inbound_fax.app.conf.broker_url.startswith(
            'redis://'
        )

    def test_check_expiration_reminders_bound_to_configured_app(self):
        assert check_expiration_reminders.app is celery_app

    def test_deactivate_unapproved_providers_bound_to_configured_app(self):
        assert deactivate_unapproved_providers.app is celery_app


class TestDependenciesAiWarmedUp:
    """Regression test for the dependencies.ai cold-import fork bug.

    Importing tasks.fax_processing (what config.celery's `imports`
    config loads at worker boot, in the MainProcess's main thread,
    before any forking or threading) must resolve dependencies.ai
    eagerly - not leave it for AIExtractionService's own lazy import
    to attempt for the first time later, from the extra thread
    create_draft_request_from_fax runs in, inside an already-forked
    worker child. That combination (forked child, new thread, cold
    import) was observed to deterministically raise
    ModuleNotFoundError: No module named 'dependencies' on Dev, despite
    the identical import succeeding from a fresh, unforked process.
    """

    def test_dependencies_ai_already_in_sys_modules(self):
        assert 'dependencies.ai' in sys.modules
