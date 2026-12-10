"""Tests for IncomingFaxDAO."""

import pytest

from dao import IncomingFaxDAO
from models.incoming_fax import FaxDirection, FaxStatus


@pytest.fixture
def fax_dao(db_session):
    """Create IncomingFaxDAO instance."""
    return IncomingFaxDAO(db_session)


class TestIncomingFaxDAO:
    """Test suite for IncomingFaxDAO."""

    @pytest.mark.asyncio
    async def test_create_and_get_by_provider_message_id(
        self, fax_dao, db_session
    ):
        """Test creating a fax and retrieving it by provider message ID."""
        fax = await fax_dao.create(
            provider_message_id='rc-123',
            from_number='+15551234567',
            to_number='+15557654321',
            page_count=2,
            s3_key='faxes/inbound/2026/09/08/abc.pdf',
            content_type='application/pdf',
            file_size=1024,
        )
        await db_session.commit()

        assert fax.id is not None
        assert fax.status == FaxStatus.RECEIVED
        assert fax.direction == FaxDirection.INBOUND

        found = await fax_dao.get_by_provider_message_id('rc-123')
        assert found is not None
        assert found.id == fax.id

    @pytest.mark.asyncio
    async def test_get_by_provider_message_id_not_found(self, fax_dao):
        """Test that a missing provider message ID returns None."""
        found = await fax_dao.get_by_provider_message_id('does-not-exist')
        assert found is None

    @pytest.mark.asyncio
    async def test_get_all_filters_by_status(self, fax_dao, db_session):
        """Test that get_all filters faxes by status."""
        await fax_dao.create(
            provider_message_id='rc-1', status=FaxStatus.RECEIVED
        )
        await fax_dao.create(
            provider_message_id='rc-2', status=FaxStatus.UNRESOLVED
        )
        await db_session.commit()

        faxes, total = await fax_dao.get_all(status=FaxStatus.UNRESOLVED)

        assert total == 1
        assert len(faxes) == 1
        assert faxes[0].provider_message_id == 'rc-2'

    @pytest.mark.asyncio
    async def test_get_all_pagination(self, fax_dao, db_session):
        """Test that get_all paginates results correctly."""
        for i in range(5):
            await fax_dao.create(provider_message_id=f'rc-{i}')
        await db_session.commit()

        faxes, total = await fax_dao.get_all(offset=0, limit=2)
        assert total == 5
        assert len(faxes) == 2

    @pytest.mark.asyncio
    async def test_link_to_request(
        self, fax_dao, db_session, user_factory, ambulance_request_factory
    ):
        """Test linking a fax to an ambulance request."""
        user = await user_factory()
        request = await ambulance_request_factory(user_id=user.id)
        fax = await fax_dao.create(provider_message_id='rc-link')
        await db_session.commit()

        updated = await fax_dao.link_to_request(
            fax_id=fax.id,
            request_id=request.id,
            matched_by_user_id=user.id,
        )
        await db_session.commit()

        assert updated is not None
        assert updated.status == FaxStatus.MATCHED
        assert updated.request_id == request.id
        assert updated.matched_by_user_id == user.id

    @pytest.mark.asyncio
    async def test_link_to_request_not_found(self, fax_dao):
        """Test that linking a nonexistent fax returns None."""
        result = await fax_dao.link_to_request(
            fax_id=999999,
            request_id=1,
            matched_by_user_id=1,
        )
        assert result is None

    @pytest.mark.asyncio
    async def test_update_status(self, fax_dao, db_session):
        """Test updating a fax's processing status."""
        fax = await fax_dao.create(provider_message_id='rc-status')
        await db_session.commit()

        updated = await fax_dao.update_status(
            fax_id=fax.id, status=FaxStatus.PROCESSING
        )
        await db_session.commit()

        assert updated is not None
        assert updated.status == FaxStatus.PROCESSING

    @pytest.mark.asyncio
    async def test_update_status_not_found(self, fax_dao):
        """Test that updating a nonexistent fax returns None."""
        result = await fax_dao.update_status(
            fax_id=999999, status=FaxStatus.UNRESOLVED
        )
        assert result is None

    @pytest.mark.asyncio
    async def test_claim_from_received_succeeds_when_received(
        self, fax_dao, db_session
    ):
        """Test that a RECEIVED fax can be claimed and transitioned."""
        fax = await fax_dao.create(provider_message_id='rc-claim-1')
        await db_session.commit()

        claimed = await fax_dao.claim_from_received(
            fax_id=fax.id, new_status=FaxStatus.PROCESSING
        )
        await db_session.commit()

        assert claimed is not None
        assert claimed.status == FaxStatus.PROCESSING

    @pytest.mark.asyncio
    async def test_claim_from_received_fails_when_not_received(
        self, fax_dao, db_session
    ):
        """Test that a second claim on an already-claimed fax is a no-op.

        Simulates the concurrent-redelivery race this method exists to
        close: once the first caller's claim has moved the fax off
        RECEIVED, a second caller trying to claim the same fax_id must
        get None back, not a second successful transition.
        """
        fax = await fax_dao.create(provider_message_id='rc-claim-2')
        await db_session.commit()

        first = await fax_dao.claim_from_received(
            fax_id=fax.id, new_status=FaxStatus.PROCESSING
        )
        await db_session.commit()
        assert first is not None

        second = await fax_dao.claim_from_received(
            fax_id=fax.id, new_status=FaxStatus.PROCESSING
        )
        await db_session.commit()

        assert second is None
        unchanged = await fax_dao.get_by_id(fax.id)
        assert unchanged.status == FaxStatus.PROCESSING

    @pytest.mark.asyncio
    async def test_claim_from_received_not_found(self, fax_dao):
        """Test that claiming a nonexistent fax returns None."""
        result = await fax_dao.claim_from_received(
            fax_id=999999, new_status=FaxStatus.PROCESSING
        )
        assert result is None

    @pytest.mark.asyncio
    async def test_reclaim_for_retry_succeeds_when_unresolved(
        self, fax_dao, db_session
    ):
        """Test that an UNRESOLVED fax can be reclaimed back to RECEIVED."""
        fax = await fax_dao.create(
            provider_message_id='rc-reclaim-1', status=FaxStatus.UNRESOLVED
        )
        await db_session.commit()

        reclaimed = await fax_dao.reclaim_for_retry(fax_id=fax.id)
        await db_session.commit()

        assert reclaimed is not None
        assert reclaimed.status == FaxStatus.RECEIVED

    @pytest.mark.asyncio
    async def test_reclaim_for_retry_fails_when_not_unresolved(
        self, fax_dao, db_session
    ):
        """Test that reclaiming a fax not at UNRESOLVED is a no-op.

        Simulates two concurrent retry clicks for the same fax_id: once
        the first caller's reclaim has moved the fax off UNRESOLVED, a
        second caller trying to reclaim it must get None back, not a
        second successful transition.
        """
        fax = await fax_dao.create(
            provider_message_id='rc-reclaim-2', status=FaxStatus.UNRESOLVED
        )
        await db_session.commit()

        first = await fax_dao.reclaim_for_retry(fax_id=fax.id)
        await db_session.commit()
        assert first is not None

        second = await fax_dao.reclaim_for_retry(fax_id=fax.id)
        await db_session.commit()

        assert second is None
        unchanged = await fax_dao.get_by_id(fax.id)
        assert unchanged.status == FaxStatus.RECEIVED

    @pytest.mark.asyncio
    async def test_reclaim_for_retry_not_found(self, fax_dao):
        """Test that reclaiming a nonexistent fax returns None."""
        result = await fax_dao.reclaim_for_retry(fax_id=999999)
        assert result is None
