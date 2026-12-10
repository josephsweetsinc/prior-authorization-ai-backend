"""Tests for RingCentralClient."""

import httpx
import pytest

from exceptions import FaxProviderException
from services.fax.ringcentral_client import RingCentralClient


def _make_client(handler) -> RingCentralClient:
    """Build a RingCentralClient backed by a mock httpx transport."""
    http_client = httpx.AsyncClient(
        base_url='https://fake.ringcentral.test',
        transport=httpx.MockTransport(handler),
    )
    return RingCentralClient(http_client=http_client)


def _token_response(_request: httpx.Request) -> httpx.Response:
    return httpx.Response(
        200, json={'access_token': 'fake-token', 'expires_in': 3600}
    )


class TestSendFax:
    """Test suite for RingCentralClient.send_fax()."""

    @pytest.mark.asyncio
    async def test_send_fax_success_builds_multipart_request(self):
        """Test that send_fax posts the expected multipart parts."""
        captured: dict[str, httpx.Request] = {}

        def handler(request: httpx.Request) -> httpx.Response:
            if request.url.path == '/restapi/oauth/token':
                return _token_response(request)
            captured['fax_request'] = request
            return httpx.Response(
                200,
                json={'id': 'msg-out-1', 'messageStatus': 'Queued'},
            )

        client = _make_client(handler)

        result = await client.send_fax(
            to_number='+15559990000',
            attachments=[('doc.pdf', b'%PDF-fake', 'application/pdf')],
            cover_page_text='Cover text',
        )

        assert result == {'id': 'msg-out-1', 'messageStatus': 'Queued'}
        fax_request = captured['fax_request']
        assert fax_request.method == 'POST'
        assert fax_request.url.path == (
            '/restapi/v1.0/account/~/extension/~/fax'
        )
        assert fax_request.headers['Authorization'] == 'Bearer fake-token'
        body = fax_request.content.decode('utf-8', errors='ignore')
        assert 'doc.pdf' in body
        assert 'Cover text' in body
        assert '"phoneNumber": "+15559990000"' in body

        await client.aclose()

    @pytest.mark.asyncio
    async def test_send_fax_without_cover_page_omits_part(self):
        """Test that omitting cover_page_text omits that multipart part."""
        captured: dict[str, httpx.Request] = {}

        def handler(request: httpx.Request) -> httpx.Response:
            if request.url.path == '/restapi/oauth/token':
                return _token_response(request)
            captured['fax_request'] = request
            return httpx.Response(
                200, json={'id': 'msg-out-2', 'messageStatus': 'Queued'}
            )

        client = _make_client(handler)

        await client.send_fax(
            to_number='+15559990000',
            attachments=[('doc.pdf', b'%PDF-fake', 'application/pdf')],
        )

        body = captured['fax_request'].content.decode(
            'utf-8', errors='ignore'
        )
        assert 'coverPageText' not in body

        await client.aclose()

    @pytest.mark.asyncio
    async def test_send_fax_raises_on_http_error(self):
        """Test that a failed send raises FaxProviderException."""

        def handler(request: httpx.Request) -> httpx.Response:
            if request.url.path == '/restapi/oauth/token':
                return _token_response(request)
            return httpx.Response(500, json={'error': 'boom'})

        client = _make_client(handler)

        with pytest.raises(FaxProviderException):
            await client.send_fax(
                to_number='+15559990000',
                attachments=[('doc.pdf', b'%PDF-fake', 'application/pdf')],
            )

        await client.aclose()


class TestCreateSubscription:
    """Test suite for RingCentralClient.create_subscription()."""

    @pytest.mark.asyncio
    async def test_create_subscription_success(self):
        """Test that it posts the expected webhook subscription body."""
        captured: dict[str, httpx.Request] = {}

        def handler(request: httpx.Request) -> httpx.Response:
            if request.url.path == '/restapi/oauth/token':
                return _token_response(request)
            captured['subscription_request'] = request
            return httpx.Response(
                200,
                json={
                    'id': 'sub-1',
                    'status': 'Active',
                    'expirationTime': '2027-01-01T00:00:00.000Z',
                },
            )

        client = _make_client(handler)

        result = await client.create_subscription(
            webhook_url='https://dev-api.infopaai.com/api/v1/fax/webhook'
            '?token=shh',
        )

        assert result == {
            'id': 'sub-1',
            'status': 'Active',
            'expirationTime': '2027-01-01T00:00:00.000Z',
        }
        request = captured['subscription_request']
        assert request.url.path == '/restapi/v1.0/subscription'
        body = request.content.decode('utf-8')
        assert (
            '/restapi/v1.0/account/~/extension/~/fax?direction=Inbound'
            in body
        )
        assert 'WebHook' in body
        assert (
            'https://dev-api.infopaai.com/api/v1/fax/webhook?token=shh'
            in body
        )

        await client.aclose()

    @pytest.mark.asyncio
    async def test_create_subscription_raises_on_http_error(self):
        """Test that a failed subscription request raises."""

        def handler(request: httpx.Request) -> httpx.Response:
            if request.url.path == '/restapi/oauth/token':
                return _token_response(request)
            return httpx.Response(400, json={'error': 'bad request'})

        client = _make_client(handler)

        with pytest.raises(FaxProviderException):
            await client.create_subscription(
                webhook_url='https://dev-api.infopaai.com/api/v1/fax/webhook',
            )

        await client.aclose()


class TestListInboundFaxMessages:
    """Test suite for RingCentralClient.list_inbound_fax_messages()."""

    @pytest.mark.asyncio
    async def test_returns_records_from_response(self):
        """Test that records are returned and the request is well-formed."""
        captured: dict[str, httpx.Request] = {}

        def handler(request: httpx.Request) -> httpx.Response:
            if request.url.path == '/restapi/oauth/token':
                return _token_response(request)
            captured['list_request'] = request
            return httpx.Response(
                200,
                json={'records': [{'id': '1'}, {'id': '2'}]},
            )

        client = _make_client(handler)

        result = await client.list_inbound_fax_messages()

        assert result == [{'id': '1'}, {'id': '2'}]
        request = captured['list_request']
        assert (
            request.url.path
            == '/restapi/v1.0/account/~/extension/~/message-store'
        )
        assert request.url.params['messageType'] == 'Fax'
        assert request.url.params['direction'] == 'Inbound'

        await client.aclose()

    @pytest.mark.asyncio
    async def test_returns_empty_list_when_no_records_key(self):
        """Test that a response with no records key yields an empty list."""

        def handler(request: httpx.Request) -> httpx.Response:
            if request.url.path == '/restapi/oauth/token':
                return _token_response(request)
            return httpx.Response(200, json={})

        client = _make_client(handler)

        result = await client.list_inbound_fax_messages()

        assert result == []

        await client.aclose()


class TestDownloadAttachment:
    """Test suite for RingCentralClient.download_attachment()."""

    @pytest.mark.asyncio
    async def test_strips_parameters_from_content_type(self):
        """Test that a parameterized Content-Type header is normalized.

        A response like 'image/tiff; charset=binary' must come back
        as the bare 'image/tiff' - every downstream consumer
        (DocumentProcessor.is_supported_content_type,
        process_document) compares this value with an exact match.
        """  # noqa: D205
        def handler(request: httpx.Request) -> httpx.Response:
            if request.url.path == '/restapi/oauth/token':
                return _token_response(request)
            return httpx.Response(
                200,
                content=b'fake-tiff-bytes',
                headers={'content-type': 'image/tiff; charset=binary'},
            )

        client = _make_client(handler)

        content, content_type = await client.download_attachment(
            message_id='msg-1', attachment_id='att-1'
        )

        assert content == b'fake-tiff-bytes'
        assert content_type == 'image/tiff'

        await client.aclose()

    @pytest.mark.asyncio
    async def test_lowercases_content_type(self):
        """Test that an unusually-cased Content-Type header is normalized."""
        def handler(request: httpx.Request) -> httpx.Response:
            if request.url.path == '/restapi/oauth/token':
                return _token_response(request)
            return httpx.Response(
                200,
                content=b'fake-pdf-bytes',
                headers={'content-type': 'Application/PDF'},
            )

        client = _make_client(handler)

        _, content_type = await client.download_attachment(
            message_id='msg-1', attachment_id='att-1'
        )

        assert content_type == 'application/pdf'

        await client.aclose()
