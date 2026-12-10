"""Thin client for the RingCentral fax REST API.

Covers inbound fax intake (fetching a message's metadata and downloading
its document attachment) and outbound sending.

Field names for message-store responses are based on RingCentral's
published API documentation; they should be verified against a live
sandbox response the first time this runs against a real account, since
RingCentral does not publish a formal JSON schema for this endpoint.
"""

import json
import logging
import time
from typing import Any

import httpx

from config.settings import Settings
from exceptions import FaxProviderException

logger = logging.getLogger(__name__)

TOKEN_EXPIRY_SAFETY_MARGIN_SECONDS = 60
SUBSCRIPTION_EXPIRES_IN_SECONDS = 7_776_000  # 90 days


def _error_detail(exc: httpx.HTTPError) -> str:
    """Extract the response body from an HTTP error, if there is one.

    httpx.HTTPStatusError carries the actual response, which for a
    RingCentral 4xx/5xx is almost always a JSON body naming the real
    errorCode/message - the generic "400 Bad Request" text alone isn't
    enough to tell e.g. a malformed number from a disabled feature from
    an unverified account. Other httpx.HTTPError subtypes (connection
    failures, timeouts) carry no response at all.

    Args:
        exc: The httpx error raised by the failed request.

    Returns:
        str: The response body text, or an empty string if there is none.

    """
    response = getattr(exc, 'response', None)
    return response.text if response is not None else ''


class RingCentralClient:
    """Client for RingCentral's fax-related REST API endpoints."""

    def __init__(
        self,
        *,
        settings: Settings | None = None,
        http_client: httpx.AsyncClient | None = None,
    ) -> None:
        """Initialize RingCentralClient.

        Args:
            settings: Application settings. If None, loads from Settings.
            http_client: Optional httpx.AsyncClient to use (for testing).

        """
        self._settings = (settings or Settings.load()).ringcentral_settings
        self._http_client = http_client or httpx.AsyncClient(
            base_url=self._settings.SERVER_URL,
            timeout=30.0,
        )
        self._access_token: str | None = None
        self._token_expires_at: float = 0.0

    async def _get_access_token(self) -> str:
        """Get a valid access token, refreshing it if expired.

        Uses RingCentral's JWT bearer grant, intended for server-to-server
        authentication with no interactive login.

        Returns:
            str: Valid bearer access token.

        Raises:
            FaxProviderException: If the token request fails.

        """
        now = time.monotonic()
        if self._access_token and now < self._token_expires_at:
            return self._access_token

        try:
            response = await self._http_client.post(
                '/restapi/oauth/token',
                auth=(
                    self._settings.CLIENT_ID,
                    self._settings.CLIENT_SECRET,
                ),
                headers={
                    'Content-Type': 'application/x-www-form-urlencoded',
                },
                data={
                    'grant_type': (
                        'urn:ietf:params:oauth:grant-type:jwt-bearer'
                    ),
                    'assertion': self._settings.JWT,
                },
            )
            response.raise_for_status()
        except httpx.HTTPError as exc:
            detail = _error_detail(exc)
            logger.exception('RingCentral token request failed: %s', detail)
            raise FaxProviderException(  # noqa: TRY003
                f'Failed to authenticate with RingCentral: {exc} ({detail})'
            ) from exc

        payload = response.json()
        self._access_token = payload['access_token']
        expires_in = payload.get('expires_in', 3600)
        self._token_expires_at = (
            now + expires_in - TOKEN_EXPIRY_SAFETY_MARGIN_SECONDS
        )
        return self._access_token

    async def _authenticated_get(self, url: str) -> httpx.Response:
        """Make an authenticated GET request to the RingCentral API.

        Args:
            url: Path or full URL to request.

        Returns:
            httpx.Response: The response object.

        Raises:
            FaxProviderException: If the request fails.

        """
        token = await self._get_access_token()
        try:
            response = await self._http_client.get(
                url,
                headers={'Authorization': f'Bearer {token}'},
            )
            response.raise_for_status()
        except httpx.HTTPError as exc:
            detail = _error_detail(exc)
            logger.exception(
                'RingCentral API request failed: %s (%s)', url, detail
            )
            raise FaxProviderException(  # noqa: TRY003
                f'RingCentral API request failed: {exc} ({detail})'
            ) from exc
        return response

    async def get_message(self, message_id: str) -> dict[str, Any]:
        """Get message-store metadata for a fax message.

        Args:
            message_id: RingCentral message ID.

        Returns:
            dict: Message metadata, including its list of attachments.

        """
        response = await self._authenticated_get(
            '/restapi/v1.0/account/~/extension/~/message-store/'
            f'{message_id}',
        )
        result: dict[str, Any] = response.json()
        return result

    async def list_inbound_fax_messages(
        self,
        *,
        limit: int = 20,
    ) -> list[dict[str, Any]]:
        """List recent inbound fax messages, newest first.

        Diagnostic/recovery tool: lets a fax already sitting in
        RingCentral's own message store be found and processed
        directly, bypassing the webhook entirely - useful when a
        webhook notification was missed or not recognized as a new fax
        (e.g. an unexpected payload shape), since the fax itself is
        still safely held by RingCentral regardless.

        Args:
            limit: Maximum number of messages to return.

        Returns:
            list[dict]: Message-store records, each as returned by
                RingCentral (same shape as get_message()'s result).

        """
        response = await self._authenticated_get(
            '/restapi/v1.0/account/~/extension/~/message-store'
            f'?messageType=Fax&direction=Inbound&perPage={limit}',
        )
        result: dict[str, Any] = response.json()
        records: list[dict[str, Any]] = result.get('records', [])
        return records

    @staticmethod
    def get_document_attachment(
        message: dict[str, Any],
    ) -> dict[str, Any] | None:
        """Pick the fax document attachment out of a message's attachments.

        A fax message typically has one attachment that is the actual
        document (PDF or TIFF) and may have other, non-document
        attachments (e.g. a text summary). Prefers PDF, then any image,
        falling back to the first attachment if content types are
        unrecognized.

        Args:
            message: Message metadata as returned by get_message().

        Returns:
            dict | None: The chosen attachment's metadata, or None if the
                message has no attachments.

        """
        attachments: list[dict[str, Any]] = message.get('attachments', [])
        if not attachments:
            return None

        for attachment in attachments:
            content_type = attachment.get('contentType', '')
            if content_type == 'application/pdf':
                return attachment
        for attachment in attachments:
            content_type = attachment.get('contentType', '')
            if content_type.startswith('image/'):
                return attachment
        return attachments[0]

    async def download_attachment(
        self,
        *,
        message_id: str,
        attachment_id: str,
    ) -> tuple[bytes, str]:
        """Download a message attachment's raw content.

        Args:
            message_id: RingCentral message ID.
            attachment_id: ID of the attachment to download.

        Returns:
            Tuple of (content bytes, content type).

        """
        response = await self._authenticated_get(
            '/restapi/v1.0/account/~/extension/~/message-store/'
            f'{message_id}/content/{attachment_id}',
        )
        raw_content_type = response.headers.get(
            'content-type', 'application/octet-stream'
        )
        # Content-Type headers can legitimately carry parameters (e.g.
        # 'image/tiff; charset=binary'), which this value is later
        # compared against exactly (is_supported_content_type(),
        # DocumentProcessor.process_document()) - strip them here, at
        # the one place this raw header first enters the system, so
        # every downstream comparison gets a clean MIME type regardless
        # of what RingCentral's response actually included.
        content_type = raw_content_type.split(';', 1)[0].strip().lower()
        return response.content, content_type

    async def send_fax(
        self,
        *,
        to_number: str,
        attachments: list[tuple[str, bytes, str]],
        cover_page_text: str | None = None,
    ) -> dict[str, Any]:
        """Send an outbound fax with one or more attachments.

        RingCentral accepts multiple document formats (PDF, DOC, TIFF,
        etc.) as attachments and converts/renders them into fax pages
        server-side, so callers do not need to pre-convert non-PDF
        documents - each attachment is just passed through as-is.

        Args:
            to_number: Destination fax number (E.164 format recommended).
            attachments: List of (filename, content, content_type) tuples.
                At least one attachment is required.
            cover_page_text: Optional cover page text.

        Returns:
            dict: The created fax message resource (includes its id and
                initial messageStatus, typically "Queued").

        Raises:
            FaxProviderException: If the send request fails.

        """
        token = await self._get_access_token()

        files: list[tuple[str, tuple[str | None, bytes | str, str]]] = [
            (
                'to',
                (None, json.dumps({'phoneNumber': to_number}), 'text/json'),
            ),
        ]
        for filename, content, content_type in attachments:
            files.append(('attachment', (filename, content, content_type)))
        if cover_page_text:
            files.append(
                ('coverPageText', (None, cover_page_text, 'text/plain'))
            )

        try:
            response = await self._http_client.post(
                '/restapi/v1.0/account/~/extension/~/fax',
                headers={'Authorization': f'Bearer {token}'},
                files=files,
            )
            response.raise_for_status()
        except httpx.HTTPError as exc:
            detail = _error_detail(exc)
            logger.exception(
                'RingCentral outbound fax send failed: %s', detail
            )
            raise FaxProviderException(  # noqa: TRY003
                f'Failed to send fax via RingCentral: {exc} ({detail})'
            ) from exc

        result: dict[str, Any] = response.json()
        return result

    async def create_subscription(
        self,
        *,
        webhook_url: str,
        event_filters: list[str] | None = None,
        expires_in: int = SUBSCRIPTION_EXPIRES_IN_SECONDS,
    ) -> dict[str, Any]:
        """Register a webhook subscription for inbound fax notifications.

        One-time (or renewal) setup call - there is no UI for this on
        RingCentral's side, only this API. RingCentral sends a
        validation request to webhook_url as part of creating the
        subscription, which the receiving endpoint must answer by
        echoing back the Validation-Token header (see fax_webhook in
        endpoints/fax.py).

        Args:
            webhook_url: Full URL (including the shared-secret query
                parameter) RingCentral should POST fax notifications to.
            event_filters: RingCentral event filter paths to subscribe
                to. Defaults to inbound fax notifications only.
            expires_in: Subscription lifetime in seconds. RingCentral
                documents a 7-day/90-day cap depending on delivery
                mode for some resources, but allows much longer for
                WebHook delivery specifically; the default here is the
                safely-documented 90-day figure. The subscription must
                be renewed (call this again, or RingCentral's renew
                endpoint) before it expires, or notifications silently
                stop.

        Returns:
            dict: The created subscription resource (includes its id,
                status, and expirationTime).

        Raises:
            FaxProviderException: If the request fails.

        """
        token = await self._get_access_token()
        payload = {
            'eventFilters': event_filters
            or [
                '/restapi/v1.0/account/~/extension/~/fax?direction=Inbound',
            ],
            'deliveryMode': {
                'transportType': 'WebHook',
                'address': webhook_url,
            },
            'expiresIn': expires_in,
        }
        try:
            response = await self._http_client.post(
                '/restapi/v1.0/subscription',
                headers={'Authorization': f'Bearer {token}'},
                json=payload,
            )
            response.raise_for_status()
        except httpx.HTTPError as exc:
            detail = _error_detail(exc)
            logger.exception(
                'Failed to create RingCentral subscription: %s', detail
            )
            raise FaxProviderException(  # noqa: TRY003
                f'Failed to create RingCentral subscription: {exc} ({detail})'
            ) from exc

        result: dict[str, Any] = response.json()
        return result

    async def aclose(self) -> None:
        """Close the underlying HTTP client."""
        await self._http_client.aclose()
