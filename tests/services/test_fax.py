"""Tests for FaxService."""

from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from kombu.exceptions import OperationalError as BrokerOperationalError

from dao import IncomingFaxDAO
from exceptions import FaxNotFoundException
from models.incoming_fax import FaxDirection, FaxStatus
from services.fax.fax_service import (
    FaxService,
    _get_shared_ringcentral_client,
    count_new_fax_messages,
    extract_fax_message_ids,
)
from services.fax.ringcentral_client import RingCentralClient


class TestExtractFaxMessageIds:
    """Test suite for extract_fax_message_ids()."""

    def test_extracts_id_from_real_confirmed_payload_shape(self):
        """Test the actual shape RingCentral sent for a real inbound fax
        (2026-11-24, this app's own fax-direction=Inbound subscription):
        the full message record directly in `body`, not a `changes`
        summary - this is the one real evidence has confirmed, so it
        takes priority over the other (never actually observed, kept
        only as a defensive fallback) shapes below.
        """  # noqa: D205
        payload = {
            'uuid': '8716170555624735614',
            'event': (
                '/restapi/v1.0/account/~/extension/~'
                '/fax?direction=Inbound'
            ),
            'timestamp': '2026-11-24T21:16:40.307Z',
            'subscriptionId': 'd960bb59-eed2-4df1-9975-76b49ad1e08b',
            'body': {
                'id': 3971500572027,
                'from': {'phoneNumber': '+15551234567'},
                'type': 'Fax',
                'creationTime': '2026-11-24T21:16:27.000Z',
                'direction': 'Inbound',
                'messageStatus': 'Received',
                'faxPageCount': 1,
            },
        }
        assert extract_fax_message_ids(payload) == ['3971500572027']

    def test_ignores_non_fax_direct_body(self):
        """Test that a direct-body notification for a non-Fax type
        (e.g. SMS, on a different subscription) isn't mistaken for one.
        """  # noqa: D205
        payload = {'body': {'id': 123, 'type': 'SMS'}}
        assert extract_fax_message_ids(payload) == []

    def test_extracts_fax_ids_only_from_changes_fallback(self):
        """Test the changes-array fallback shape (never actually
        observed from this app's subscription, kept defensively):
        only IDs from the 'Fax' change bucket are returned.
        """  # noqa: D205
        payload = {
            'body': {
                'changes': [
                    {'type': 'SMS', 'ids': ['sms-1']},
                    {'type': 'Fax', 'ids': ['fax-1', 'fax-2']},
                ]
            }
        }
        assert extract_fax_message_ids(payload) == ['fax-1', 'fax-2']

    def test_no_changes_returns_empty(self):
        """Test that a payload with no changes returns an empty list."""
        assert extract_fax_message_ids({'body': {}}) == []
        assert extract_fax_message_ids({}) == []

    def test_reads_new_message_ids_key(self):
        """Test that the `newMessageIds` key some accounts send is read,
        not just the undocumented `ids` key.
        """  # noqa: D205
        payload = {
            'body': {
                'changes': [
                    {'type': 'Fax', 'newMessageIds': ['fax-1']},
                ]
            }
        }
        assert extract_fax_message_ids(payload) == ['fax-1']

    def test_returns_empty_for_count_only_changes_shape(self):
        """Test that a changes-array entry with only a count (no IDs)
        correctly yields no directly-named IDs, rather than silently
        matching nothing by accident.
        """  # noqa: D205
        payload = {
            'body': {
                'changes': [
                    {'type': 'Fax', 'newCount': 1, 'updatedCount': 0},
                ]
            }
        }
        assert extract_fax_message_ids(payload) == []


class TestCountNewFaxMessages:
    """Test suite for count_new_fax_messages()."""

    def test_counts_new_count_from_fax_changes_only(self):
        """Test that only the 'Fax' bucket's newCount is summed."""
        payload = {
            'body': {
                'changes': [
                    {'type': 'SMS', 'newCount': 5},
                    {'type': 'Fax', 'newCount': 1},
                ]
            }
        }
        assert count_new_fax_messages(payload) == 1

    def test_missing_new_count_defaults_to_zero(self):
        """Test that an omitted newCount (RingCentral omits it when
        zero) is treated as zero, not an error.
        """  # noqa: D205
        payload = {'body': {'changes': [{'type': 'Fax'}]}}
        assert count_new_fax_messages(payload) == 0

    def test_no_changes_returns_zero(self):
        """Test that a payload with no changes returns zero."""
        assert count_new_fax_messages({'body': {}}) == 0
        assert count_new_fax_messages({}) == 0


class TestSharedRingCentralClient:
    """Test suite for _get_shared_ringcentral_client()."""

    def test_returns_same_instance(self):
        """Test that the same RingCentralClient instance is reused, so
        its underlying httpx connection pool isn't re-created per
        request.
        """  # noqa: D205
        assert (
            _get_shared_ringcentral_client()
            is _get_shared_ringcentral_client()
        )


class TestFaxService:
    """Test suite for FaxService."""

    @pytest.fixture(autouse=True)
    def mock_process_inbound_fax_task(self):
        """Prevent process_inbound_message from enqueueing a real Celery
        task, which would try to reach a Redis broker that isn't
        available in tests.
        """  # noqa: D205
        with patch(
            'tasks.fax_processing.process_inbound_fax.delay'
        ) as mock_delay:
            yield mock_delay

    @pytest.fixture
    def mock_s3_actions(self) -> MagicMock:
        """Create mock S3Actions."""
        mock = MagicMock()
        mock.get_presigned_url.return_value = (
            'https://s3.example.com/presigned-url'
        )
        return mock

    @pytest.fixture
    def mock_ringcentral_client(self) -> MagicMock:
        """Create mock RingCentralClient."""
        mock = MagicMock(spec=RingCentralClient)
        mock.get_message = AsyncMock(
            return_value={
                'from': {'phoneNumber': '+15551234567'},
                'to': [{'phoneNumber': '+15557654321'}],
                'faxPageCount': 2,
                'attachments': [
                    {'id': 'att-1', 'contentType': 'application/pdf'}
                ],
            }
        )
        mock.get_document_attachment = MagicMock(
            side_effect=RingCentralClient.get_document_attachment
        )
        mock.download_attachment = AsyncMock(
            return_value=(b'%PDF-1.4 fake content', 'application/pdf')
        )
        return mock

    @pytest.fixture
    def service(
        self,
        db_session,
        mock_s3_actions,
        mock_ringcentral_client,
    ) -> FaxService:
        """Create FaxService instance with mocks."""
        return FaxService(
            db_session=db_session,
            fax_dao=IncomingFaxDAO(db_session),
            s3_actions=mock_s3_actions,
            ringcentral_client=mock_ringcentral_client,
        )

    @pytest.mark.asyncio
    async def test_process_inbound_message_success(
        self,
        service,
        mock_s3_actions,
        mock_ringcentral_client,
        mock_process_inbound_fax_task,
    ):
        """Test successfully processing a new inbound fax message."""
        fax = await service.process_inbound_message('rc-msg-1')

        assert fax is not None
        assert fax.status == FaxStatus.RECEIVED
        assert fax.from_number == '+15551234567'
        assert fax.to_number == '+15557654321'
        assert fax.page_count == 2
        assert fax.file_size == len(b'%PDF-1.4 fake content')
        mock_s3_actions.upload_to_s3.assert_called_once()
        mock_ringcentral_client.download_attachment.assert_awaited_once_with(
            message_id='rc-msg-1', attachment_id='att-1'
        )
        mock_process_inbound_fax_task.assert_called_once_with(fax.id)

    @pytest.mark.asyncio
    async def test_process_inbound_message_idempotent(
        self, service, mock_ringcentral_client, mock_process_inbound_fax_task
    ):
        """Test that reprocessing the same message ID is a no-op."""
        first = await service.process_inbound_message('rc-msg-dup')
        mock_ringcentral_client.get_message.reset_mock()
        mock_process_inbound_fax_task.reset_mock()

        second = await service.process_inbound_message('rc-msg-dup')

        assert second.id == first.id
        mock_ringcentral_client.get_message.assert_not_called()
        mock_process_inbound_fax_task.assert_not_called()

    @pytest.mark.asyncio
    async def test_process_inbound_message_skips_own_outbound_fax(
        self,
        service,
        mock_s3_actions,
        mock_ringcentral_client,
        mock_process_inbound_fax_task,
    ):
        """Test that this account's own outbound fax (e.g. a Novitas
        submission) isn't ingested as a new inbound referral.

        send_outbound_fax already records it as its own OUTBOUND row
        at send time - the webhook notifying us of the same message
        is not a new referral to draft from.
        """  # noqa: D205
        mock_ringcentral_client.get_message = AsyncMock(
            return_value={
                'direction': 'Outbound',
                'from': {'phoneNumber': '+15553334444'},
                'to': [{'phoneNumber': '+15559990000'}],
                'faxPageCount': 2,
            }
        )

        fax = await service.process_inbound_message('rc-own-outbound')

        assert fax is None
        mock_s3_actions.upload_to_s3.assert_not_called()
        mock_process_inbound_fax_task.assert_not_called()

    @pytest.mark.asyncio
    async def test_process_inbound_message_retries_broker_blip(
        self, service, mock_process_inbound_fax_task
    ):
        """Test that a transient broker connection error enqueueing the
        auto-processing task is retried, not left to fail the whole
        request - the fax itself is already safely stored by this
        point regardless of whether enqueueing ever succeeds.
        """  # noqa: D205
        mock_process_inbound_fax_task.side_effect = [
            BrokerOperationalError('connection refused'),
            BrokerOperationalError('connection refused'),
            None,
        ]

        with patch(
            'services.fax.fax_service.asyncio.sleep', new=AsyncMock()
        ) as mock_sleep:
            fax = await service.process_inbound_message('rc-msg-retry')

        assert fax is not None
        assert mock_process_inbound_fax_task.call_count == 3
        assert mock_sleep.await_count == 2

    @pytest.mark.asyncio
    async def test_process_inbound_message_raises_after_max_retries(
        self, service, mock_process_inbound_fax_task
    ):
        """Test that exhausting every retry still surfaces the failure -
        the fax stays stored (RECEIVED) for manual recovery, matching
        today's behavior, just with automatic retries first.
        """  # noqa: D205
        mock_process_inbound_fax_task.side_effect = BrokerOperationalError(
            'connection refused'
        )

        with (
            patch('services.fax.fax_service.asyncio.sleep', new=AsyncMock()),
            pytest.raises(BrokerOperationalError),
        ):
            await service.process_inbound_message('rc-msg-always-fails')

        assert mock_process_inbound_fax_task.call_count == 3

    @pytest.mark.asyncio
    async def test_create_fax_idempotently_recovers_from_race(
        self, service, db_session
    ):
        """Test that a concurrent duplicate insert is recovered from.

        process_inbound_message's existing-record check and the
        create() call aren't atomic, so a genuinely concurrent
        redelivery of the same webhook event can pass that check
        twice before either commits. The second insert then hits the
        unique constraint on provider_message_id - this should
        recover by returning the record the other call created,
        rather than raising.
        """
        fax_dao = IncomingFaxDAO(db_session)
        winner = await fax_dao.create(
            provider_message_id='rc-race-1',
            direction=FaxDirection.INBOUND,
            status=FaxStatus.RECEIVED,
        )
        await db_session.commit()

        fax, created = await service._create_fax_idempotently(  # noqa: SLF001
            provider_message_id='rc-race-1',
            direction=FaxDirection.INBOUND,
            status=FaxStatus.RECEIVED,
        )

        assert created is False
        assert fax.id == winner.id

    @pytest.mark.asyncio
    async def test_process_inbound_message_race_does_not_double_trigger(
        self,
        service,
        mock_ringcentral_client,
        mock_process_inbound_fax_task,
        db_session,
    ):
        """Test that losing the creation race doesn't re-enqueue
        processing for the fax the other request already created.
        """  # noqa: D205
        fax_dao = IncomingFaxDAO(db_session)
        winner = await fax_dao.create(
            provider_message_id='rc-race-2',
            direction=FaxDirection.INBOUND,
            status=FaxStatus.RECEIVED,
        )
        await db_session.commit()

        # The existing-record check in process_inbound_message only
        # sees this row if it runs after the winner's commit; simulate
        # the race by removing it from that lookup (as if the winner's
        # row weren't visible yet) while leaving the unique constraint
        # itself in place to reject the duplicate insert.
        original_get_by_id = fax_dao.get_by_provider_message_id
        call_count = 0

        async def flaky_lookup(provider_message_id: str):
            nonlocal call_count
            call_count += 1
            if call_count == 1:
                return None
            return await original_get_by_id(provider_message_id)

        service._fax_dao.get_by_provider_message_id = flaky_lookup  # noqa: SLF001

        fax = await service.process_inbound_message('rc-race-2')

        assert fax.id == winner.id
        mock_process_inbound_fax_task.assert_not_called()

    @pytest.mark.asyncio
    async def test_process_inbound_message_no_attachment(
        self, service, mock_ringcentral_client, mock_process_inbound_fax_task
    ):
        """Test that a message with no attachments is marked FAILED."""
        mock_ringcentral_client.get_message = AsyncMock(
            return_value={
                'from': {'phoneNumber': '+15551234567'},
                'to': [],
                'attachments': [],
            }
        )

        fax = await service.process_inbound_message('rc-msg-empty')

        assert fax is not None
        assert fax.status == FaxStatus.FAILED
        mock_process_inbound_fax_task.assert_not_called()

    @pytest.mark.asyncio
    async def test_process_inbound_message_no_attachment_commits(
        self, service, mock_ringcentral_client, db_session
    ):
        """Test that the FAILED record for a missing attachment is
        committed, not just flushed - otherwise it disappears once the
        request's session closes.
        """  # noqa: D205
        mock_ringcentral_client.get_message = AsyncMock(
            return_value={
                'from': {'phoneNumber': '+15551234567'},
                'to': [],
                'attachments': [],
            }
        )
        with patch.object(
            db_session, 'commit', wraps=db_session.commit
        ) as mock_commit:
            await service.process_inbound_message('rc-msg-empty-commit')

        mock_commit.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_process_inbound_message_download_failure_is_not_lost(
        self,
        service,
        mock_ringcentral_client,
        mock_process_inbound_fax_task,
        db_session,
    ):
        """Test that a failure after get_message still leaves a durable
        record, instead of the fax vanishing with no trace.

        The webhook endpoint always responds 200 to RingCentral
        regardless of what happens here, so RingCentral never retries
        a failed delivery - if no record is saved before the error
        propagates, the fax is gone for good. A download failure
        (attachment fetch, S3 upload, etc.) must still result in a
        FAILED record carrying whatever message details were already
        known, and the original error must still surface so it isn't
        silently swallowed at this layer.
        """
        mock_ringcentral_client.download_attachment = AsyncMock(
            side_effect=RuntimeError('RingCentral attachment fetch failed')
        )

        with pytest.raises(
            RuntimeError, match='RingCentral attachment fetch failed'
        ):
            await service.process_inbound_message('rc-download-fail')

        fax_dao = IncomingFaxDAO(db_session)
        fax = await fax_dao.get_by_provider_message_id('rc-download-fail')
        assert fax is not None
        assert fax.status == FaxStatus.FAILED
        assert fax.from_number == '+15551234567'
        assert fax.to_number == '+15557654321'
        mock_process_inbound_fax_task.assert_not_called()

    @pytest.mark.asyncio
    async def test_process_inbound_message_get_message_failure_is_not_lost(
        self,
        service,
        mock_ringcentral_client,
        db_session,
    ):
        """Test that a failure fetching the message itself (before any
        details are known) still leaves a FAILED placeholder record.
        """
        mock_ringcentral_client.get_message = AsyncMock(
            side_effect=RuntimeError('RingCentral API unreachable')
        )

        with pytest.raises(RuntimeError, match='RingCentral API unreachable'):
            await service.process_inbound_message('rc-get-message-fail')

        fax_dao = IncomingFaxDAO(db_session)
        fax = await fax_dao.get_by_provider_message_id(
            'rc-get-message-fail'
        )
        assert fax is not None
        assert fax.status == FaxStatus.FAILED
        assert fax.from_number is None

    @pytest.mark.asyncio
    async def test_process_webhook_payload_processes_all_fax_ids(
        self, service
    ):
        """Test that a webhook payload with multiple fax IDs processes all."""
        payload = {
            'body': {
                'changes': [
                    {'type': 'Fax', 'ids': ['rc-a', 'rc-b']},
                ]
            }
        }

        results = await service.process_webhook_payload(payload)

        assert len(results) == 2

    @pytest.mark.asyncio
    async def test_process_webhook_payload_resolves_ids_via_count(
        self, service, mock_ringcentral_client
    ):
        """Test that a real-shaped notification (newCount, no IDs) is
        resolved by looking up the message store, instead of being
        mistaken for "no new fax" and dropped.
        """  # noqa: D205
        mock_ringcentral_client.list_inbound_fax_messages = AsyncMock(
            return_value=[{'id': 'rc-real-1'}, {'id': 'rc-real-2'}]
        )

        results = await service.process_webhook_payload(
            {'body': {'changes': [{'type': 'Fax', 'newCount': 1}]}}
        )

        assert len(results) == 2
        mock_ringcentral_client.list_inbound_fax_messages.assert_awaited_once_with(
            limit=6
        )

    @pytest.mark.asyncio
    async def test_process_webhook_payload_no_fax_changes(self, service):
        """Test that a payload with no fax changes processes nothing."""
        results = await service.process_webhook_payload(
            {'body': {'changes': [{'type': 'SMS', 'ids': ['sms-1']}]}}
        )
        assert results == []

    @pytest.mark.asyncio
    async def test_process_webhook_payload_continues_after_one_failure(
        self, service, mock_ringcentral_client
    ):
        """Test that one failing message doesn't stop the others."""

        async def get_message_side_effect(message_id: str):
            if message_id == 'rc-bad':
                raise RuntimeError('boom')
            return {
                'from': {'phoneNumber': '+15551234567'},
                'to': [{'phoneNumber': '+15557654321'}],
                'attachments': [
                    {'id': 'att-1', 'contentType': 'application/pdf'}
                ],
            }

        mock_ringcentral_client.get_message = AsyncMock(
            side_effect=get_message_side_effect
        )

        results = await service.process_webhook_payload(
            {
                'body': {
                    'changes': [
                        {'type': 'Fax', 'ids': ['rc-bad', 'rc-good']}
                    ]
                }
            }
        )

        assert len(results) == 1

    @pytest.mark.asyncio
    async def test_get_fax_not_found(self, service):
        """Test that getting a nonexistent fax raises."""
        with pytest.raises(FaxNotFoundException):
            await service.get_fax(999999)

    @pytest.mark.asyncio
    async def test_get_fax_includes_download_url(
        self, service, mock_s3_actions
    ):
        """Test that get_fax includes a presigned download URL."""
        created = await service.process_inbound_message('rc-msg-url')

        result = await service.get_fax(created.id)

        assert result.download_url == 'https://s3.example.com/presigned-url'
        mock_s3_actions.get_presigned_url.assert_called_once_with(
            key=created.s3_key
        )

    @pytest.mark.asyncio
    async def test_list_faxes_pagination(self, service):
        """Test that list_faxes returns paginated results."""
        for i in range(3):
            await service.process_inbound_message(f'rc-list-{i}')

        result = await service.list_faxes(page=1, limit=2)

        assert result.total == 3
        assert result.showing == 2
        assert result.total_pages == 2

    @pytest.mark.asyncio
    async def test_list_faxes_excludes_outbound(
        self, service, mock_ringcentral_client
    ):
        """Test that list_faxes (the Fax Inbox) never includes faxes this
        account sent, only ones it received.
        """  # noqa: D205
        inbound = await service.process_inbound_message('rc-list-inbound')
        mock_ringcentral_client.send_fax = AsyncMock(
            return_value={
                'id': 'rc-list-outbound',
                'messageStatus': 'Sent',
                'faxPageCount': 1,
            }
        )
        await service.send_outbound_fax(
            to_number='+15559990000',
            attachments=[('doc.pdf', b'%PDF-fake', 'application/pdf')],
        )

        result = await service.list_faxes(page=1, limit=20)

        assert result.total == 1
        assert [item.id for item in result.items] == [inbound.id]

    @pytest.mark.asyncio
    async def test_list_faxes_includes_download_url(
        self, service, mock_s3_actions
    ):
        """Test that list_faxes includes a presigned download URL for
        each item, same as get_fax does for a single fax.
        """  # noqa: D205
        created = await service.process_inbound_message('rc-list-url')

        result = await service.list_faxes(page=1, limit=20)

        assert result.items[0].download_url == (
            'https://s3.example.com/presigned-url'
        )
        mock_s3_actions.get_presigned_url.assert_called_once_with(
            key=created.s3_key
        )

    @pytest.mark.asyncio
    async def test_link_fax_to_request_not_found(self, service):
        """Test that linking a nonexistent fax raises."""
        with pytest.raises(FaxNotFoundException):
            await service.link_fax_to_request(
                fax_id=999999,
                request_id=1,
                matched_by_user_id=1,
            )

    @pytest.mark.asyncio
    async def test_manual_link_creates_request_file(
        self,
        service,
        user_factory,
        ambulance_request_factory,
        request_file_dao,
    ):
        """Test that a manual link also registers the fax's document
        as a RequestFile, so the submission gate's document check can
        find it without someone re-uploading the same fax by hand.
        """  # noqa: D205
        admin = await user_factory(email='admin@example.com')
        request = await ambulance_request_factory(user_id=admin.id)
        fax = await service.process_inbound_message('rc-manual-link')

        linked = await service.link_fax_to_request(
            fax_id=fax.id,
            request_id=request.id,
            matched_by_user_id=admin.id,
        )

        assert linked.request_id == request.id
        files = await request_file_dao.get_by_request_id(request.id)
        assert len(files) == 1
        assert files[0].s3_key == fax.s3_key
        assert files[0].uploaded_by_user_id == admin.id

    @pytest.mark.asyncio
    async def test_manual_link_does_not_duplicate_request_file(
        self,
        service,
        user_factory,
        ambulance_request_factory,
        request_file_dao,
    ):
        """Test that re-linking the same fax to the same request does
        not create a second RequestFile for the same document.
        """  # noqa: D205
        admin = await user_factory(email='admin2@example.com')
        request = await ambulance_request_factory(user_id=admin.id)
        fax = await service.process_inbound_message('rc-manual-relink')

        await service.link_fax_to_request(
            fax_id=fax.id,
            request_id=request.id,
            matched_by_user_id=admin.id,
        )
        await service.link_fax_to_request(
            fax_id=fax.id,
            request_id=request.id,
            matched_by_user_id=admin.id,
        )

        files = await request_file_dao.get_by_request_id(request.id)
        assert len(files) == 1

    @pytest.mark.asyncio
    async def test_send_outbound_fax_success(
        self, service, mock_ringcentral_client
    ):
        """Test that a successful outbound send is recorded as SENT."""
        mock_ringcentral_client.send_fax = AsyncMock(
            return_value={
                'id': 'rc-out-1',
                'messageStatus': 'Sent',
                'faxPageCount': 3,
            }
        )

        fax = await service.send_outbound_fax(
            to_number='+15559990000',
            attachments=[('doc.pdf', b'%PDF-fake', 'application/pdf')],
            request_id=42,
            cover_page_text='Cover text',
        )

        assert fax.direction == FaxDirection.OUTBOUND
        assert fax.status == FaxStatus.SENT
        assert fax.to_number == '+15559990000'
        assert fax.request_id == 42
        assert fax.page_count == 3
        mock_ringcentral_client.send_fax.assert_awaited_once_with(
            to_number='+15559990000',
            attachments=[('doc.pdf', b'%PDF-fake', 'application/pdf')],
            cover_page_text='Cover text',
        )

    @pytest.mark.asyncio
    async def test_send_outbound_fax_queued_status(
        self, service, mock_ringcentral_client
    ):
        """Test that a non-'Sent' provider status is recorded as QUEUED."""
        mock_ringcentral_client.send_fax = AsyncMock(
            return_value={'id': 'rc-out-2', 'messageStatus': 'Queued'}
        )

        fax = await service.send_outbound_fax(
            to_number='+15559990000',
            attachments=[('doc.pdf', b'%PDF-fake', 'application/pdf')],
        )

        assert fax.status == FaxStatus.QUEUED
        assert fax.request_id is None
