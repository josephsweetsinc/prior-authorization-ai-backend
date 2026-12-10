"""Tests for DocumentProcessor."""

import io

import pytest
from PIL import Image

from services.ai.document_processor import (
    IMAGE_CONTENT_TYPES,
    DocumentProcessor,
    SupportedContentType,
)


def _build_tiff_bytes(num_frames: int) -> bytes:
    """Build an in-memory TIFF with the given number of frames/pages."""
    frames = [
        Image.new('RGB', (10, 10), color=(i * 10, 0, 0))
        for i in range(num_frames)
    ]
    buffer = io.BytesIO()
    frames[0].save(
        buffer,
        format='TIFF',
        save_all=True,
        append_images=frames[1:],
    )
    return buffer.getvalue()


class TestTiffSupport:
    """Test suite for TIFF handling in DocumentProcessor."""

    def test_tiff_is_a_supported_content_type(self):
        assert DocumentProcessor.is_supported_content_type('image/tiff')

    def test_tiff_is_in_image_content_types(self):
        """Regression test: TIFF was previously in SupportedContentType
        (so is_supported_content_type() returned True) but missing
        from IMAGE_CONTENT_TYPES, so process_document() fell through
        to its 'unsupported content type' branch for every TIFF -
        which is exactly what RingCentral sends inbound faxes as
        whenever the attachment isn't a PDF.
        """  # noqa: D205
        assert SupportedContentType.TIFF in IMAGE_CONTENT_TYPES

    @pytest.mark.asyncio
    async def test_process_document_single_page_tiff(self):
        processor = DocumentProcessor()
        tiff_bytes = _build_tiff_bytes(num_frames=1)

        result = await processor.process_document(tiff_bytes, 'image/tiff')

        assert len(result) == 1
        b64_data, media_type = result[0]
        assert media_type == 'image/jpeg'
        assert b64_data

    @pytest.mark.asyncio
    async def test_process_document_multi_page_tiff(self):
        """Test that every page of a multi-page fax TIFF is processed,
        not just the first.
        """  # noqa: D205
        processor = DocumentProcessor()
        tiff_bytes = _build_tiff_bytes(num_frames=3)

        result = await processor.process_document(tiff_bytes, 'image/tiff')

        assert len(result) == 3
        assert all(media_type == 'image/jpeg' for _, media_type in result)

    @pytest.mark.asyncio
    async def test_process_document_tiff_capped_at_max_pages(self):
        """Test that an unusually large multi-page TIFF is capped the
        same way an oversized PDF already is, instead of sending an
        unbounded number of images to the AI extractor.
        """  # noqa: D205
        processor = DocumentProcessor(max_pages=2)
        tiff_bytes = _build_tiff_bytes(num_frames=5)

        result = await processor.process_document(tiff_bytes, 'image/tiff')

        assert len(result) == 2
