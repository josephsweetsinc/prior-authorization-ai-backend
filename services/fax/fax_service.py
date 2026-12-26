"""Service for fax intake and management."""

import asyncio
import io
import logging
from functools import lru_cache
from typing import Any

from kombu.exceptions import (  # type: ignore[import-untyped]
    OperationalError as BrokerOperationalError,
)
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from core.service import BaseService
from dao import IncomingFaxDAO, RequestFileDAO
from exceptions import (
    FaxNotFoundException,
    FaxNotRetryableException,
    FaxProviderException,
)
from models.incoming_fax import FaxDirection, FaxStatus, IncomingFax
from schemas.fax import (
    IncomingFaxListResponseSchema,
    IncomingFaxResponseSchema,
)
from services.aws.actions import S3Actions, generate_storage_key
from services.fax.ringcentral_client import RingCentralClient

logger = logging.getLogger(__name__)

FAX_STORAGE_PREFIX = 'faxes/inbound'

# The broker connection has intermittently refused a single publish
# attempt (kombu.exceptions.OperationalError: Connection refused)
# with no reproducible root cause despite extensive investigation -
# every manual retry, seconds to minutes later, has always
# succeeded. A short, bounded retry absorbs that transient case
# automatically instead of leaving the fax stuck needing manual
# recovery.
ENQUEUE_MAX_ATTEMPTS = 3
ENQUEUE_RETRY_DELAY_SECONDS = 2.0


@lru_cache(maxsize=1)
def _get_shared_ringcentral_client() -> RingCentralClient:
    """Get a process-wide RingCentralClient singleton.

    RingCentralClient owns an httpx.AsyncClient connection pool that is
    never explicitly closed, so it must not be re-created per request -
    FaxService is instantiated fresh on every request via get_service().
    """
    return RingCentralClient()


def extract_fax_message_ids(payload: dict[str, Any]) -> list[str]:
    """Extract new fax message IDs directly named in a webhook payload.

    Confirmed from a real inbound fax (2026-11-24) delivered to this
    app's actual subscription, which uses the fax-specific event
    filter (`/restapi/v1.0/account/~/extension/~/fax?direction=Inbound`,
    see RingCentralClient.create_subscription's default): RingCentral
    puts the full message record directly in `body` - `body['id']` is
    the new message's id, `body['type']` is `'Fax'` - NOT wrapped in
    a `changes` summary. Earlier assumptions (first that `body.changes`
    entries carried an `ids`/`newMessageIds` array, then that they
    only carried a count) were both based on RingCentral's generic
    message-store notification docs, which turned out not to describe
    this specific event filter's actual shape at all.

    The `changes`-array shapes are kept as a defensive fallback in
    case a differently-configured subscription ever sends that style
    instead, but the direct-body shape above is the one this
    subscription has actually been observed to send.

    Args:
        payload: Parsed JSON body of the webhook request.

    Returns:
        list[str]: Message IDs for new fax messages, or an empty list
            if this payload doesn't name any directly (the caller
            should fall back to count_new_fax_messages()).

    """
    body = payload.get('body', {})

    if body.get('type') == 'Fax' and body.get('id') is not None:
        return [str(body['id'])]

    changes = body.get('changes', [])
    message_ids: list[str] = []
    for change in changes:
        if change.get('type') != 'Fax':
            continue
        ids = change.get('newMessageIds') or change.get('ids') or []
        message_ids.extend(str(mid) for mid in ids)
    return message_ids


def count_new_fax_messages(payload: dict[str, Any]) -> int:
    """Count new fax messages signaled by a webhook payload's changes.

    RingCentral's documented message-store push notification format
    (https://developers.ringcentral.com/guide/notifications/event-filters/message)
    reports only how many new/updated messages there are per type,
    not their IDs - a real inbound fax notification's "Fax" change
    entry carries `newCount: 1` with no `ids`/`newMessageIds` field at
    all. When extract_fax_message_ids() comes back empty, this count
    tells the caller whether that's a genuine fax arrival it needs to
    resolve via the message store, or an unrelated event (SMS,
    voicemail, the subscription's own renewal ping).

    Args:
        payload: Parsed JSON body of the webhook request.

    Returns:
        int: Total `newCount` across all "Fax" change entries.

    """
    changes = payload.get('body', {}).get('changes', [])
    return sum(
        change.get('newCount', 0)
        for change in changes
        if change.get('type') == 'Fax'
    )


class FaxService(BaseService):
    """Service for fax intake, storage, and matching."""

    def __init__(
        self,
        db_session: AsyncSession,
        *,
        fax_dao: IncomingFaxDAO | None = None,
        file_dao: RequestFileDAO | None = None,
        s3_actions: S3Actions | None = None,
        ringcentral_client: RingCentralClient | None = None,
    ) -> None:
        """Initialize FaxService.

        Args:
            db_session: Database session.
            fax_dao: Optional IncomingFaxDAO instance.
            file_dao: Optional RequestFileDAO instance.
            s3_actions: Optional S3Actions instance.
            ringcentral_client: Optional RingCentralClient instance.

        """
        super().__init__(db_session)
        self._fax_dao = fax_dao or IncomingFaxDAO(db_session)
        self._file_dao = file_dao or RequestFileDAO(db_session)
        self._s3_actions = s3_actions or S3Actions()
        self._ringcentral_client = (
            ringcentral_client or _get_shared_ringcentral_client()
        )

    async def process_webhook_payload(
        self,
        payload: dict[str, Any],
    ) -> list[IncomingFax]:
        """Process a RingCentral fax webhook notification payload.

        Extracts new fax message IDs and processes each one. A failure
        processing one message does not prevent the others from being
        processed, since RingCentral may batch several new messages into
        a single webhook delivery.

        Args:
            payload: Parsed JSON body of the webhook request.

        Returns:
            list[IncomingFax]: Faxes created or found for this payload.

        """
        message_ids = extract_fax_message_ids(payload)
        if not message_ids:
            new_count = count_new_fax_messages(payload)
            if new_count > 0:
                message_ids = await self._resolve_new_fax_message_ids(
                    new_count
                )

        if not message_ids:
            # Logged at warning (not info) with the raw body: this fires
            # on every non-fax account event too (SMS, voicemail, the
            # subscription's own renewal ping), but it's also the only
            # evidence available if a real fax notification ever turns
            # out not to carry a usable newCount either - there's no
            # other way to tell those two cases apart after the fact.
            logger.warning(
                'Fax webhook payload had no new fax message IDs: %s',
                payload,
            )
            return []

        results: list[IncomingFax] = []
        for message_id in message_ids:
            try:
                fax = await self.process_inbound_message(message_id)
            except Exception:
                logger.exception(
                    'Failed to process inbound fax message %s', message_id
                )
                continue
            if fax:
                results.append(fax)
        return results

    async def _resolve_new_fax_message_ids(
        self,
        new_count: int,
    ) -> list[str]:
        """Look up newly-arrived fax message IDs via the message store.

        RingCentral's push notification for a real fax arrival reports
        only a count (see count_new_fax_messages), not the message
        ID(s) themselves - they have to be looked up separately.
        Fetches a few extra beyond new_count in case another
        notification lands in between (concurrent faxes, a slightly
        stale count), since process_inbound_message() is idempotent
        and safely no-ops on any message already stored - that makes
        over-fetching harmless, while under-fetching could silently
        drop a fax.

        Args:
            new_count: Number of new fax messages the webhook payload
                reported.

        Returns:
            list[str]: The most recent inbound fax message IDs,
                newest first.

        """
        lookup_limit = new_count + 5
        records = await self._ringcentral_client.list_inbound_fax_messages(
            limit=lookup_limit
        )
        return [
            str(record['id']) for record in records if record.get('id')
        ]

    async def _create_fax_idempotently(
        self,
        *,
        provider_message_id: str,
        **create_kwargs: Any,
    ) -> tuple[IncomingFax, bool]:
        """Create a fax record, tolerating a concurrent duplicate insert.

        process_inbound_message already checks for an existing record
        by provider_message_id before calling this, but that check and
        this insert aren't atomic - a genuinely concurrent redelivery
        of the same webhook event (RingCentral retries on a slow ack)
        can pass both checks before either commits. The column's unique
        constraint then rejects the second insert; rather than letting
        that surface as an unhandled error (which also silently drops
        the webhook delivery one level up), fall back to returning the
        row the other call already created - the same idempotent
        no-op as the early-return path above.

        Args:
            provider_message_id: Fax provider's message ID.
            **create_kwargs: Remaining IncomingFaxDAO.create() kwargs.

        Returns:
            tuple[IncomingFax, bool]: The fax record, and whether this
                call actually created it (False means a concurrent
                call won the race and this is its record - the caller
                should treat that exactly like the pre-existing-record
                case and not re-trigger downstream processing).

        """
        try:
            fax = await self._fax_dao.create(
                provider_message_id=provider_message_id, **create_kwargs
            )
            await self._session.commit()
        except IntegrityError:
            await self._session.rollback()
            existing = await self._fax_dao.get_by_provider_message_id(
                provider_message_id
            )
            if existing is None:
                raise
            logger.info(
                'Fax message %s was created by a concurrent request '
                '(fax id=%s); using that record instead of inserting '
                'a duplicate',
                provider_message_id,
                existing.id,
            )
            return existing, False
        return fax, True

    async def process_inbound_message(
        self,
        message_id: str,
    ) -> IncomingFax | None:
        """Download and store a single inbound fax message.

        Idempotent: if a fax with this provider_message_id already
        exists (e.g. RingCentral redelivered the same webhook event),
        the existing record is returned without reprocessing.

        If any step fails (fetching the message, downloading the
        attachment, or uploading to S3), a FAILED placeholder record
        is still saved before the error propagates, so the fax isn't
        lost without a trace - the webhook response to RingCentral
        doesn't change, so there is no retry to rely on.

        Args:
            message_id: RingCentral message ID.

        Returns:
            IncomingFax | None: The stored (or pre-existing) fax record.

        Raises:
            Exception: Re-raises whatever error caused processing to
                fail, after recording the FAILED placeholder.

        """
        existing = await self._fax_dao.get_by_provider_message_id(
            message_id
        )
        if existing:
            logger.info(
                'Fax message %s already processed (fax id=%s), skipping',
                message_id,
                existing.id,
            )
            return existing

        from_number: str | None = None
        to_number: str | None = None
        page_count: int | None = None
        try:
            message = await self._ringcentral_client.get_message(message_id)
            if message.get('direction') == 'Outbound':
                # Our own fax to Novitas (or any outbound send) shows up
                # in the same account's message feed as the webhook
                # that notified us of it - already recorded as its own
                # OUTBOUND row by send_outbound_fax at send time, so
                # there is nothing new to store here. Without this
                # check, it would be ingested as a fresh patient
                # referral and auto-drafted.
                logger.info(
                    'Fax message %s is Outbound (this account sent it) - '
                    'not a new referral, skipping',
                    message_id,
                )
                return None
            from_number = message.get('from', {}).get('phoneNumber')
            to_recipients = message.get('to', [])
            to_number = (
                to_recipients[0].get('phoneNumber')
                if to_recipients
                else None
            )
            page_count = message.get('faxPageCount') or message.get('pages')

            attachment = self._ringcentral_client.get_document_attachment(
                message
            )
            if not attachment:
                logger.warning(
                    'Fax message %s has no document attachment', message_id
                )
                fax, _ = await self._create_fax_idempotently(
                    provider_message_id=message_id,
                    direction=FaxDirection.INBOUND,
                    status=FaxStatus.FAILED,
                    from_number=from_number,
                    to_number=to_number,
                    page_count=page_count,
                )
                return fax

            content, content_type = (
                await self._ringcentral_client.download_attachment(
                    message_id=message_id,
                    attachment_id=str(attachment['id']),
                )
            )

            extension = (
                '.pdf' if content_type == 'application/pdf' else '.tiff'
            )
            s3_key = generate_storage_key(
                prefix=FAX_STORAGE_PREFIX,
                file_extension=extension,
            )
            self._s3_actions.upload_to_s3(
                s3_key,
                io.BytesIO(content),
                content_type,
                metadata={'ringcentral_message_id': message_id},
            )

            fax, created = await self._create_fax_idempotently(
                provider_message_id=message_id,
                direction=FaxDirection.INBOUND,
                status=FaxStatus.RECEIVED,
                from_number=from_number,
                to_number=to_number,
                page_count=page_count,
                s3_key=s3_key,
                content_type=content_type,
                file_size=len(content),
            )
        except Exception:
            # Fetching the message, downloading the attachment, or
            # uploading to S3 can all fail. The webhook endpoint still
            # responds 200 to RingCentral regardless (see
            # process_webhook_payload), so RingCentral will never retry
            # this message - if no record is saved here, the fax is
            # gone with no trace. Record a FAILED placeholder
            # (idempotently, in case this is itself a concurrent
            # redelivery) so it's at least visible for manual recovery,
            # then let the failure continue to propagate/log as before.
            logger.exception(
                'Failed to process inbound fax message %s; recording a '
                'FAILED placeholder so the delivery is not silently lost',
                message_id,
            )
            await self._session.rollback()
            await self._create_fax_idempotently(
                provider_message_id=message_id,
                direction=FaxDirection.INBOUND,
                status=FaxStatus.FAILED,
                from_number=from_number,
                to_number=to_number,
                page_count=page_count,
            )
            raise
        if not created:
            # A concurrent request already created and is processing
            # this fax - treat it exactly like the early-return above.
            return fax

        logger.info(
            'Stored inbound fax %s (message_id=%s) from %s',
            fax.id,
            message_id,
            from_number,
        )

        # Lazy import to avoid a circular dependency: tasks.fax_processing
        # imports AmbulanceRequestService, which imports FaxService.
        from tasks.fax_processing import (  # noqa: PLC0415
            process_inbound_fax,
        )

        await self._enqueue_with_retry(process_inbound_fax, fax.id)
        return fax

    async def reprocess_failed_fax(self, fax_id: int) -> IncomingFax:
        """Retry storing a fax that failed before ever getting a document.

        FAILED means process_inbound_message's own attempt to fetch
        the message, download the attachment, or upload it to S3
        didn't succeed (e.g. a transient RingCentral timeout) - unlike
        UNRESOLVED, there is no document yet for auto-drafting to
        retry. Re-runs that same fetch/download/store sequence against
        the original provider_message_id, and re-enqueues
        auto-processing on success, same as a normal first-time
        delivery. Left at FAILED again (not re-raised) if the retry
        fails the same way, so this can be tried again without the
        record itself ever disappearing.

        Args:
            fax_id: ID of the FAILED fax to retry.

        Returns:
            IncomingFax: The updated fax - RECEIVED if the retry
                succeeded, FAILED again if it didn't.

        Raises:
            FaxNotRetryableException: If the fax is not currently
                FAILED (e.g. already retried concurrently, or never
                failed in the first place).

        """
        reclaimed = await self._fax_dao.reclaim_failed_for_retry(
            fax_id=fax_id
        )
        if not reclaimed:
            await self._session.rollback()
            raise FaxNotRetryableException
        await self._session.commit()
        fax = reclaimed

        try:
            message = await self._ringcentral_client.get_message(
                fax.provider_message_id
            )
            attachment = self._ringcentral_client.get_document_attachment(
                message
            )
            if not attachment:
                raise FaxProviderException(  # noqa: TRY003
                    'Fax message has no document attachment'
                )

            content, content_type = (
                await self._ringcentral_client.download_attachment(
                    message_id=fax.provider_message_id,
                    attachment_id=str(attachment['id']),
                )
            )
            extension = (
                '.pdf' if content_type == 'application/pdf' else '.tiff'
            )
            s3_key = generate_storage_key(
                prefix=FAX_STORAGE_PREFIX,
                file_extension=extension,
            )
            self._s3_actions.upload_to_s3(
                s3_key,
                io.BytesIO(content),
                content_type,
                metadata={'ringcentral_message_id': fax.provider_message_id},
            )

            fax.s3_key = s3_key
            fax.content_type = content_type
            fax.file_size = len(content)
            await self._session.flush()
            await self._session.commit()
            await self._session.refresh(fax)
        except Exception:
            logger.exception(
                'Retry of failed fax %s (message_id=%s) failed again; '
                'leaving it at FAILED for another retry',
                fax_id,
                fax.provider_message_id,
            )
            await self._session.rollback()
            failed_fax = await self._fax_dao.update_status(
                fax_id=fax_id, status=FaxStatus.FAILED
            )
            await self._session.commit()
            if not failed_fax:
                raise FaxNotFoundException from None
            return failed_fax

        logger.info(
            'Retry succeeded for fax %s (message_id=%s); re-enqueuing '
            'auto-processing',
            fax_id,
            fax.provider_message_id,
        )
        from tasks.fax_processing import (  # noqa: PLC0415
            process_inbound_fax,
        )

        await self._enqueue_with_retry(process_inbound_fax, fax.id)
        return fax

    async def reprocess_stuck_fax(self, fax_id: int) -> IncomingFax:
        """Reclaim a fax a dead worker left stuck at PROCESSING.

        A worker that crashed mid-auto-draft never reaches either the
        normal onward states or the except-handler's UNRESOLVED
        fallback in create_draft_request_from_fax, leaving the fax at
        PROCESSING indefinitely - nothing else ever looks at a fax in
        that state again. An admin uses this only after confirming
        nothing is actually still processing it.

        Args:
            fax_id: ID of the stuck fax to reclaim.

        Returns:
            IncomingFax: The fax, moved back to RECEIVED.

        Raises:
            FaxNotRetryableException: If the fax is not currently
                PROCESSING (already reclaimed by a concurrent call, or
                not stuck in the first place).

        """
        reclaimed = await self._fax_dao.reclaim_stuck_processing(
            fax_id=fax_id
        )
        if not reclaimed:
            await self._session.rollback()
            raise FaxNotRetryableException
        await self._session.commit()
        return reclaimed

    @staticmethod
    async def _enqueue_with_retry(task: Any, fax_id: int) -> None:
        """Enqueue a Celery task, retrying on a transient broker blip.

        Args:
            task: Celery task to call .delay() on.
            fax_id: ID of the fax being enqueued, for logging.

        Raises:
            BrokerOperationalError: If every attempt fails - the fax
                itself is already stored (RECEIVED) regardless, so
                the caller's own handling of this (logging, moving on
                to the next message) is unchanged; this only adds a
                few automatic retries first.

        """
        for attempt in range(1, ENQUEUE_MAX_ATTEMPTS + 1):
            try:
                task.delay(fax_id)
            except BrokerOperationalError:
                if attempt == ENQUEUE_MAX_ATTEMPTS:
                    logger.exception(
                        'Failed to enqueue auto-processing for fax %s '
                        'after %d attempts; it is stored but will need '
                        'manual review/retry',
                        fax_id,
                        ENQUEUE_MAX_ATTEMPTS,
                    )
                    raise
                logger.warning(
                    'Broker connection refused enqueuing fax %s '
                    '(attempt %d/%d); retrying in %.0fs',
                    fax_id,
                    attempt,
                    ENQUEUE_MAX_ATTEMPTS,
                    ENQUEUE_RETRY_DELAY_SECONDS,
                )
                await asyncio.sleep(ENQUEUE_RETRY_DELAY_SECONDS)
            else:
                return

    async def get_fax(self, fax_id: int) -> IncomingFaxResponseSchema:
        """Get a fax by ID, with a presigned download URL.

        Args:
            fax_id: ID of the fax.

        Returns:
            IncomingFaxResponseSchema: Fax details with download URL.

        Raises:
            FaxNotFoundException: If the fax does not exist.

        """
        fax = await self._fax_dao.get_by_id(fax_id)
        if not fax:
            raise FaxNotFoundException

        download_url = None
        if fax.s3_key:
            download_url = self._s3_actions.get_presigned_url(key=fax.s3_key)

        return IncomingFaxResponseSchema.model_validate(fax).model_copy(
            update={'download_url': download_url}
        )

    async def list_faxes(
        self,
        *,
        page: int = 1,
        limit: int = 20,
        status: FaxStatus | None = None,
    ) -> IncomingFaxListResponseSchema:
        """List inbound faxes (the Fax Inbox) with pagination, optionally
        filtered by status.

        Outbound faxes (sent via send_outbound_fax) are excluded - this
        is the inbox of received faxes awaiting review/matching, not a
        log of everything this account has ever faxed.

        Args:
            page: 1-based page number.
            limit: Maximum number of items per page.
            status: Optional status to filter by.

        Returns:
            IncomingFaxListResponseSchema: Paginated list of faxes.

        """  # noqa: D205
        offset = max(0, page - 1) * limit
        faxes, total = await self._fax_dao.get_all(
            offset=offset,
            limit=limit,
            status=status,
            direction=FaxDirection.INBOUND,
        )
        items = [
            IncomingFaxResponseSchema.model_validate(fax).model_copy(
                update={
                    'download_url': (
                        self._s3_actions.get_presigned_url(key=fax.s3_key)
                        if fax.s3_key
                        else None
                    )
                }
            )
            for fax in faxes
        ]
        total_pages = max(1, (total + limit - 1) // limit)
        return IncomingFaxListResponseSchema(
            items=items,
            page=page,
            total=total,
            showing=len(items),
            total_pages=total_pages,
        )

    async def send_outbound_fax(
        self,
        *,
        to_number: str,
        attachments: list[tuple[str, bytes, str]],
        request_id: int | None = None,
        cover_page_text: str | None = None,
    ) -> IncomingFax:
        """Send an outbound fax via RingCentral and record it.

        Args:
            to_number: Destination fax number.
            attachments: List of (filename, content, content_type) tuples.
                At least one attachment is required.
            request_id: Ambulance request this fax relates to, if any.
            cover_page_text: Optional cover page text.

        Returns:
            IncomingFax: Created outbound fax record.

        Raises:
            FaxProviderException: If the send request fails.

        """
        result = await self._ringcentral_client.send_fax(
            to_number=to_number,
            attachments=attachments,
            cover_page_text=cover_page_text,
        )
        provider_message_id = str(result['id'])
        message_status = str(result.get('messageStatus', '')).lower()
        status = (
            FaxStatus.SENT if message_status == 'sent' else FaxStatus.QUEUED
        )

        fax = await self._fax_dao.create(
            provider_message_id=provider_message_id,
            direction=FaxDirection.OUTBOUND,
            status=status,
            to_number=to_number,
            page_count=result.get('faxPageCount') or result.get('pages'),
            request_id=request_id,
        )
        await self._session.commit()
        logger.info(
            'Sent outbound fax %s (message_id=%s) to %s',
            fax.id,
            provider_message_id,
            to_number,
        )
        return fax

    async def link_fax_to_request(
        self,
        *,
        fax_id: int,
        request_id: int,
        matched_by_user_id: int | None,
    ) -> IncomingFaxResponseSchema:
        """Link a fax to an ambulance request, manually or automatically.

        A manual link (matched_by_user_id given) also registers the
        fax's own document as a RequestFile, so the submission gate's
        document check (which only looks at RequestFile rows, not at
        IncomingFax) can find it instead of requiring someone to
        re-upload the same fax by hand. The automatic/AI-drafted path
        (matched_by_user_id=None) skips this - its caller already
        creates the RequestFile itself, using the request's owning
        user rather than this fax's matcher as the uploader.

        Args:
            fax_id: ID of the fax to link.
            request_id: ID of the ambulance request to link to.
            matched_by_user_id: ID of the admin user performing the link,
                or None for an automated match (e.g. AI-drafted from the
                fax itself).

        Returns:
            IncomingFaxResponseSchema: Updated fax.

        Raises:
            FaxNotFoundException: If the fax does not exist.

        """
        fax = await self._fax_dao.link_to_request(
            fax_id=fax_id,
            request_id=request_id,
            matched_by_user_id=matched_by_user_id,
        )
        if not fax:
            raise FaxNotFoundException

        if matched_by_user_id is not None and fax.s3_key:
            existing_files = await self._file_dao.get_by_request_id(
                request_id
            )
            already_attached = any(
                existing.s3_key == fax.s3_key for existing in existing_files
            )
            if not already_attached:
                extension = (
                    '.pdf' if fax.content_type == 'application/pdf'
                    else '.tiff'
                )
                await self._file_dao.create(
                    request_id=request_id,
                    uploaded_by_user_id=matched_by_user_id,
                    filename=f'fax-{fax_id}{extension}',
                    s3_key=fax.s3_key,
                    file_size=fax.file_size or 0,
                    content_type=fax.content_type or 'application/pdf',
                )

        await self._session.commit()
        return IncomingFaxResponseSchema.model_validate(fax)
