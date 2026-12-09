"""Celery tasks for automated inbound fax processing."""

import asyncio
import concurrent.futures
import logging

from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from config.celery import celery_app
from config.settings import Settings
from services.ambulance_request import AmbulanceRequestService

logger = logging.getLogger(__name__)

settings = Settings.load()

# Warm up AIExtractionService's own lazy `from dependencies.ai import
# get_llm` (see services/ai/extractor.py) here, eagerly, in whatever
# thread first imports this module - which for a Celery worker is
# always its single-threaded MainProcess, before any task forks or
# threads exist (config.celery's `imports` config loads this module
# at worker boot). Safe to do here specifically: `services` (what
# dependencies.auth would otherwise cycle back through) is already
# fully loaded by the AmbulanceRequestService import above, so this
# resolves immediately rather than lazily.
#
# Without this, the identical import - executed lazily, for the
# first time, from the extra thread create_draft_request_from_fax
# runs in via ThreadPoolExecutor below - deterministically raised
# ModuleNotFoundError: No module named 'dependencies' inside the
# already-forked worker child, despite the exact same import
# succeeding from a fresh, unforked, single-threaded process on the
# same container. A process that forked while multi-threaded
# (Celery's own worker bookkeeping threads) leaves the import
# system's internal state unsafe for a new thread's first cold
# import afterward; importing it once up front, before any forking
# or threading, sidesteps that entirely - every later access from
# any thread is then just a sys.modules cache hit, no fresh path
# resolution involved.
from dependencies.ai import (  # noqa: E402
    get_llm as _warm_up_dependencies_ai,  # noqa: F401
)


@celery_app.task(name='tasks.fax_processing.process_inbound_fax')  # type: ignore[misc]
def process_inbound_fax(fax_id: int) -> int | None:
    """Auto-extract and draft an ambulance request from an inbound fax.

    Triggered by FaxService.process_inbound_message once a fax has
    been downloaded and stored, so this runs off the webhook request
    thread. Delegates the actual extraction and draft creation to
    AmbulanceRequestService.create_draft_request_from_fax, which is
    idempotent per fax_id.

    Bound directly to celery_app (not @shared_task) because this is
    enqueued from inside paai_api's FastAPI process via .delay(),
    which never otherwise imports config.celery - @shared_task binds
    lazily to whatever Celery app is "current" in-process, and since
    paai_api has none, every .delay() call was silently falling back
    to Celery's built-in unconfigured default app (broker_url=None,
    which resolves to amqp://guest@localhost:5672//) instead of the
    Redis-configured celery_app, failing with exactly the same
    kombu.exceptions.OperationalError: Connection refused this module
    has been chasing - deterministically, on every real inbound fax,
    not intermittently. Binding explicitly removes the ambiguity
    regardless of what else has or hasn't been imported.

    Args:
        fax_id: ID of the IncomingFax record to process.

    Returns:
        int | None: The created draft request's ID, or None if the
            fax was not eligible for processing or extraction failed.

    """
    logger.info('Starting inbound fax auto-processing for fax %s', fax_id)

    async def _run() -> int | None:
        """Run the extraction/draft-creation in async context."""
        # Create a new engine for each task to avoid event loop conflicts
        engine = create_async_engine(
            settings.database_settings.url(),
            echo=False,
            pool_pre_ping=True,
        )
        try:
            session_maker = async_sessionmaker(
                bind=engine,
                expire_on_commit=False,
            )
            async with session_maker() as session:
                service = AmbulanceRequestService(db_session=session)
                draft_request = await service.create_draft_request_from_fax(
                    fax_id
                )
                return draft_request.id if draft_request else None
        finally:
            # Clean up engine to avoid connection pool issues
            await engine.dispose()

    # Run in separate thread to avoid event loop conflicts with Celery
    with concurrent.futures.ThreadPoolExecutor() as executor:
        future = executor.submit(asyncio.run, _run())
        try:
            request_id = future.result()
        except Exception:
            logger.exception('Error auto-processing fax %s', fax_id)
            raise
        else:
            logger.info(
                'Completed inbound fax auto-processing for fax %s '
                '(draft request id=%s)',
                fax_id,
                request_id,
            )
            return request_id
