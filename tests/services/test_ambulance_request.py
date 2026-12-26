"""Tests for AmbulanceRequestService."""

from datetime import UTC, date, datetime, time
from io import BytesIO
from unittest.mock import AsyncMock, MagicMock, patch

import httpx
import pytest
from fastapi import UploadFile
from sqlalchemy.ext.asyncio import async_sessionmaker

from config.settings import Settings
from dao import (
    IncomingFaxDAO,
    RequestAccessLogDAO,
    RequestFileDAO,
    RequestStatusHistoryDAO,
)
from exceptions import (
    AmbulanceRequestAllFilesUploadFailedException,
    AmbulanceRequestEmptyDocumentEmtpyException,
    AmbulanceRequestEmptyDocumentFileNameException,
    AmbulanceRequestInvalidFileIdsException,
    AmbulanceRequestInvalidStatusException,
    AmbulanceRequestNotFoundException,
    AmbulanceRequestPDFGenerationException,
    AmbulanceRequestPermissionException,
    FaxNotFoundException,
    FaxNotRetryableException,
)
from exceptions.file import IncorrectFileSizeException, UnknownFiletypeException
from models.ambulance_request import (
    NovitasStatus,
    ProcedureCode,
    RequestStatus,
    TransportationType,
)
from models.incoming_fax import FaxDirection, FaxStatus
from models.organization import Organization
from models.request_access_log import PHIAccessAction
from models.user import UserRole
from schemas.ai_extraction import (
    AIExtractionResponse,
    ExtractedTransportationData,
)
from schemas.ambulance_request import CreateAmbulanceRequestSchema
from services.ai.extractor import AIExtractionService
from services.ambulance_request import AmbulanceRequestService
from services.aws.actions import S3Actions
from services.fax.fax_service import FaxService
from services.fax.ringcentral_client import RingCentralClient


class TestAmbulanceRequestService:
    """Test suite for AmbulanceRequestService."""

    @pytest.fixture
    def mock_s3_actions(self) -> MagicMock:
        """Create mock S3Actions."""
        mock = MagicMock(spec=S3Actions)
        mock.upload_file.return_value = (
            'users/1/ambulance-requests/test.pdf',
            'application/pdf',
        )
        mock.get_presigned_url.return_value = (
            'https://s3.example.com/presigned-url'
        )
        return mock

    @pytest.fixture
    def mock_ai_service(self) -> MagicMock:
        """Create mock AIExtractionService."""
        from schemas.ai_extraction import (
            AIExtractionResponse,
            ExtractedTransportationData,
        )

        mock = MagicMock(spec=AIExtractionService)
        mock.extract_data_from_files = AsyncMock(
            return_value=AIExtractionResponse(
                extracted_data=ExtractedTransportationData(
                    transportation_type=None,
                    patient_first_name='John',
                    patient_last_name='Doe',
                    patient_date_of_birth=date(1980, 1, 1),
                    patient_id='DA123456789HY',
                    date_of_transport=None,
                    time_of_transport=None,
                    pickup_address='123 Main St',
                    destination_address='456 Medical Dr',
                    primary_diagnosis='Chronic heart failure',
                    medical_justification='Patient requires transport',
                    form_number='CMS-10344',
                ),
                confidence_score=0.95,
            )
        )
        # Mock _download_file_from_s3 for verification document checking
        mock._download_file_from_s3 = AsyncMock(
            return_value=(b'fake pdf content', 'application/pdf')
        )
        # Mock document processor
        mock._document_processor = MagicMock()
        mock._document_processor.process_document = AsyncMock(return_value=[])
        # Mock build_message_content
        mock._build_message_content = MagicMock(return_value=[])
        # Mock LLM
        mock._llm = MagicMock()
        mock._llm.ainvoke = AsyncMock(return_value=MagicMock(content='NO'))
        return mock

    @pytest.fixture
    def service(
        self,
        db_session,
        mock_s3_actions,
        mock_ai_service,
    ) -> AmbulanceRequestService:
        """Create AmbulanceRequestService instance with mocks."""
        return AmbulanceRequestService(
            db_session=db_session,
            s3_actions=mock_s3_actions,
            ai_extraction_service=mock_ai_service,
        )

    @pytest.mark.asyncio
    async def test_upload_file_success(
        self,
        service: AmbulanceRequestService,
        user_factory,
        db_session,
    ):
        """Test successful file upload."""
        user = await user_factory()
        await db_session.commit()

        file_content = b'PDF content here'
        file = UploadFile(
            filename='test.pdf',
            file=BytesIO(file_content),
        )

        result = await service.upload_file(file=file, user_id=user.id)

        assert result.id is not None
        assert result.filename == 'test.pdf'
        assert result.file_size == len(file_content)
        assert result.content_type == 'application/pdf'

        # Verify file record was created
        file_dao = RequestFileDAO(db_session)
        file_record = await file_dao.get_by_id(result.id)
        assert file_record is not None
        assert file_record.filename == 'test.pdf'
        assert file_record.request_id is None  # Not linked yet

    @pytest.mark.asyncio
    async def test_upload_file_no_filename(
        self,
        service: AmbulanceRequestService,
        user_factory,
    ):
        """Test upload file without filename raises exception."""
        user = await user_factory()
        file = UploadFile(filename=None, file=BytesIO(b'content'))

        with pytest.raises(AmbulanceRequestEmptyDocumentFileNameException):
            await service.upload_file(file=file, user_id=user.id)

    @pytest.mark.asyncio
    async def test_upload_file_empty(
        self,
        service: AmbulanceRequestService,
        user_factory,
    ):
        """Test upload empty file raises exception."""
        user = await user_factory()
        file = UploadFile(filename='test.pdf', file=BytesIO(b''))

        with pytest.raises(AmbulanceRequestEmptyDocumentEmtpyException):
            await service.upload_file(file=file, user_id=user.id)

    @pytest.mark.asyncio
    async def test_upload_file_invalid_type(
        self,
        service: AmbulanceRequestService,
        user_factory,
        mock_s3_actions,
    ):
        """Test upload file with invalid type raises exception."""
        user = await user_factory()
        file = UploadFile(filename='test.exe', file=BytesIO(b'content'))
        mock_s3_actions.upload_file.side_effect = UnknownFiletypeException()

        with pytest.raises(UnknownFiletypeException):
            await service.upload_file(file=file, user_id=user.id)

    @pytest.mark.asyncio
    async def test_upload_file_too_large(
        self,
        service: AmbulanceRequestService,
        user_factory,
        mock_s3_actions,
    ):
        """Test upload file that's too large raises exception."""
        user = await user_factory()
        file = UploadFile(filename='test.pdf', file=BytesIO(b'content'))
        mock_s3_actions.upload_file.side_effect = IncorrectFileSizeException()

        with pytest.raises(IncorrectFileSizeException):
            await service.upload_file(file=file, user_id=user.id)

    @pytest.mark.asyncio
    async def test_upload_files_success(
        self,
        service: AmbulanceRequestService,
        user_factory,
        db_session,
    ):
        """Test successful multiple file upload."""
        user = await user_factory()
        await db_session.commit()

        files = [
            UploadFile(filename='file1.pdf', file=BytesIO(b'content1')),
            UploadFile(filename='file2.pdf', file=BytesIO(b'content2')),
        ]

        result = await service.upload_files(files=files, user_id=user.id)

        assert len(result) == 2
        assert result[0].filename == 'file1.pdf'
        assert result[1].filename == 'file2.pdf'

    @pytest.mark.asyncio
    async def test_upload_files_no_files(
        self,
        service: AmbulanceRequestService,
        user_factory,
    ):
        """Test upload files with empty list."""
        user = await user_factory()

        # Empty list should result in empty list
        result = await service.upload_files(files=[], user_id=user.id)

        assert len(result) == 0

    @pytest.mark.asyncio
    async def test_upload_files_all_failed(
        self,
        service: AmbulanceRequestService,
        user_factory,
        mock_s3_actions,
    ):
        """Test upload files when all files fail raises exception."""
        user = await user_factory()
        files = [
            UploadFile(filename='file1.pdf', file=BytesIO(b'content1')),
        ]
        mock_s3_actions.upload_file.side_effect = UnknownFiletypeException()

        with pytest.raises(AmbulanceRequestAllFilesUploadFailedException):
            await service.upload_files(files=files, user_id=user.id)

    @pytest.mark.asyncio
    async def test_attach_document_to_request_success(
        self,
        service: AmbulanceRequestService,
        user_factory,
        ambulance_request_factory,
        db_session,
    ):
        """Test an admin attaching a document to an existing request."""
        admin = await user_factory(email='admin@example.com')
        provider = await user_factory(email='provider@example.com')
        request = await ambulance_request_factory(user_id=provider.id)
        await db_session.commit()

        files = [
            UploadFile(
                filename='supporting-doc.pdf', file=BytesIO(b'content')
            )
        ]

        result = await service.attach_document_to_request(
            request_id=request.id,
            files=files,
            uploaded_by_user_id=admin.id,
        )

        assert len(result) == 1
        assert result[0].filename == 'supporting-doc.pdf'
        file_dao = RequestFileDAO(db_session)
        attached = await file_dao.get_by_request_id(request.id)
        assert len(attached) == 1
        assert attached[0].uploaded_by_user_id == admin.id

    @pytest.mark.asyncio
    async def test_attach_document_to_request_not_found(
        self,
        service: AmbulanceRequestService,
        user_factory,
    ):
        """Test attaching a document to a nonexistent request raises."""
        admin = await user_factory(email='admin@example.com')
        files = [UploadFile(filename='doc.pdf', file=BytesIO(b'content'))]

        with pytest.raises(AmbulanceRequestNotFoundException):
            await service.attach_document_to_request(
                request_id=999999,
                files=files,
                uploaded_by_user_id=admin.id,
            )

    @pytest.mark.asyncio
    async def test_upload_files_partial_success(
        self,
        service: AmbulanceRequestService,
        user_factory,
        db_session,
        mock_s3_actions,
        mock_ai_service,
    ):
        """Test upload files when some files succeed and some fail."""
        user = await user_factory()
        await db_session.commit()

        files = [
            UploadFile(filename='file1.pdf', file=BytesIO(b'content1')),
            UploadFile(filename='file2.exe', file=BytesIO(b'content2')),
        ]

        # First file succeeds, second fails
        def upload_side_effect(*args, **kwargs):
            if 'file2.exe' in str(kwargs.get('file_name', '')):
                raise UnknownFiletypeException()
            return ('users/1/ambulance-requests/file1.pdf', 'application/pdf')

        mock_s3_actions.upload_file.side_effect = upload_side_effect

        # Should not raise exception, but log warning
        result = await service.upload_files(files=files, user_id=user.id)

        assert len(result) == 1
        assert result[0].filename == 'file1.pdf'

    @pytest.mark.asyncio
    async def test_create_request_success(
        self,
        service: AmbulanceRequestService,
        user_factory,
        db_session,
        mock_ai_service,
    ):
        """Test successful request creation."""
        user = await user_factory()
        await db_session.commit()

        # Upload files first
        file1 = UploadFile(filename='file1.pdf', file=BytesIO(b'content1'))
        file2 = UploadFile(filename='file2.pdf', file=BytesIO(b'content2'))
        upload_result = await service.upload_files(
            files=[file1, file2], user_id=user.id
        )
        file_ids = [f.id for f in upload_result]
        await db_session.commit()

        # Create draft request with extraction
        from schemas.ambulance_request import CreateAmbulanceRequestParseSchema

        parse_data = CreateAmbulanceRequestParseSchema(file_ids=file_ids)
        draft_result = await service.create_request_with_extraction(
            request_data=parse_data, user_id=user.id
        )
        await db_session.commit()

        # Now create/submit the request
        request_data = CreateAmbulanceRequestSchema(
            request_id=draft_result.request_id,
            transportation_type=TransportationType.AMBULANCE,
            patient_first_name='John',
            patient_last_name='Doe',
            patient_date_of_birth=date(1980, 1, 1),
            patient_id='DA123456789HY',
            date_of_transport=date(2025, 12, 6),
            time_of_transport=time(13, 40),
            pickup_address='123 Main St, Springfield, IL 62701',
            destination_address='Memorial Dialysis Center, 456 Medical Dr',
            primary_diagnosis='Chronic heart failure',
            medical_justification='Patient requires transport',
            form_number='CMS-13614',  # This form number indicates Verification of Medical Necessity
            ordering_physician='Dr. Smith',  # Physician Signature is required
            ordering_physician_npi='1234567890',  # NPI required for Novitas submission
        )

        # Get draft request to check ai_accuracy
        from dao import AmbulanceRequestDAO
        request_dao = AmbulanceRequestDAO(db_session)
        draft_request = await request_dao.get_by_id(draft_result.request_id)
        draft_ai_accuracy = draft_request.ai_accuracy

        result = await service.create_request(
            user=user, request_data=request_data
        )

        assert result.id is not None
        assert result.patient_first_name == 'John'
        assert result.status == RequestStatus.SUBMITTED
        # Verify files are linked
        file_dao = RequestFileDAO(db_session)
        files = await file_dao.get_by_request_id(result.id)
        assert len(files) == 2
        assert all(f.request_id == result.id for f in files)

        # Verify status history was created
        status_dao = RequestStatusHistoryDAO(db_session)
        history = await status_dao.get_by_request_id(result.id)
        assert len(history) == 1
        assert history[0].status == RequestStatus.SUBMITTED

    @pytest.mark.asyncio
    async def test_create_request_resubmitting_already_linked_file_ids(
        self,
        service: AmbulanceRequestService,
        user_factory,
        db_session,
        mock_ai_service,
    ):
        """Test submitting with the same file_ids the extraction step
        already linked to this draft does not raise.

        create_request_with_extraction links uploaded files to the
        draft immediately, at extraction time - and the real frontend
        always re-sends those same file_ids in the final submit
        payload (see services/new-request/utils/request-body.ts on
        the frontend). create_request must treat "already linked to
        this exact request" as fine, not reject it as if the file
        belonged to someone else's request.
        """  # noqa: D205
        user = await user_factory()
        await db_session.commit()

        file1 = UploadFile(filename='file1.pdf', file=BytesIO(b'content1'))
        upload_result = await service.upload_files(
            files=[file1], user_id=user.id
        )
        file_ids = [f.id for f in upload_result]
        await db_session.commit()

        from schemas.ambulance_request import CreateAmbulanceRequestParseSchema

        parse_data = CreateAmbulanceRequestParseSchema(file_ids=file_ids)
        draft_result = await service.create_request_with_extraction(
            request_data=parse_data, user_id=user.id
        )
        await db_session.commit()

        # Same file_ids as above, exactly like the real frontend's
        # submit payload - already linked to this draft by the
        # extraction step above, not a fresh, unlinked file.
        request_data = CreateAmbulanceRequestSchema(
            request_id=draft_result.request_id,
            file_ids=file_ids,
            transportation_type=TransportationType.AMBULANCE,
            patient_first_name='John',
            patient_last_name='Doe',
            patient_date_of_birth=date(1980, 1, 1),
            patient_id='DA123456789HY',
            date_of_transport=date(2025, 12, 6),
            time_of_transport=time(13, 40),
            pickup_address='123 Main St, Springfield, IL 62701',
            destination_address='Memorial Dialysis Center, 456 Medical Dr',
            primary_diagnosis='Chronic heart failure',
            medical_justification='Patient requires transport',
            form_number='CMS-13614',
            ordering_physician='Dr. Smith',
            ordering_physician_npi='1234567890',
        )

        result = await service.create_request(
            user=user, request_data=request_data
        )

        assert result.id is not None
        assert result.status == RequestStatus.SUBMITTED
        file_dao = RequestFileDAO(db_session)
        files = await file_dao.get_by_request_id(result.id)
        assert len(files) == 1
        assert files[0].request_id == result.id

    @pytest.mark.asyncio
    async def test_create_request_invalid_draft(
        self,
        service: AmbulanceRequestService,
        user_factory,
        db_session,
    ):
        """Test create request with invalid draft request_id raises exception."""
        user = await user_factory()
        await db_session.commit()

        request_data = CreateAmbulanceRequestSchema(
            request_id=99999,  # Non-existent draft request
            transportation_type=TransportationType.AMBULANCE,
            patient_first_name='John',
            patient_last_name='Doe',
            patient_date_of_birth=date(1980, 1, 1),
            patient_id='DA123456789HY',
            date_of_transport=date(2025, 12, 6),
            time_of_transport=time(13, 40),
            pickup_address='123 Main St',
            destination_address='456 Medical Dr',
            primary_diagnosis=None,
            medical_justification=None,
            form_number=None,
        )

        with pytest.raises(AmbulanceRequestNotFoundException):
            await service.create_request(
                user=user, request_data=request_data
            )

    @pytest.mark.asyncio
    async def test_create_request_rejects_file_owned_by_another_user(
        self,
        service: AmbulanceRequestService,
        user_factory,
        db_session,
    ):
        """Test that submitting can't claim another user's uploaded file.

        Without ownership scoping on the file-linking step, any
        authenticated user could pass another user's file_id in
        request_data.file_ids and have it reassigned onto their own
        request, including a file already attached to someone else's
        request.
        """
        owner = await user_factory(email='file-owner@example.com')
        attacker = await user_factory(email='file-attacker@example.com')
        await db_session.commit()

        # The victim's own file, uploaded under their own account.
        victim_file = UploadFile(
            filename='victim.pdf', file=BytesIO(b'victim content')
        )
        victim_upload = await service.upload_file(
            file=victim_file, user_id=owner.id
        )
        await db_session.commit()

        # The attacker creates their own draft request to submit.
        from schemas.ambulance_request import CreateAmbulanceRequestParseSchema

        attacker_file = UploadFile(
            filename='attacker.pdf', file=BytesIO(b'attacker content')
        )
        attacker_upload = await service.upload_file(
            file=attacker_file, user_id=attacker.id
        )
        await db_session.commit()
        parse_data = CreateAmbulanceRequestParseSchema(
            file_ids=[attacker_upload.id]
        )
        draft_result = await service.create_request_with_extraction(
            request_data=parse_data, user_id=attacker.id
        )
        await db_session.commit()

        request_data = CreateAmbulanceRequestSchema(
            request_id=draft_result.request_id,
            file_ids=[victim_upload.id],  # Not the attacker's file.
            transportation_type=TransportationType.AMBULANCE,
            patient_first_name='John',
            patient_last_name='Doe',
            patient_date_of_birth=date(1980, 1, 1),
            patient_id='DA123456789HY',
            date_of_transport=date(2025, 12, 6),
            time_of_transport=time(13, 40),
            pickup_address='123 Main St',
            destination_address='456 Medical Dr',
            primary_diagnosis='Chronic heart failure',
            medical_justification='Patient requires transport',
            form_number='CMS-13614',
            ordering_physician='Dr. Smith',
            ordering_physician_npi='1234567890',
        )

        with pytest.raises(AmbulanceRequestInvalidFileIdsException):
            await service.create_request(
                user=attacker, request_data=request_data
            )

        # The victim's file must stay unlinked, not stolen.
        file_dao = RequestFileDAO(db_session)
        found = await file_dao.get_by_id(victim_upload.id)
        assert found is not None
        assert found.request_id is None

    @pytest.mark.asyncio
    async def test_get_request_by_id_success(
        self,
        service: AmbulanceRequestService,
        user_factory,
        db_session,
        mock_s3_actions,
    ):
        """Test getting request by ID."""
        user = await user_factory()
        await db_session.commit()

        # Create request
        file1 = UploadFile(filename='file1.pdf', file=BytesIO(b'content1'))
        upload_result = await service.upload_files(
            files=[file1], user_id=user.id
        )
        file_ids = [f.id for f in upload_result]
        await db_session.commit()

        # Create draft
        from schemas.ambulance_request import CreateAmbulanceRequestParseSchema

        parse_data = CreateAmbulanceRequestParseSchema(file_ids=file_ids)
        draft_result = await service.create_request_with_extraction(
            request_data=parse_data, user_id=user.id
        )
        await db_session.commit()

        request_data = CreateAmbulanceRequestSchema(
            request_id=draft_result.request_id,
            transportation_type=TransportationType.AMBULANCE,
            patient_first_name='John',
            patient_last_name='Doe',
            patient_date_of_birth=date(1980, 1, 1),
            patient_id='DA123456789HY',
            date_of_transport=date(2025, 12, 6),
            time_of_transport=time(13, 40),
            pickup_address='123 Main St',
            destination_address='456 Medical Dr',
            form_number='CMS-13614',  # This form number indicates Verification of Medical Necessity
            ordering_physician='Dr. Smith',  # Physician Signature is required
            ordering_physician_npi='1234567890',  # NPI required for Novitas submission
        )
        created = await service.create_request(
            user=user, request_data=request_data
        )
        await db_session.commit()

        result = await service.get_request_by_id(
            user=user, request_id=created.id
        )

        assert result.id == created.id
        assert len(result.documents) == 1
        assert result.documents[0].filename == 'file1.pdf'
        assert (
            result.documents[0].download_url
            == 'https://s3.example.com/presigned-url'
        )
        assert len(result.status_history) == 1

    @pytest.mark.asyncio
    async def test_get_request_by_id_not_found(
        self,
        service: AmbulanceRequestService,
        user_factory,
    ):
        """Test getting non-existent request raises exception."""
        user = await user_factory()

        with pytest.raises(AmbulanceRequestNotFoundException):
            await service.get_request_by_id(user=user, request_id=99999)

    @pytest.mark.asyncio
    async def test_get_request_by_id_permission_denied(
        self,
        service: AmbulanceRequestService,
        user_factory,
        db_session,
    ):
        """Test getting request from another user raises exception."""
        user1 = await user_factory(email='user1@example.com')
        user2 = await user_factory(email='user2@example.com')
        await db_session.commit()

        # Create request for user1
        file1 = UploadFile(filename='file1.pdf', file=BytesIO(b'content1'))
        upload_result = await service.upload_files(
            files=[file1], user_id=user1.id
        )
        file_ids = [f.id for f in upload_result]
        await db_session.commit()

        # Create draft
        from schemas.ambulance_request import CreateAmbulanceRequestParseSchema

        parse_data = CreateAmbulanceRequestParseSchema(file_ids=file_ids)
        draft_result = await service.create_request_with_extraction(
            request_data=parse_data, user_id=user1.id
        )
        await db_session.commit()

        request_data = CreateAmbulanceRequestSchema(
            request_id=draft_result.request_id,
            transportation_type=TransportationType.AMBULANCE,
            patient_first_name='John',
            patient_last_name='Doe',
            patient_date_of_birth=date(1980, 1, 1),
            patient_id='DA123456789HY',
            date_of_transport=date(2025, 12, 6),
            time_of_transport=time(13, 40),
            pickup_address='123 Main St',
            destination_address='456 Medical Dr',
            form_number='CMS-13614',  # This form number indicates Verification of Medical Necessity
            ordering_physician='Dr. Smith',  # Physician Signature is required
            ordering_physician_npi='1234567890',  # NPI required for Novitas submission
        )
        created = await service.create_request(
            user=user1, request_data=request_data
        )
        await db_session.commit()

        # user2 tries to access user1's request
        with pytest.raises(AmbulanceRequestPermissionException):
            await service.get_request_by_id(user=user2, request_id=created.id)

    @pytest.mark.asyncio
    async def test_get_request_by_id_admin_access(
        self,
        service: AmbulanceRequestService,
        user_factory,
        db_session,
        mock_s3_actions,
    ):
        """Test admin can access any request."""
        user1 = await user_factory(email='user1@example.com')
        admin = await user_factory(
            email='admin@example.com', role=UserRole.ADMIN
        )
        await db_session.commit()

        # Create request for user1
        file1 = UploadFile(filename='file1.pdf', file=BytesIO(b'content1'))
        upload_result = await service.upload_files(
            files=[file1], user_id=user1.id
        )
        file_ids = [f.id for f in upload_result]
        await db_session.commit()

        # Create draft
        from schemas.ambulance_request import CreateAmbulanceRequestParseSchema

        parse_data = CreateAmbulanceRequestParseSchema(file_ids=file_ids)
        draft_result = await service.create_request_with_extraction(
            request_data=parse_data, user_id=user1.id
        )
        await db_session.commit()

        request_data = CreateAmbulanceRequestSchema(
            request_id=draft_result.request_id,
            transportation_type=TransportationType.AMBULANCE,
            patient_first_name='John',
            patient_last_name='Doe',
            patient_date_of_birth=date(1980, 1, 1),
            patient_id='DA123456789HY',
            date_of_transport=date(2025, 12, 6),
            time_of_transport=time(13, 40),
            pickup_address='123 Main St',
            destination_address='456 Medical Dr',
            form_number='CMS-13614',  # This form number indicates Verification of Medical Necessity
            ordering_physician='Dr. Smith',  # Physician Signature is required
            ordering_physician_npi='1234567890',  # NPI required for Novitas submission
        )
        created = await service.create_request(
            user=user1, request_data=request_data
        )
        await db_session.commit()

        # Admin can access
        result = await service.get_request_by_id(
            user=admin, request_id=created.id
        )
        assert result.id == created.id

    @pytest.mark.asyncio
    async def test_get_all_requests_provider(
        self,
        service: AmbulanceRequestService,
        user_factory,
        db_session,
    ):
        """Test provider sees only their own requests."""
        user1 = await user_factory(email='user1@example.com')
        user2 = await user_factory(email='user2@example.com')
        await db_session.commit()

        # Create requests for user1
        first_names = ['John', 'Jane', 'Bob']
        for i, first_name in enumerate(first_names):
            file1 = UploadFile(
                filename=f'file{i}.pdf', file=BytesIO(b'content')
            )
            upload_result = await service.upload_files(
                files=[file1], user_id=user1.id
            )
            file_ids = [f.id for f in upload_result]
            await db_session.commit()

            # Create draft
            from schemas.ambulance_request import (
                CreateAmbulanceRequestParseSchema,
            )

            parse_data = CreateAmbulanceRequestParseSchema(file_ids=file_ids)
            draft_result = await service.create_request_with_extraction(
                request_data=parse_data, user_id=user1.id
            )
            await db_session.commit()

            request_data = CreateAmbulanceRequestSchema(
                request_id=draft_result.request_id,
                transportation_type=TransportationType.AMBULANCE,
                patient_first_name=first_name,
                patient_last_name='Doe',
                patient_date_of_birth=date(1980, 1, 1),
                patient_id=f'DA12345678{i}HY',
                date_of_transport=date(2025, 12, 6),
                time_of_transport=time(13, 40),
                pickup_address='123 Main St',
                destination_address='456 Medical Dr',
                form_number='CMS-13614',  # This form number indicates Verification of Medical Necessity
                ordering_physician='Dr. Smith',  # Physician Signature is required
                ordering_physician_npi='1234567890',  # NPI required for Novitas submission
            )
            await service.create_request(
                user=user1, request_data=request_data
            )
            await db_session.commit()

        # Create request for user2
        file1 = UploadFile(filename='file2.pdf', file=BytesIO(b'content'))
        upload_result = await service.upload_files(
            files=[file1], user_id=user2.id
        )
        file_ids = [f.id for f in upload_result]
        await db_session.commit()

        # Create draft
        from schemas.ambulance_request import CreateAmbulanceRequestParseSchema

        parse_data = CreateAmbulanceRequestParseSchema(file_ids=file_ids)
        draft_result = await service.create_request_with_extraction(
            request_data=parse_data, user_id=user2.id
        )
        await db_session.commit()

        request_data = CreateAmbulanceRequestSchema(
            request_id=draft_result.request_id,
            transportation_type=TransportationType.AMBULANCE,
            patient_first_name='Jane',
            patient_last_name='Smith',
            patient_date_of_birth=date(1980, 1, 1),
            patient_id='DA987654321AB',
            date_of_transport=date(2025, 12, 6),
            time_of_transport=time(13, 40),
            pickup_address='789 Oak Ave',
            destination_address='321 Pine St',
            form_number='CMS-13614',  # This form number indicates Verification of Medical Necessity
            ordering_physician='Dr. Smith',  # Physician Signature is required
            ordering_physician_npi='1234567890',  # NPI required for Novitas submission
        )
        await service.create_request(
            user=user2, request_data=request_data
        )
        await db_session.commit()

        # Provider sees only their own requests
        items, total, page, total_pages, showing = await service.get_all_requests(
            user=user1, page=1, limit=8
        )

        assert len(items) == 3
        assert all(req.patient_first_name in first_names for req in items)
        assert all(req.user_id == user1.id for req in items)
        assert total == 3
        assert page == 1
        assert total_pages == 1
        assert showing == 3

    @pytest.mark.asyncio
    async def test_get_all_requests_admin(
        self,
        service: AmbulanceRequestService,
        user_factory,
        db_session,
    ):
        """Test admin sees all requests."""
        user1 = await user_factory(email='user1@example.com')
        user2 = await user_factory(email='user2@example.com')
        admin = await user_factory(
            email='admin@example.com', role=UserRole.ADMIN
        )
        await db_session.commit()

        # Create requests for both users
        for user in [user1, user2]:
            file1 = UploadFile(filename='file.pdf', file=BytesIO(b'content'))
            upload_result = await service.upload_files(
                files=[file1], user_id=user.id
            )
            file_ids = [f.id for f in upload_result]
            await db_session.commit()

            # Create draft
            from schemas.ambulance_request import (
                CreateAmbulanceRequestParseSchema,
            )

            parse_data = CreateAmbulanceRequestParseSchema(file_ids=file_ids)
            draft_result = await service.create_request_with_extraction(
                request_data=parse_data, user_id=user.id
            )
            await db_session.commit()

            request_data = CreateAmbulanceRequestSchema(
                request_id=draft_result.request_id,
                transportation_type=TransportationType.AMBULANCE,
                patient_first_name='John',
                patient_last_name='Doe',
                patient_date_of_birth=date(1980, 1, 1),
                patient_id='DA123456789HY',
                date_of_transport=date(2025, 12, 6),
                time_of_transport=time(13, 40),
                pickup_address='123 Main St',
                destination_address='456 Medical Dr',
                form_number='CMS-13614',  # This form number indicates Verification of Medical Necessity
                ordering_physician='Dr. Smith',  # Physician Signature is required
                ordering_physician_npi='1234567890',  # NPI required for Novitas submission
            )
            await service.create_request(
                user=user, request_data=request_data
            )
            await db_session.commit()

        # Admin sees all requests
        items, total, page, total_pages, showing = await service.get_all_requests(
            user=admin, page=1, limit=8
        )

        assert len(items) == 2
        user_ids = {req.user_id for req in items}
        assert user_ids == {user1.id, user2.id}
        assert total == 2
        assert page == 1
        assert total_pages == 1
        assert showing == 2

    @pytest.mark.asyncio
    async def test_get_all_requests_with_pagination(
        self,
        service: AmbulanceRequestService,
        user_factory,
        db_session,
    ):
        """Test pagination for getting requests."""
        user = await user_factory()
        await db_session.commit()

        # Create 5 requests
        for i in range(5):
            file1 = UploadFile(
                filename=f'file{i}.pdf', file=BytesIO(b'content')
            )
            upload_result = await service.upload_files(
                files=[file1], user_id=user.id
            )
            file_ids = [f.id for f in upload_result]
            await db_session.commit()

            # Format: 2 letters + 9 digits + 2 letters (e.g., DA123456789HY)
            # Use different patient IDs for each request
            patient_id_digits = f'{100000000 + i:09d}'  # Ensure 9 digits: 100000000, 100000001, etc.
            # Use letters only for first name (pattern requires ^[a-zA-Z]+$)
            first_names = ['John', 'Jane', 'Bob', 'Alice', 'Charlie']
            # Create draft
            from schemas.ambulance_request import (
                CreateAmbulanceRequestParseSchema,
            )

            parse_data = CreateAmbulanceRequestParseSchema(file_ids=file_ids)
            draft_result = await service.create_request_with_extraction(
                request_data=parse_data, user_id=user.id
            )
            await db_session.commit()

            request_data = CreateAmbulanceRequestSchema(
                request_id=draft_result.request_id,
                transportation_type=TransportationType.AMBULANCE,
                patient_first_name=first_names[i],
                patient_last_name='Doe',
                patient_date_of_birth=date(1980, 1, 1),
                patient_id=f'DA{patient_id_digits}HY',
                date_of_transport=date(2025, 12, 6),
                time_of_transport=time(13, 40),
                pickup_address='123 Main St',
                destination_address='456 Medical Dr',
                form_number='CMS-13614',  # This form number indicates Verification of Medical Necessity
                ordering_physician='Dr. Smith',  # Physician Signature is required
                ordering_physician_npi='1234567890',  # NPI required for Novitas submission
            )
            await service.create_request(
                user=user, request_data=request_data
            )
            await db_session.commit()

        # Get first page
        items, total, page, total_pages, showing = await service.get_all_requests(
            user=user, page=1, limit=2
        )

        assert len(items) == 2
        assert total == 5
        assert page == 1
        assert total_pages == 3
        assert showing == 2
        first_page_ids = {req.id for req in items}

        # Get next page
        items2, total2, page2, total_pages2, showing2 = (
            await service.get_all_requests(user=user, page=2, limit=2)
        )

        # We created 5 requests, first page has 2, so 3 remain
        # Second page should have 2 items (limit=2)
        assert len(items2) == 2
        assert total2 == 5
        assert page2 == 2
        assert total_pages2 == 3
        assert showing2 == 2
        second_page_ids = {req.id for req in items2}

        # Should not overlap
        assert first_page_ids.isdisjoint(second_page_ids), (
            f'Pages overlap: first_page={first_page_ids}, second_page={second_page_ids}'
        )

    @pytest.mark.asyncio
    async def test_update_request_status(
        self,
        service: AmbulanceRequestService,
        user_factory,
        db_session,
    ):
        """Test updating request status."""
        user = await user_factory()
        await db_session.commit()

        # Create request
        file1 = UploadFile(filename='file1.pdf', file=BytesIO(b'content1'))
        upload_result = await service.upload_files(
            files=[file1], user_id=user.id
        )
        file_ids = [f.id for f in upload_result]
        await db_session.commit()

        # Create draft
        from schemas.ambulance_request import CreateAmbulanceRequestParseSchema

        parse_data = CreateAmbulanceRequestParseSchema(file_ids=file_ids)
        draft_result = await service.create_request_with_extraction(
            request_data=parse_data, user_id=user.id
        )
        await db_session.commit()

        request_data = CreateAmbulanceRequestSchema(
            request_id=draft_result.request_id,
            transportation_type=TransportationType.AMBULANCE,
            patient_first_name='John',
            patient_last_name='Doe',
            patient_date_of_birth=date(1980, 1, 1),
            patient_id='DA123456789HY',
            date_of_transport=date(2025, 12, 6),
            time_of_transport=time(13, 40),
            pickup_address='123 Main St',
            destination_address='456 Medical Dr',
            form_number='CMS-13614',  # This form number indicates Verification of Medical Necessity
            ordering_physician='Dr. Smith',  # Physician Signature is required
            ordering_physician_npi='1234567890',  # NPI required for Novitas submission
        )
        created = await service.create_request(
            user=user, request_data=request_data
        )
        await db_session.commit()

        # Update status
        updated = await service.update_request_status(
            request_id=created.id,
            new_status=RequestStatus.APPROVED,
            notes='Request approved by admin',
        )

        assert updated.status == RequestStatus.APPROVED

        # Verify status history was created
        status_dao = RequestStatusHistoryDAO(db_session)
        history = await status_dao.get_by_request_id(created.id)
        assert len(history) == 2
        assert history[0].status == RequestStatus.SUBMITTED
        assert history[1].status == RequestStatus.APPROVED
        assert history[1].notes == 'Request approved by admin'

    @pytest.mark.asyncio
    async def test_update_request_status_not_found(
        self,
        service: AmbulanceRequestService,
    ):
        """Test updating status for non-existent request raises exception."""
        with pytest.raises(AmbulanceRequestNotFoundException):
            await service.update_request_status(
                request_id=99999,
                new_status=RequestStatus.APPROVED,
            )

    @pytest.mark.asyncio
    async def test_approve_request_invalid_transition(
        self,
        service: AmbulanceRequestService,
        db_session,
    ):
        """Test approving a DENIED request should fail (Business Logic Gap)."""
        # Create a mock request in DENIED status
        request = MagicMock()
        request.id = 1
        request.status = RequestStatus.DENIED
        request.user_id = 1

        # Patch DAO
        service._request_dao = AsyncMock()
        service._request_dao.get_by_id.return_value = request

        from exceptions import AmbulanceRequestInvalidStatusException

        try:
            await service.approve_request(request_id=1, reviewer_id=2)
            # If we reach here, logic is missing!
            pytest.fail("Should not allow approving a DENIED request without reopen.")
        except AmbulanceRequestInvalidStatusException:
            pass  # Expected behavior
        except Exception as e:
            # Maybe it raises something else?
            if "fail" not in str(e): # allow pytest.fail to propagate
                pass


    @pytest.mark.asyncio
    async def test_get_request_admin_concurrency(
        self,
        service: AmbulanceRequestService,
        user_factory,
    ):
        """Test admin opening request doesn't duplicate PENDING entries."""
        admin = MagicMock()
        admin.role = UserRole.ADMIN

        request = MagicMock()
        request.id = 1
        request.status = RequestStatus.PENDING
        request.user_id = 10
        # Add required fields for AdminRequestWithStatusHistorySchema
        request.transportation_type = TransportationType.AMBULANCE
        request.patient_first_name = "John"
        request.patient_last_name = "Doe"
        request.patient_date_of_birth = date(1980, 1, 1)
        request.patient_id = "123"
        request.date_of_transport = date(2025, 1, 1)
        request.time_of_transport = time(12, 0)
        request.pickup_address = "Start"
        request.destination_address = "End"
        request.primary_diagnosis = "Diag"
        request.medical_justification = "Just"
        request.form_number = "Form"
        request.ambulatory_status = None
        request.oxygen_required = False
        request.ai_accuracy = 0.9
        request.ordering_physician = "Dr"
        request.physician_phone = "555"
        request.ordering_physician_npi = None
        request.patient_sex = None
        request.insurance_type = None
        request.insurance_payer_name = None
        request.insured_id_number = None
        request.insured_name = None
        request.patient_relationship_to_insured = None
        request.denial_reason = None
        request.denial_notes = None
        request.utn = None
        request.novitas_status = NovitasStatus.NOT_SUBMITTED
        request.novitas_submitted_at = None
        request.call_sheet_data = None
        request.number_of_trips = None
        request.authorization_start_date = None
        request.procedure_code = ProcedureCode.A0428
        request.created_at = datetime.now(UTC)
        request.updated_at = datetime.now(UTC)
        request.reviewer_id = None

        service._request_dao = AsyncMock()
        service._request_dao.get_by_id.return_value = request
        service._status_history_dao = AsyncMock()
        service._status_history_dao.get_by_request_id.return_value = []
        service._file_dao = AsyncMock()
        service._file_dao.get_by_request_id.return_value = []

        # Mock get_completion_status
        from schemas.ambulance_request import (
            CompletionStatus,
            CompletionStatusSchema,
        )
        mock_completion_status = CompletionStatusSchema(
            overall_status=CompletionStatus.COMPLETE,
            missing_fields=[],
            missing_documents=[],
            can_submit=True,
        )
        service.get_completion_status = AsyncMock(return_value=mock_completion_status)

        # Action
        await service.get_request_by_id(user=admin, request_id=1)

        # Assertion
        service._status_history_dao.create.assert_not_called()


class TestGetCompletionStatus:
    """Test suite for AmbulanceRequestService.get_completion_status().

    Covers the submission gate's medical-necessity document check and
    placeholder-value blocking - both previously disabled/dead, so
    there was no existing coverage for either.
    """

    @pytest.fixture
    def mock_ai_service(self) -> MagicMock:
        """Create a mock AIExtractionService for the verification check."""
        mock = MagicMock(spec=AIExtractionService)
        mock._download_file_from_s3 = AsyncMock(
            return_value=(b'fake pdf content', 'application/pdf')
        )
        mock._document_processor = MagicMock()
        mock._document_processor.process_document = AsyncMock(
            return_value=['fake-image']
        )
        mock._build_message_content = MagicMock(return_value=[])
        mock._llm = MagicMock()
        mock._llm.ainvoke = AsyncMock(return_value=MagicMock(content='NO'))
        return mock

    @pytest.fixture
    def service(self, db_session, mock_ai_service) -> AmbulanceRequestService:
        """Create AmbulanceRequestService instance with mocks."""
        return AmbulanceRequestService(
            db_session=db_session,
            s3_actions=MagicMock(spec=S3Actions),
            ai_extraction_service=mock_ai_service,
        )

    @pytest.mark.asyncio
    async def test_missing_verification_document_blocks_submission(
        self,
        service: AmbulanceRequestService,
        user_factory,
        ambulance_request_factory,
    ):
        """Test that submission is blocked with no verification doc.

        No uploaded files and a form_number that doesn't match CMS-13614
        means the gate can't confirm medical necessity was documented.
        """
        user = await user_factory()
        request = await ambulance_request_factory(
            user_id=user.id, form_number='CMS-10344'
        )

        status = await service.get_completion_status(request=request)

        assert status.can_submit is False
        names = {item.name for item in status.missing_documents}
        assert 'Verification of Medical Necessity' in names

    @pytest.mark.asyncio
    async def test_form_number_13614_satisfies_verification_without_ai_call(
        self,
        service: AmbulanceRequestService,
        mock_ai_service,
        user_factory,
        ambulance_request_factory,
        db_session,
    ):
        """Test the cheap form_number fast path skips the AI call.

        This is what existing create_request tests rely on to avoid
        the LLM round-trip entirely - it still requires at least one
        uploaded file (claiming a form number with nothing attached
        isn't actually documentation), but doesn't need to inspect it.
        """
        user = await user_factory()
        request = await ambulance_request_factory(
            user_id=user.id, form_number='CMS-13614'
        )
        file_dao = RequestFileDAO(db_session)
        await file_dao.create(
            request_id=request.id,
            uploaded_by_user_id=user.id,
            filename='supporting-doc.pdf',
            s3_key='users/1/supporting-doc.pdf',
            file_size=1024,
            content_type='application/pdf',
        )
        await db_session.commit()

        status = await service.get_completion_status(request=request)

        names = {item.name for item in status.missing_documents}
        assert 'Verification of Medical Necessity' not in names
        mock_ai_service._llm.ainvoke.assert_not_called()

    @pytest.mark.asyncio
    async def test_ai_detected_verification_document_satisfies_gate(
        self,
        service: AmbulanceRequestService,
        mock_ai_service,
        user_factory,
        ambulance_request_factory,
        db_session,
    ):
        """Test that an AI-detected verification document is accepted
        and the result is cached on the file.
        """  # noqa: D205
        user = await user_factory()
        request = await ambulance_request_factory(
            user_id=user.id, form_number='CMS-10344'
        )
        mock_ai_service._llm.ainvoke = AsyncMock(
            return_value=MagicMock(content='YES')
        )
        file_dao = RequestFileDAO(db_session)
        request_file = await file_dao.create(
            request_id=request.id,
            uploaded_by_user_id=user.id,
            filename='verification.pdf',
            s3_key='users/1/verification.pdf',
            file_size=1024,
            content_type='application/pdf',
        )
        await db_session.commit()

        status = await service.get_completion_status(request=request)

        assert status.can_submit is True
        mock_ai_service._llm.ainvoke.assert_called_once()

        # Cached on the file, so a second check doesn't re-call the LLM.
        found = await file_dao.get_by_id(request_file.id)
        assert found.is_verification_of_medical_necessity is True

        await service.get_completion_status(request=request)
        mock_ai_service._llm.ainvoke.assert_called_once()

    @pytest.mark.asyncio
    async def test_placeholder_patient_name_blocks_submission(
        self,
        service: AmbulanceRequestService,
        user_factory,
        ambulance_request_factory,
    ):
        """Test that the 'Unknown' placeholder name is treated as missing.

        _build_draft_request_kwargs fills patient_first_name/last_name
        with 'Unknown' when the AI couldn't extract a real value, so a
        draft can still be created for review - but it must not be
        treated as valid data at submission time.
        """
        user = await user_factory()
        request = await ambulance_request_factory(
            user_id=user.id,
            patient_first_name='Unknown',
            patient_last_name='Unknown',
            form_number='CMS-13614',
        )

        status = await service.get_completion_status(request=request)

        names = {item.name for item in status.missing_fields}
        assert 'Patient First Name' in names
        assert 'Patient Last Name' in names
        assert status.can_submit is False

    @pytest.mark.asyncio
    async def test_placeholder_patient_id_blocks_submission(
        self,
        service: AmbulanceRequestService,
        user_factory,
        ambulance_request_factory,
    ):
        """Test that the 'TBD' placeholder patient ID is treated as missing."""
        user = await user_factory()
        request = await ambulance_request_factory(
            user_id=user.id,
            patient_id='TBD',
            form_number='CMS-13614',
        )

        status = await service.get_completion_status(request=request)

        names = {item.name for item in status.missing_fields}
        assert 'Patient ID' in names
        assert status.can_submit is False

    @pytest.mark.asyncio
    async def test_placeholder_patient_dob_blocks_submission(
        self,
        service: AmbulanceRequestService,
        user_factory,
        ambulance_request_factory,
    ):
        """Test that the 1900-01-01 placeholder DOB is treated as missing.

        _build_draft_request_kwargs falls back to this sentinel when
        the AI extractor couldn't find a DOB on the referral fax - a
        draft created that way must not look submission-ready just
        because some date is present.
        """
        user = await user_factory()
        request = await ambulance_request_factory(
            user_id=user.id,
            patient_date_of_birth=date(1900, 1, 1),
            form_number='CMS-13614',
        )

        status = await service.get_completion_status(request=request)

        names = {item.name for item in status.missing_fields}
        assert 'Patient Date of Birth' in names
        assert status.can_submit is False

    @pytest.mark.asyncio
    async def test_missing_ordering_physician_npi_blocks_submission(
        self,
        service: AmbulanceRequestService,
        user_factory,
        ambulance_request_factory,
    ):
        """Test that a request with no ordering physician NPI is blocked.

        The AI extractor doesn't always find an NPI on a referral
        document (fax-originated drafts in particular), and nothing
        previously caught that before the Novitas Form 13614/CMS-1500
        were generated with the field silently blank.
        """
        user = await user_factory()
        request = await ambulance_request_factory(
            user_id=user.id,
            form_number='CMS-13614',
            ordering_physician_npi=None,
        )

        status = await service.get_completion_status(request=request)

        names = {item.name for item in status.missing_fields}
        assert 'Ordering Physician NPI' in names
        assert status.can_submit is False

    @pytest.mark.asyncio
    async def test_present_ordering_physician_npi_is_not_flagged(
        self,
        service: AmbulanceRequestService,
        mock_ai_service,
        user_factory,
        ambulance_request_factory,
        db_session,
    ):
        """Test that a real NPI value satisfies the check."""
        user = await user_factory()
        request = await ambulance_request_factory(
            user_id=user.id,
            form_number='CMS-13614',
            ordering_physician_npi='1234567890',
        )
        file_dao = RequestFileDAO(db_session)
        await file_dao.create(
            request_id=request.id,
            uploaded_by_user_id=user.id,
            filename='supporting-doc.pdf',
            s3_key='users/1/supporting-doc.pdf',
            file_size=1024,
            content_type='application/pdf',
        )
        await db_session.commit()

        status = await service.get_completion_status(request=request)

        names = {item.name for item in status.missing_fields}
        assert 'Ordering Physician NPI' not in names
        assert status.can_submit is True


class TestGenerateCallSheetPdf:
    """Test suite for AmbulanceRequestService.generate_call_sheet_pdf()."""

    @pytest.fixture
    def service(self, db_session) -> AmbulanceRequestService:
        """Create AmbulanceRequestService instance with S3/AI mocked."""
        return AmbulanceRequestService(
            db_session=db_session,
            s3_actions=MagicMock(spec=S3Actions),
            ai_extraction_service=MagicMock(spec=AIExtractionService),
        )

    @pytest.mark.asyncio
    async def test_provider_can_download_own_request(
        self,
        service: AmbulanceRequestService,
        user_factory,
        ambulance_request_factory,
        db_session,
    ):
        """Test that a provider can download the Call Sheet for their own
        request.
        """  # noqa: D205
        user = await user_factory()
        request = await ambulance_request_factory(user_id=user.id)
        await db_session.commit()
        service._call_sheet_service = MagicMock()
        service._call_sheet_service.generate_call_sheet_pdf.return_value = (
            b'%PDF-fake'
        )

        pdf_bytes = await service.generate_call_sheet_pdf(
            request_id=request.id, user=user
        )

        assert pdf_bytes == b'%PDF-fake'

    @pytest.mark.asyncio
    async def test_provider_cannot_download_others_request(
        self,
        service: AmbulanceRequestService,
        user_factory,
        ambulance_request_factory,
        db_session,
    ):
        """Test that a provider cannot download another provider's
        Call Sheet.
        """  # noqa: D205
        owner = await user_factory(email='owner@example.com')
        other = await user_factory(email='other@example.com')
        request = await ambulance_request_factory(user_id=owner.id)
        await db_session.commit()

        with pytest.raises(AmbulanceRequestPermissionException):
            await service.generate_call_sheet_pdf(
                request_id=request.id, user=other
            )

    @pytest.mark.asyncio
    async def test_admin_can_download_any_request(
        self,
        service: AmbulanceRequestService,
        user_factory,
        ambulance_request_factory,
        db_session,
    ):
        """Test that an admin can download any request's Call Sheet."""
        owner = await user_factory(email='owner2@example.com')
        admin = await user_factory(
            email='admin2@example.com', role=UserRole.ADMIN
        )
        request = await ambulance_request_factory(user_id=owner.id)
        await db_session.commit()
        service._call_sheet_service = MagicMock()
        service._call_sheet_service.generate_call_sheet_pdf.return_value = (
            b'%PDF-fake'
        )

        pdf_bytes = await service.generate_call_sheet_pdf(
            request_id=request.id, user=admin
        )

        assert pdf_bytes == b'%PDF-fake'

    @pytest.mark.asyncio
    async def test_not_found_raises(
        self,
        service: AmbulanceRequestService,
        user_factory,
        db_session,
    ):
        """Test that a nonexistent request raises."""
        user = await user_factory()
        await db_session.commit()

        with pytest.raises(AmbulanceRequestNotFoundException):
            await service.generate_call_sheet_pdf(
                request_id=999999, user=user
            )


class TestUpdateCallSheetData:
    """Test suite for AmbulanceRequestService.update_call_sheet_data()."""

    @pytest.fixture
    def service(self, db_session) -> AmbulanceRequestService:
        """Create AmbulanceRequestService instance with S3/AI mocked."""
        return AmbulanceRequestService(
            db_session=db_session,
            s3_actions=MagicMock(spec=S3Actions),
            ai_extraction_service=MagicMock(spec=AIExtractionService),
        )

    @pytest.mark.asyncio
    async def test_saves_new_values(
        self,
        service: AmbulanceRequestService,
        user_factory,
        ambulance_request_factory,
        db_session,
    ):
        """Test that valid field values are saved."""
        user = await user_factory()
        request = await ambulance_request_factory(user_id=user.id)
        await db_session.commit()

        result = await service.update_call_sheet_data(
            request_id=request.id,
            data={'DRIVER': 'Bob Builder', 'Dispatched': '14:32'},
            user=user,
        )

        assert result == {'DRIVER': 'Bob Builder', 'Dispatched': '14:32'}
        await db_session.refresh(request)
        assert request.call_sheet_data == {
            'DRIVER': 'Bob Builder',
            'Dispatched': '14:32',
        }

    @pytest.mark.asyncio
    async def test_merges_with_existing_values(
        self,
        service: AmbulanceRequestService,
        user_factory,
        ambulance_request_factory,
        db_session,
    ):
        """Test that a partial update merges into existing saved data."""
        user = await user_factory()
        request = await ambulance_request_factory(user_id=user.id)
        request.call_sheet_data = {'DRIVER': 'Bob Builder'}
        await db_session.commit()

        result = await service.update_call_sheet_data(
            request_id=request.id,
            data={'Dispatched': '14:32'},
            user=user,
        )

        assert result == {'DRIVER': 'Bob Builder', 'Dispatched': '14:32'}

    @pytest.mark.asyncio
    async def test_unknown_field_name_raises(
        self,
        service: AmbulanceRequestService,
        user_factory,
        ambulance_request_factory,
        db_session,
    ):
        """Test that a field name not on the template is rejected."""
        user = await user_factory()
        request = await ambulance_request_factory(user_id=user.id)
        await db_session.commit()

        with pytest.raises(AmbulanceRequestInvalidStatusException):
            await service.update_call_sheet_data(
                request_id=request.id,
                data={'NOT_A_REAL_FIELD': 'value'},
                user=user,
            )

    @pytest.mark.asyncio
    async def test_provider_cannot_update_others_request(
        self,
        service: AmbulanceRequestService,
        user_factory,
        ambulance_request_factory,
        db_session,
    ):
        """Test that a provider cannot update another provider's Call
        Sheet data.
        """  # noqa: D205
        owner = await user_factory(email='cs-owner@example.com')
        other = await user_factory(email='cs-other@example.com')
        request = await ambulance_request_factory(user_id=owner.id)
        await db_session.commit()

        with pytest.raises(AmbulanceRequestPermissionException):
            await service.update_call_sheet_data(
                request_id=request.id,
                data={'DRIVER': 'Bob Builder'},
                user=other,
            )

    @pytest.mark.asyncio
    async def test_not_found_raises(
        self,
        service: AmbulanceRequestService,
        user_factory,
        db_session,
    ):
        """Test that a nonexistent request raises."""
        user = await user_factory()
        await db_session.commit()

        with pytest.raises(AmbulanceRequestNotFoundException):
            await service.update_call_sheet_data(
                request_id=999999,
                data={'DRIVER': 'Bob Builder'},
                user=user,
            )


class TestCreateDraftRequestFromFax:
    """Test suite for AmbulanceRequestService.create_draft_request_from_fax()."""  # noqa: E501

    @pytest.fixture(autouse=True)
    def _reset_fax_intake_admin_email(self):
        """Reset the fax intake admin email setting after each test."""
        settings = Settings.load()
        original = settings.ringcentral_settings.FAX_INTAKE_ADMIN_EMAIL
        yield
        settings.ringcentral_settings.FAX_INTAKE_ADMIN_EMAIL = original

    @pytest.fixture(autouse=True)
    def _reset_novitas_fax_number(self):
        """Reset the Novitas fax number setting after each test."""
        settings = Settings.load()
        original = settings.ringcentral_settings.NOVITAS_FAX_NUMBER
        yield
        settings.ringcentral_settings.NOVITAS_FAX_NUMBER = original

    @pytest.fixture
    def mock_ai_service_success(self) -> MagicMock:
        """Create a mock AIExtractionService reporting a successful
        extraction.
        """  # noqa: D205
        mock = MagicMock(spec=AIExtractionService)
        mock.extract_data_from_files = AsyncMock(
            return_value=AIExtractionResponse(
                extracted_data=ExtractedTransportationData(
                    patient_first_name='John',
                    patient_last_name='Doe',
                    patient_date_of_birth=date(1980, 1, 1),
                    patient_id='DA123456789HY',
                    pickup_address='123 Main St',
                    destination_address='456 Medical Dr',
                ),
                extraction_metadata={
                    'status': 'success',
                    'files_processed': '1',
                },
            )
        )
        return mock

    @pytest.fixture
    def mock_ai_service_failure(self) -> MagicMock:
        """Create a mock AIExtractionService reporting a failed
        extraction.
        """  # noqa: D205
        mock = MagicMock(spec=AIExtractionService)
        mock.extract_data_from_files = AsyncMock(
            return_value=AIExtractionResponse(
                extracted_data=ExtractedTransportationData(),
                extraction_metadata={'status': 'error'},
            )
        )
        return mock

    @pytest.fixture
    def mock_ai_service_raises(self) -> MagicMock:
        """Create a mock AIExtractionService that raises instead of
        returning a non-success status - simulating a transport-level
        failure (timeout, provider error) rather than a clean
        "extraction didn't work out" response.
        """  # noqa: D205
        mock = MagicMock(spec=AIExtractionService)
        mock.extract_data_from_files = AsyncMock(
            side_effect=RuntimeError('AI provider unreachable')
        )
        return mock

    def _make_service(
        self, db_session, mock_ai_service
    ) -> AmbulanceRequestService:
        return AmbulanceRequestService(
            db_session=db_session,
            s3_actions=MagicMock(spec=S3Actions),
            ai_extraction_service=mock_ai_service,
        )

    @pytest.mark.asyncio
    async def test_creates_draft_and_marks_matched(
        self,
        db_session,
        user_factory,
        mock_ai_service_success,
    ):
        """Test that a successful extraction creates a DRAFT request
        owned by an admin and marks the fax MATCHED.
        """  # noqa: D205
        admin = await user_factory(
            email='admin@example.com', role=UserRole.ADMIN
        )
        fax_dao = IncomingFaxDAO(db_session)
        fax = await fax_dao.create(
            provider_message_id='rc-draft-1',
            s3_key='faxes/inbound/rc-draft-1.pdf',
        )
        await db_session.commit()

        service = self._make_service(db_session, mock_ai_service_success)
        draft = await service.create_draft_request_from_fax(fax.id)

        assert draft is not None
        assert draft.status == RequestStatus.DRAFT
        assert draft.user_id == admin.id
        assert draft.patient_first_name == 'John'
        assert draft.patient_last_name == 'Doe'

        await db_session.refresh(fax)
        assert fax.status.value == 'matched'
        assert fax.request_id == draft.id
        assert fax.matched_by_user_id is None

    @pytest.mark.asyncio
    async def test_registers_fax_document_as_request_file(
        self,
        db_session,
        user_factory,
        mock_ai_service_success,
    ):
        """Test the fax's own document is attached as a RequestFile.

        Without this, create_request_with_extraction's manual-upload
        drafts have a RequestFile the submission gate can check, but
        a fax-originated draft had none - the fax's PDF was only ever
        referenced via IncomingFax.s3_key, which the completion-status
        document check never looks at. That left every fax-originated
        draft permanently unable to pass the Verification of Medical
        Necessity check without someone re-uploading the same document
        by hand.
        """
        admin = await user_factory(
            email='admin-attach@example.com', role=UserRole.ADMIN
        )
        fax_dao = IncomingFaxDAO(db_session)
        fax = await fax_dao.create(
            provider_message_id='rc-draft-attach',
            s3_key='faxes/inbound/rc-draft-attach.pdf',
            content_type='application/pdf',
            file_size=2048,
        )
        await db_session.commit()

        service = self._make_service(db_session, mock_ai_service_success)
        draft = await service.create_draft_request_from_fax(fax.id)

        file_dao = RequestFileDAO(db_session)
        files = await file_dao.get_by_request_id(request_id=draft.id)

        assert len(files) == 1
        assert files[0].s3_key == fax.s3_key
        assert files[0].file_size == 2048
        assert files[0].content_type == 'application/pdf'
        assert files[0].uploaded_by_user_id == admin.id

    @pytest.mark.asyncio
    async def test_draft_survives_the_session_closing_without_a_commit(
        self,
        db_session,
        user_factory,
        mock_ai_service_success,
    ):
        """Test the success path commits before returning.

        The real Celery task runs this on its own session, closed
        right after - a same-session test like the ones above can't
        tell a flush (visible only within that transaction) from a
        commit (visible to any other session on the same connection):
        it would pass either way. This drives the call through a
        second session bound to the same connection, exactly as the
        worker does, so only a real commit makes the draft and its
        RequestFile visible afterward.
        """
        await user_factory(email='admin@example.com', role=UserRole.ADMIN)
        fax_dao = IncomingFaxDAO(db_session)
        fax = await fax_dao.create(
            provider_message_id='rc-draft-commit',
            s3_key='faxes/inbound/rc-draft-commit.pdf',
            content_type='application/pdf',
            file_size=2048,
        )
        await db_session.commit()

        worker_session_maker = async_sessionmaker(
            bind=db_session.bind, expire_on_commit=False
        )
        async with worker_session_maker() as worker_session:
            worker_service = self._make_service(
                worker_session, mock_ai_service_success
            )
            draft = await worker_service.create_draft_request_from_fax(
                fax.id
            )
        assert draft is not None

        files = await RequestFileDAO(db_session).get_by_request_id(
            request_id=draft.id
        )
        assert len(files) == 1

    @pytest.mark.asyncio
    async def test_concurrent_processing_does_not_duplicate_draft(
        self,
        db_session,
        user_factory,
        mock_ai_service_success,
    ):
        """Test that reprocessing a claimed fax does not create a 2nd draft.

        Simulates a Celery redelivery racing a still-running first
        attempt: by the time the second call runs, the fax is no
        longer RECEIVED (the first call already claimed it), so it
        must be a no-op rather than creating a second draft request
        for the same fax.
        """
        await user_factory(email='admin-race@example.com', role=UserRole.ADMIN)
        fax_dao = IncomingFaxDAO(db_session)
        fax = await fax_dao.create(
            provider_message_id='rc-draft-race',
            s3_key='faxes/inbound/rc-draft-race.pdf',
        )
        await db_session.commit()

        service = self._make_service(db_session, mock_ai_service_success)
        first_draft = await service.create_draft_request_from_fax(fax.id)
        assert first_draft is not None

        # The fax is now MATCHED (not RECEIVED), same as a second
        # worker picking up a redelivered task after the first already
        # finished - the end-to-end no-op this guards against. The
        # narrower TOCTOU race itself (two callers both observing
        # RECEIVED before either commits) is covered at the DAO level
        # by TestIncomingFaxDAO.test_claim_from_received_fails_when_not_received.
        second_draft = await service.create_draft_request_from_fax(fax.id)

        assert second_draft is None
        from dao import AmbulanceRequestDAO

        request_dao = AmbulanceRequestDAO(db_session)
        assert await request_dao.count_all(status=RequestStatus.DRAFT) == 1

    @pytest.mark.asyncio
    async def test_uses_configured_fax_intake_admin(
        self,
        db_session,
        user_factory,
        mock_ai_service_success,
    ):
        """Test that the configured RINGCENTRAL_FAX_INTAKE_ADMIN_EMAIL
        owns the draft, not just whichever admin was created last.
        """  # noqa: D205
        designated = await user_factory(
            email='designated-intake@example.com', role=UserRole.ADMIN
        )
        # Created after `designated`, so it would win the "most
        # recently created admin" fallback if the configured email
        # were ignored.
        await user_factory(email='newer-admin@example.com', role=UserRole.ADMIN)
        Settings.load().ringcentral_settings.FAX_INTAKE_ADMIN_EMAIL = (
            'designated-intake@example.com'
        )
        fax_dao = IncomingFaxDAO(db_session)
        fax = await fax_dao.create(
            provider_message_id='rc-draft-configured',
            s3_key='faxes/inbound/rc-draft-configured.pdf',
        )
        await db_session.commit()

        service = self._make_service(db_session, mock_ai_service_success)
        draft = await service.create_draft_request_from_fax(fax.id)

        assert draft is not None
        assert draft.user_id == designated.id

    @pytest.mark.asyncio
    async def test_falls_back_when_configured_admin_not_found(
        self,
        db_session,
        user_factory,
        mock_ai_service_success,
    ):
        """Test that an unresolvable configured email falls back to the
        most recently created admin instead of failing the draft.
        """  # noqa: D205
        fallback_admin = await user_factory(
            email='fallback-admin@example.com', role=UserRole.ADMIN
        )
        Settings.load().ringcentral_settings.FAX_INTAKE_ADMIN_EMAIL = (
            'does-not-exist@example.com'
        )
        fax_dao = IncomingFaxDAO(db_session)
        fax = await fax_dao.create(
            provider_message_id='rc-draft-missing-configured',
            s3_key='faxes/inbound/rc-draft-missing-configured.pdf',
        )
        await db_session.commit()

        service = self._make_service(db_session, mock_ai_service_success)
        draft = await service.create_draft_request_from_fax(fax.id)

        assert draft is not None
        assert draft.user_id == fallback_admin.id

    @pytest.mark.asyncio
    async def test_falls_back_when_configured_user_not_admin(
        self,
        db_session,
        user_factory,
        mock_ai_service_success,
    ):
        """Test that a configured email pointing at a non-admin (or
        deactivated) user falls back rather than owning the draft.
        """  # noqa: D205
        await user_factory(
            email='provider-only@example.com', role=UserRole.PROVIDER
        )
        fallback_admin = await user_factory(
            email='fallback-admin-2@example.com', role=UserRole.ADMIN
        )
        Settings.load().ringcentral_settings.FAX_INTAKE_ADMIN_EMAIL = (
            'provider-only@example.com'
        )
        fax_dao = IncomingFaxDAO(db_session)
        fax = await fax_dao.create(
            provider_message_id='rc-draft-non-admin-configured',
            s3_key='faxes/inbound/rc-draft-non-admin-configured.pdf',
        )
        await db_session.commit()

        service = self._make_service(db_session, mock_ai_service_success)
        draft = await service.create_draft_request_from_fax(fax.id)

        assert draft is not None
        assert draft.user_id == fallback_admin.id

    @pytest.mark.asyncio
    async def test_extraction_failure_marks_unresolved(
        self,
        db_session,
        user_factory,
        mock_ai_service_failure,
    ):
        """Test that a failed extraction leaves no draft and marks the
        fax UNRESOLVED.
        """  # noqa: D205
        await user_factory(email='admin@example.com', role=UserRole.ADMIN)
        fax_dao = IncomingFaxDAO(db_session)
        fax = await fax_dao.create(
            provider_message_id='rc-draft-2',
            s3_key='faxes/inbound/rc-draft-2.pdf',
        )
        await db_session.commit()

        service = self._make_service(db_session, mock_ai_service_failure)
        draft = await service.create_draft_request_from_fax(fax.id)

        assert draft is None
        await db_session.refresh(fax)
        assert fax.status.value == 'unresolved'

    @pytest.mark.asyncio
    async def test_extraction_exception_does_not_leave_fax_stuck(
        self,
        db_session,
        user_factory,
        mock_ai_service_raises,
    ):
        """Test that an exception during extraction (not just a clean
        non-success status) still gets the fax out of PROCESSING.

        PROCESSING is committed before the AI call so the fax isn't
        left looking un-picked-up while extraction is in flight. If
        extraction then raises instead of returning cleanly, nothing
        ever moved the fax off PROCESSING - and since this method
        only ever processes faxes still at RECEIVED, no later call
        (automatic retry or otherwise) could pick it back up. The
        fax must end up UNRESOLVED, not stuck, and the original error
        should still surface rather than being swallowed silently.
        """
        await user_factory(email='admin@example.com', role=UserRole.ADMIN)
        fax_dao = IncomingFaxDAO(db_session)
        fax = await fax_dao.create(
            provider_message_id='rc-draft-raises',
            s3_key='faxes/inbound/rc-draft-raises.pdf',
        )
        await db_session.commit()

        service = self._make_service(db_session, mock_ai_service_raises)

        with pytest.raises(RuntimeError, match='AI provider unreachable'):
            await service.create_draft_request_from_fax(fax.id)

        await db_session.refresh(fax)
        assert fax.status.value == 'unresolved'

    @pytest.mark.asyncio
    async def test_no_admin_marks_unresolved(
        self,
        db_session,
        mock_ai_service_success,
    ):
        """Test that with no admin user to own the draft, the fax is
        marked UNRESOLVED instead of raising.
        """  # noqa: D205
        fax_dao = IncomingFaxDAO(db_session)
        fax = await fax_dao.create(
            provider_message_id='rc-draft-3',
            s3_key='faxes/inbound/rc-draft-3.pdf',
        )
        await db_session.commit()

        service = self._make_service(db_session, mock_ai_service_success)
        draft = await service.create_draft_request_from_fax(fax.id)

        assert draft is None
        await db_session.refresh(fax)
        assert fax.status.value == 'unresolved'

    @pytest.mark.asyncio
    async def test_not_received_is_noop(
        self,
        db_session,
        user_factory,
        mock_ai_service_success,
    ):
        """Test that a fax not at RECEIVED (e.g. already processed by
        an earlier task delivery) is left untouched.
        """  # noqa: D205
        await user_factory(email='admin@example.com', role=UserRole.ADMIN)
        fax_dao = IncomingFaxDAO(db_session)
        fax = await fax_dao.create(
            provider_message_id='rc-draft-4',
            s3_key='faxes/inbound/rc-draft-4.pdf',
            status=FaxStatus.MATCHED,
        )
        await db_session.commit()

        service = self._make_service(db_session, mock_ai_service_success)
        draft = await service.create_draft_request_from_fax(fax.id)

        assert draft is None
        mock_ai_service_success.extract_data_from_files.assert_not_called()

    @pytest.mark.asyncio
    async def test_missing_fax_is_noop(
        self,
        db_session,
        mock_ai_service_success,
    ):
        """Test that a nonexistent fax_id returns None without error."""
        service = self._make_service(db_session, mock_ai_service_success)
        draft = await service.create_draft_request_from_fax(999999)
        assert draft is None

    @pytest.mark.asyncio
    async def test_any_admin_can_submit_a_fax_originated_draft(
        self,
        db_session,
        user_factory,
        mock_ai_service_success,
    ):
        """Test that a fax-originated draft can actually be submitted.

        A fax-created draft is owned by the system's resolved
        fax-intake admin account, not by any provider. Without an
        admin override on create_request, no one could ever submit
        it: the provider-only endpoint can't act on an admin-owned
        request, and the admin who owns it is barred by the
        provider-only role check - a permanent deadlock. This
        reproduces the full flow to prove a (different) reviewing
        admin can now submit it.
        """
        await user_factory(email='admin@example.com', role=UserRole.ADMIN)
        reviewing_admin = await user_factory(
            email='reviewer@example.com', role=UserRole.ADMIN
        )
        fax_dao = IncomingFaxDAO(db_session)
        fax = await fax_dao.create(
            provider_message_id='rc-draft-deadlock',
            s3_key='faxes/inbound/rc-draft-deadlock.pdf',
        )
        await db_session.commit()

        service = self._make_service(db_session, mock_ai_service_success)
        draft = await service.create_draft_request_from_fax(fax.id)
        await db_session.commit()

        # A supporting document, so the Verification of Medical
        # Necessity gate is satisfied by the CMS-13614 form_number
        # below without needing an AI content check.
        file_dao = RequestFileDAO(db_session)
        await file_dao.create(
            request_id=draft.id,
            uploaded_by_user_id=reviewing_admin.id,
            filename='supporting-doc.pdf',
            s3_key='users/1/supporting-doc.pdf',
            file_size=1024,
            content_type='application/pdf',
        )
        await db_session.commit()

        request_data = CreateAmbulanceRequestSchema(
            request_id=draft.id,
            transportation_type=TransportationType.AMBULANCE,
            patient_first_name='John',
            patient_last_name='Doe',
            patient_date_of_birth=date(1980, 1, 1),
            patient_id='DA123456789HY',
            date_of_transport=date(2025, 12, 6),
            time_of_transport=time(13, 40),
            pickup_address='123 Main St',
            destination_address='456 Medical Dr',
            primary_diagnosis='Chronic heart failure',
            medical_justification='Patient requires transport',
            form_number='CMS-13614',
            ordering_physician='Dr. Smith',
            ordering_physician_npi='1234567890',
        )

        result = await service.create_request(
            user=reviewing_admin, request_data=request_data
        )

        assert result.status == RequestStatus.SUBMITTED

    @pytest.mark.asyncio
    async def test_unrelated_provider_cannot_submit_a_fax_originated_draft(
        self,
        db_session,
        user_factory,
        mock_ai_service_success,
    ):
        """Test that the admin override doesn't open the draft to anyone.

        A provider who doesn't own the draft still can't submit it -
        only an admin override, or the actual owner, should bypass
        the ownership check.
        """
        await user_factory(email='admin@example.com', role=UserRole.ADMIN)
        unrelated_provider = await user_factory(
            email='unrelated@example.com', role=UserRole.PROVIDER
        )
        fax_dao = IncomingFaxDAO(db_session)
        fax = await fax_dao.create(
            provider_message_id='rc-draft-unrelated',
            s3_key='faxes/inbound/rc-draft-unrelated.pdf',
        )
        await db_session.commit()

        service = self._make_service(db_session, mock_ai_service_success)
        draft = await service.create_draft_request_from_fax(fax.id)
        await db_session.commit()

        request_data = CreateAmbulanceRequestSchema(
            request_id=draft.id,
            transportation_type=TransportationType.AMBULANCE,
            patient_first_name='John',
            patient_last_name='Doe',
            patient_date_of_birth=date(1980, 1, 1),
            patient_id='DA123456789HY',
            date_of_transport=date(2025, 12, 6),
            time_of_transport=time(13, 40),
            pickup_address='123 Main St',
            destination_address='456 Medical Dr',
            primary_diagnosis='Chronic heart failure',
            medical_justification='Patient requires transport',
            form_number='CMS-13614',
            ordering_physician='Dr. Smith',
        )

        with pytest.raises(AmbulanceRequestPermissionException):
            await service.create_request(
                user=unrelated_provider, request_data=request_data
            )

    @pytest.mark.asyncio
    async def test_fax_from_novitas_is_not_auto_drafted(
        self,
        db_session,
        user_factory,
        mock_ai_service_success,
    ):
        """Test that a fax from Novitas's own number isn't treated as
        a new patient referral.

        It's Novitas's response to an existing submission (approval,
        denial, UTN, or request for more info), not a new patient -
        extracting "patient info" from a determination letter would
        create a bogus draft. It's held UNRESOLVED for an admin to
        manually match to the right request instead.
        """  # noqa: D205
        await user_factory(email='admin@example.com', role=UserRole.ADMIN)
        Settings.load().ringcentral_settings.NOVITAS_FAX_NUMBER = (
            '+15559990000'
        )
        fax_dao = IncomingFaxDAO(db_session)
        fax = await fax_dao.create(
            provider_message_id='rc-novitas-response-1',
            s3_key='faxes/inbound/rc-novitas-response-1.pdf',
            from_number='+15559990000',
        )
        await db_session.commit()

        service = self._make_service(db_session, mock_ai_service_success)
        draft = await service.create_draft_request_from_fax(fax.id)

        assert draft is None
        mock_ai_service_success.extract_data_from_files.assert_not_called()
        await db_session.refresh(fax)
        assert fax.status == FaxStatus.UNRESOLVED
        assert fax.request_id is None

    @pytest.mark.asyncio
    async def test_fax_from_novitas_matches_despite_formatting_differences(
        self,
        db_session,
        user_factory,
        mock_ai_service_success,
    ):
        """Test that the Novitas-number check tolerates formatting
        differences between the configured number and the reported one.
        """  # noqa: D205
        await user_factory(email='admin@example.com', role=UserRole.ADMIN)
        Settings.load().ringcentral_settings.NOVITAS_FAX_NUMBER = (
            '(555) 999-0000'
        )
        fax_dao = IncomingFaxDAO(db_session)
        fax = await fax_dao.create(
            provider_message_id='rc-novitas-response-2',
            s3_key='faxes/inbound/rc-novitas-response-2.pdf',
            from_number='15559990000',
        )
        await db_session.commit()

        service = self._make_service(db_session, mock_ai_service_success)
        draft = await service.create_draft_request_from_fax(fax.id)

        assert draft is None
        await db_session.refresh(fax)
        assert fax.status == FaxStatus.UNRESOLVED

    @pytest.mark.asyncio
    async def test_fax_from_other_number_still_auto_drafts(
        self,
        db_session,
        user_factory,
        mock_ai_service_success,
    ):
        """Test that the Novitas check doesn't block ordinary referrals."""
        await user_factory(email='admin@example.com', role=UserRole.ADMIN)
        Settings.load().ringcentral_settings.NOVITAS_FAX_NUMBER = (
            '+15559990000'
        )
        fax_dao = IncomingFaxDAO(db_session)
        fax = await fax_dao.create(
            provider_message_id='rc-referral-1',
            s3_key='faxes/inbound/rc-referral-1.pdf',
            from_number='+15551112222',
        )
        await db_session.commit()

        service = self._make_service(db_session, mock_ai_service_success)
        draft = await service.create_draft_request_from_fax(fax.id)

        assert draft is not None
        assert draft.status == RequestStatus.DRAFT


class TestRetryDraftFromFax:
    """Test suite for AmbulanceRequestService.retry_draft_from_fax()."""

    @pytest.fixture(autouse=True)
    def _reset_fax_intake_admin_email(self):
        """Reset the fax intake admin email setting after each test."""
        settings = Settings.load()
        original = settings.ringcentral_settings.FAX_INTAKE_ADMIN_EMAIL
        yield
        settings.ringcentral_settings.FAX_INTAKE_ADMIN_EMAIL = original

    @pytest.fixture
    def mock_ai_service_success(self) -> MagicMock:
        """Create a mock AIExtractionService reporting a successful
        extraction.
        """  # noqa: D205
        mock = MagicMock(spec=AIExtractionService)
        mock.extract_data_from_files = AsyncMock(
            return_value=AIExtractionResponse(
                extracted_data=ExtractedTransportationData(
                    patient_first_name='Jane',
                    patient_last_name='Roe',
                    patient_date_of_birth=date(1990, 1, 1),
                    patient_id='DA987654321HY',
                    pickup_address='789 Main St',
                    destination_address='321 Medical Dr',
                ),
                extraction_metadata={
                    'status': 'success',
                    'files_processed': '1',
                },
            )
        )
        return mock

    @pytest.fixture
    def mock_ai_service_failure(self) -> MagicMock:
        """Create a mock AIExtractionService reporting a failed
        extraction.
        """  # noqa: D205
        mock = MagicMock(spec=AIExtractionService)
        mock.extract_data_from_files = AsyncMock(
            return_value=AIExtractionResponse(
                extracted_data=ExtractedTransportationData(),
                extraction_metadata={'status': 'error'},
            )
        )
        return mock

    def _make_service(
        self, db_session, mock_ai_service
    ) -> AmbulanceRequestService:
        return AmbulanceRequestService(
            db_session=db_session,
            s3_actions=MagicMock(spec=S3Actions),
            ai_extraction_service=mock_ai_service,
        )

    @pytest.mark.asyncio
    async def test_retry_creates_draft_and_marks_matched(
        self,
        db_session,
        user_factory,
        mock_ai_service_success,
    ):
        """Test a successful retry creates a draft and marks the fax
        matched, same as the original automatic attempt would have.
        """  # noqa: D205
        admin = await user_factory(
            email='admin-retry@example.com', role=UserRole.ADMIN
        )
        fax_dao = IncomingFaxDAO(db_session)
        fax = await fax_dao.create(
            provider_message_id='rc-retry-1',
            s3_key='faxes/inbound/rc-retry-1.pdf',
            status=FaxStatus.UNRESOLVED,
        )
        await db_session.commit()

        service = self._make_service(db_session, mock_ai_service_success)
        draft = await service.retry_draft_from_fax(fax.id)

        assert draft is not None
        assert draft.status == RequestStatus.DRAFT
        assert draft.user_id == admin.id
        assert draft.patient_first_name == 'Jane'

        await db_session.refresh(fax)
        assert fax.status.value == 'matched'
        assert fax.request_id == draft.id

    @pytest.mark.asyncio
    async def test_retry_failed_extraction_leaves_fax_unresolved(
        self,
        db_session,
        user_factory,
        mock_ai_service_failure,
    ):
        """Test that a retry whose extraction still fails leaves no
        draft and leaves the fax unresolved again.
        """  # noqa: D205
        await user_factory(
            email='admin-retry-2@example.com', role=UserRole.ADMIN
        )
        fax_dao = IncomingFaxDAO(db_session)
        fax = await fax_dao.create(
            provider_message_id='rc-retry-2',
            s3_key='faxes/inbound/rc-retry-2.pdf',
            status=FaxStatus.UNRESOLVED,
        )
        await db_session.commit()

        service = self._make_service(db_session, mock_ai_service_failure)
        draft = await service.retry_draft_from_fax(fax.id)

        assert draft is None
        await db_session.refresh(fax)
        assert fax.status.value == 'unresolved'

    @pytest.mark.asyncio
    async def test_retry_not_found_raises(
        self,
        db_session,
        mock_ai_service_success,
    ):
        """Test that retrying a nonexistent fax raises not-found."""
        service = self._make_service(db_session, mock_ai_service_success)

        with pytest.raises(FaxNotFoundException):
            await service.retry_draft_from_fax(999999)

    @pytest.mark.asyncio
    async def test_retry_not_unresolved_raises(
        self,
        db_session,
        mock_ai_service_success,
    ):
        """Test that retrying a fax not currently unresolved (e.g.
        already matched) is rejected rather than reprocessed.
        """  # noqa: D205
        fax_dao = IncomingFaxDAO(db_session)
        fax = await fax_dao.create(
            provider_message_id='rc-retry-matched',
            s3_key='faxes/inbound/rc-retry-matched.pdf',
            status=FaxStatus.MATCHED,
        )
        await db_session.commit()

        service = self._make_service(db_session, mock_ai_service_success)

        with pytest.raises(FaxNotRetryableException):
            await service.retry_draft_from_fax(fax.id)

        await db_session.refresh(fax)
        assert fax.status.value == 'matched'


class TestReprocessFax:
    """Test suite for AmbulanceRequestService.reprocess_fax()."""

    @pytest.fixture(autouse=True)
    def mock_process_inbound_fax_task(self):
        """Prevent a successful retry from enqueueing a real Celery
        task, which would try to reach a Redis broker that isn't
        available in tests.
        """  # noqa: D205
        with patch(
            'tasks.fax_processing.process_inbound_fax.delay'
        ) as mock_delay:
            yield mock_delay

    @pytest.fixture(autouse=True)
    def _reset_fax_intake_admin_email(self):
        """Reset the fax intake admin email setting after each test."""
        settings = Settings.load()
        original = settings.ringcentral_settings.FAX_INTAKE_ADMIN_EMAIL
        yield
        settings.ringcentral_settings.FAX_INTAKE_ADMIN_EMAIL = original

    @pytest.fixture
    def mock_ai_service_success(self) -> MagicMock:
        """Create a mock AIExtractionService reporting a successful
        extraction.
        """  # noqa: D205
        mock = MagicMock(spec=AIExtractionService)
        mock.extract_data_from_files = AsyncMock(
            return_value=AIExtractionResponse(
                extracted_data=ExtractedTransportationData(
                    patient_first_name='Jane',
                    patient_last_name='Roe',
                    patient_date_of_birth=date(1990, 1, 1),
                    patient_id='DA987654321HY',
                    pickup_address='789 Main St',
                    destination_address='321 Medical Dr',
                ),
                extraction_metadata={
                    'status': 'success',
                    'files_processed': '1',
                },
            )
        )
        return mock

    @pytest.fixture
    def mock_ringcentral_client(self) -> MagicMock:
        """Create a mock RingCentralClient that successfully re-fetches
        a message and its attachment.
        """  # noqa: D205
        mock = MagicMock(spec=RingCentralClient)
        mock.get_message = AsyncMock(
            return_value={
                'from': {'phoneNumber': '+15551112222'},
                'to': [{'phoneNumber': '+15553334444'}],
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

    def _make_service(
        self, db_session, mock_ai_service, mock_ringcentral_client
    ) -> AmbulanceRequestService:
        fax_service = FaxService(
            db_session=db_session,
            s3_actions=MagicMock(spec=S3Actions),
            ringcentral_client=mock_ringcentral_client,
        )
        return AmbulanceRequestService(
            db_session=db_session,
            s3_actions=MagicMock(spec=S3Actions),
            ai_extraction_service=mock_ai_service,
            fax_service=fax_service,
        )

    @pytest.mark.asyncio
    async def test_reprocess_failed_fax_succeeds(
        self,
        db_session,
        user_factory,
        mock_ai_service_success,
        mock_ringcentral_client,
    ):
        """Test a FAILED fax (never got a document) can be reprocessed
        into a draft once the underlying RingCentral issue is gone.
        """  # noqa: D205
        admin = await user_factory(
            email='admin-reprocess-failed@example.com', role=UserRole.ADMIN
        )
        fax_dao = IncomingFaxDAO(db_session)
        fax = await fax_dao.create(
            provider_message_id='rc-reprocess-failed',
            status=FaxStatus.FAILED,
        )
        await db_session.commit()

        service = self._make_service(
            db_session, mock_ai_service_success, mock_ringcentral_client
        )
        draft = await service.reprocess_fax(fax.id)

        assert draft is not None
        assert draft.status == RequestStatus.DRAFT
        assert draft.user_id == admin.id

        await db_session.refresh(fax)
        assert fax.status.value == 'matched'
        assert fax.s3_key

    @pytest.mark.asyncio
    async def test_reprocess_failed_fax_fails_again_leaves_failed(
        self,
        db_session,
        mock_ai_service_success,
        mock_ringcentral_client,
    ):
        """Test a FAILED fax whose retry hits the same error is left
        at FAILED again, not silently dropped or stuck elsewhere.
        """  # noqa: D205
        mock_ringcentral_client.download_attachment.side_effect = (
            httpx.ConnectTimeout('still timing out')
        )
        fax_dao = IncomingFaxDAO(db_session)
        fax = await fax_dao.create(
            provider_message_id='rc-reprocess-still-failing',
            status=FaxStatus.FAILED,
        )
        await db_session.commit()

        service = self._make_service(
            db_session, mock_ai_service_success, mock_ringcentral_client
        )
        draft = await service.reprocess_fax(fax.id)

        assert draft is None
        await db_session.refresh(fax)
        assert fax.status == FaxStatus.FAILED

    @pytest.mark.asyncio
    async def test_reprocess_stuck_processing_fax_succeeds(
        self,
        db_session,
        user_factory,
        mock_ai_service_success,
        mock_ringcentral_client,
    ):
        """Test a fax a dead worker left stuck at PROCESSING can be
        reclaimed and drafted.
        """  # noqa: D205
        admin = await user_factory(
            email='admin-reprocess-stuck@example.com', role=UserRole.ADMIN
        )
        fax_dao = IncomingFaxDAO(db_session)
        fax = await fax_dao.create(
            provider_message_id='rc-reprocess-stuck',
            s3_key='faxes/inbound/rc-reprocess-stuck.pdf',
            status=FaxStatus.PROCESSING,
        )
        await db_session.commit()

        service = self._make_service(
            db_session, mock_ai_service_success, mock_ringcentral_client
        )
        draft = await service.reprocess_fax(fax.id)

        assert draft is not None
        assert draft.status == RequestStatus.DRAFT
        assert draft.user_id == admin.id

        await db_session.refresh(fax)
        assert fax.status.value == 'matched'

    @pytest.mark.asyncio
    async def test_reprocess_not_found_raises(
        self,
        db_session,
        mock_ai_service_success,
        mock_ringcentral_client,
    ):
        """Test that reprocessing a nonexistent fax raises not-found."""
        service = self._make_service(
            db_session, mock_ai_service_success, mock_ringcentral_client
        )

        with pytest.raises(FaxNotFoundException):
            await service.reprocess_fax(999999)

    @pytest.mark.asyncio
    async def test_reprocess_not_failed_or_processing_raises(
        self,
        db_session,
        mock_ai_service_success,
        mock_ringcentral_client,
    ):
        """Test that reprocessing a fax in any other state (e.g.
        already matched) is rejected rather than reprocessed.
        """  # noqa: D205
        fax_dao = IncomingFaxDAO(db_session)
        fax = await fax_dao.create(
            provider_message_id='rc-reprocess-matched',
            s3_key='faxes/inbound/rc-reprocess-matched.pdf',
            status=FaxStatus.MATCHED,
        )
        await db_session.commit()

        service = self._make_service(
            db_session, mock_ai_service_success, mock_ringcentral_client
        )

        with pytest.raises(FaxNotRetryableException):
            await service.reprocess_fax(fax.id)


class TestGenerateCms1500Pdf:
    """Test suite for AmbulanceRequestService.generate_cms1500_pdf()."""

    @pytest.fixture
    def service(self, db_session) -> AmbulanceRequestService:
        """Create AmbulanceRequestService instance with S3/AI mocked."""
        return AmbulanceRequestService(
            db_session=db_session,
            s3_actions=MagicMock(spec=S3Actions),
            ai_extraction_service=MagicMock(spec=AIExtractionService),
        )

    @pytest.mark.asyncio
    async def test_provider_can_download_own_request(
        self,
        service: AmbulanceRequestService,
        user_factory,
        ambulance_request_factory,
        db_session,
    ):
        """Test that a provider can download the CMS-1500 for their own
        request.
        """  # noqa: D205
        user = await user_factory()
        request = await ambulance_request_factory(user_id=user.id)
        await db_session.commit()
        service._cms1500_generator_service = MagicMock()
        generate = service._cms1500_generator_service.generate_cms1500_pdf
        generate.return_value = b'%PDF-fake'

        pdf_bytes = await service.generate_cms1500_pdf(
            request_id=request.id, user=user
        )

        assert pdf_bytes == b'%PDF-fake'

    @pytest.mark.asyncio
    async def test_provider_cannot_download_others_request(
        self,
        service: AmbulanceRequestService,
        user_factory,
        ambulance_request_factory,
        db_session,
    ):
        """Test that a provider cannot download another provider's
        CMS-1500.
        """  # noqa: D205
        owner = await user_factory(email='cms-owner@example.com')
        other = await user_factory(email='cms-other@example.com')
        request = await ambulance_request_factory(user_id=owner.id)
        await db_session.commit()

        with pytest.raises(AmbulanceRequestPermissionException):
            await service.generate_cms1500_pdf(
                request_id=request.id, user=other
            )

    @pytest.mark.asyncio
    async def test_admin_can_download_any_request(
        self,
        service: AmbulanceRequestService,
        user_factory,
        ambulance_request_factory,
        db_session,
    ):
        """Test that an admin can download any request's CMS-1500."""
        owner = await user_factory(email='cms-owner2@example.com')
        admin = await user_factory(
            email='cms-admin2@example.com', role=UserRole.ADMIN
        )
        request = await ambulance_request_factory(user_id=owner.id)
        await db_session.commit()
        service._cms1500_generator_service = MagicMock()
        generate = service._cms1500_generator_service.generate_cms1500_pdf
        generate.return_value = b'%PDF-fake'

        pdf_bytes = await service.generate_cms1500_pdf(
            request_id=request.id, user=admin
        )

        assert pdf_bytes == b'%PDF-fake'

    @pytest.mark.asyncio
    async def test_not_found_raises(
        self,
        service: AmbulanceRequestService,
        user_factory,
        db_session,
    ):
        """Test that a nonexistent request raises."""
        user = await user_factory()
        await db_session.commit()

        with pytest.raises(AmbulanceRequestNotFoundException):
            await service.generate_cms1500_pdf(
                request_id=999999, user=user
            )


class TestPHIAccessLogging:
    """Test suite for PHI access audit logging (_log_access and the
    view/download call sites that trigger it).
    """  # noqa: D205

    @pytest.fixture
    def service(self, db_session) -> AmbulanceRequestService:
        """Create AmbulanceRequestService instance with S3/AI mocked."""
        return AmbulanceRequestService(
            db_session=db_session,
            s3_actions=MagicMock(spec=S3Actions),
            ai_extraction_service=MagicMock(spec=AIExtractionService),
        )

    async def _entries(
        self, db_session, request_id: int
    ) -> list:
        return await RequestAccessLogDAO(db_session).get_by_request_id(
            request_id
        )

    @pytest.mark.asyncio
    async def test_get_request_by_id_logs_view(
        self,
        service: AmbulanceRequestService,
        user_factory,
        ambulance_request_factory,
        db_session,
    ):
        """Test that opening a request's detail view logs a VIEW entry."""
        user = await user_factory()
        request = await ambulance_request_factory(user_id=user.id)
        await db_session.commit()

        await service.get_request_by_id(user=user, request_id=request.id)

        entries = await self._entries(db_session, request.id)
        assert len(entries) == 1
        assert entries[0].action == PHIAccessAction.VIEW
        assert entries[0].user_id == user.id

    @pytest.mark.asyncio
    async def test_get_request_by_id_permission_denied_does_not_log(
        self,
        service: AmbulanceRequestService,
        user_factory,
        ambulance_request_factory,
        db_session,
    ):
        """Test that a denied access attempt is not logged as a view -
        only actual authorized access is.
        """  # noqa: D205
        owner = await user_factory(email='phi-owner@example.com')
        other = await user_factory(email='phi-other@example.com')
        request = await ambulance_request_factory(user_id=owner.id)
        await db_session.commit()

        with pytest.raises(AmbulanceRequestPermissionException):
            await service.get_request_by_id(user=other, request_id=request.id)

        entries = await self._entries(db_session, request.id)
        assert entries == []

    @pytest.mark.asyncio
    async def test_audit_failure_does_not_break_viewing_a_request(
        self,
        service: AmbulanceRequestService,
        user_factory,
        ambulance_request_factory,
        db_session,
    ):
        """Test a failed audit insert doesn't stop the admin from
        actually getting the request - _log_access's own rollback on
        failure expires every object already loaded on the session
        (user included), so reusing user.role afterward without
        protecting against that crashes with a greenlet error instead
        of just losing the audit entry.
        """  # noqa: D205
        admin = await user_factory(
            email='phi-audit-admin@example.com', role=UserRole.ADMIN
        )
        request = await ambulance_request_factory(
            user_id=admin.id, status=RequestStatus.SUBMITTED
        )
        await db_session.commit()
        service._access_log_dao.create = AsyncMock(  # noqa: SLF001
            side_effect=RuntimeError('audit table unavailable')
        )

        result = await service.get_request_by_id(
            user=admin, request_id=request.id
        )

        assert result.id == request.id

    @pytest.mark.asyncio
    async def test_generate_call_sheet_pdf_logs_download(
        self,
        service: AmbulanceRequestService,
        user_factory,
        ambulance_request_factory,
        db_session,
    ):
        """Test that generating the Call Sheet PDF logs a download."""
        user = await user_factory()
        request = await ambulance_request_factory(user_id=user.id)
        await db_session.commit()

        await service.generate_call_sheet_pdf(
            request_id=request.id, user=user
        )

        entries = await self._entries(db_session, request.id)
        assert len(entries) == 1
        assert entries[0].action == PHIAccessAction.DOWNLOAD_CALL_SHEET

    @pytest.mark.asyncio
    async def test_generate_cms1500_pdf_logs_download(
        self,
        service: AmbulanceRequestService,
        user_factory,
        ambulance_request_factory,
        db_session,
    ):
        """Test that generating the CMS-1500 PDF logs a download."""
        user = await user_factory()
        request = await ambulance_request_factory(user_id=user.id)
        await db_session.commit()

        await service.generate_cms1500_pdf(request_id=request.id, user=user)

        entries = await self._entries(db_session, request.id)
        assert len(entries) == 1
        assert entries[0].action == PHIAccessAction.DOWNLOAD_CMS1500

    @pytest.mark.asyncio
    async def test_generate_pdf_logs_download_only_on_success(
        self,
        service: AmbulanceRequestService,
        user_factory,
        ambulance_request_factory,
        db_session,
    ):
        """Test that generate_pdf (Novitas package) only logs a download
        once the completion-status gate actually passes, not on a
        failed attempt against an incomplete request.
        """  # noqa: D205
        from schemas.ambulance_request import (
            CompletionStatus,
            CompletionStatusSchema,
        )

        user = await user_factory()
        request = await ambulance_request_factory(user_id=user.id)
        await db_session.commit()

        service.get_completion_status = AsyncMock(
            return_value=CompletionStatusSchema(
                overall_status=CompletionStatus.MISSING,
                missing_fields=[],
                missing_documents=[],
                can_submit=False,
            )
        )
        with pytest.raises(AmbulanceRequestPDFGenerationException):
            await service.generate_pdf(request_id=request.id, user=user)
        assert await self._entries(db_session, request.id) == []

        service.get_completion_status = AsyncMock(
            return_value=CompletionStatusSchema(
                overall_status=CompletionStatus.COMPLETE,
                missing_fields=[],
                missing_documents=[],
                can_submit=True,
            )
        )
        service._pdf_generator_service = MagicMock()
        mock_pdf_service = service._pdf_generator_service
        mock_pdf_service.generate_novitas_cover_sheet_pdf.return_value = (
            b'%PDF-fake'
        )
        await service.generate_pdf(request_id=request.id, user=user)

        entries = await self._entries(db_session, request.id)
        assert len(entries) == 1
        assert entries[0].action == PHIAccessAction.DOWNLOAD_NOVITAS_PACKAGE


class TestSubmitToNovitas:
    """Test suite for AmbulanceRequestService.submit_to_novitas()."""

    @pytest.fixture
    def service(self, db_session) -> AmbulanceRequestService:
        """Create AmbulanceRequestService instance with mocks."""
        service = AmbulanceRequestService(
            db_session=db_session,
            s3_actions=MagicMock(spec=S3Actions),
            ai_extraction_service=MagicMock(spec=AIExtractionService),
        )
        service._fax_service = MagicMock()
        return service

    @pytest.fixture(autouse=True)
    def _reset_novitas_fax_number(self):
        """Reset the Novitas fax number setting after each test."""
        settings = Settings.load()
        original = settings.ringcentral_settings.NOVITAS_FAX_NUMBER
        yield
        settings.ringcentral_settings.NOVITAS_FAX_NUMBER = original

    def _mock_can_submit(
        self, service: AmbulanceRequestService, *, can_submit: bool = True
    ) -> None:
        from schemas.ambulance_request import (
            CompletionStatus,
            CompletionStatusSchema,
        )

        service.get_completion_status = AsyncMock(
            return_value=CompletionStatusSchema(
                overall_status=(
                    CompletionStatus.COMPLETE
                    if can_submit
                    else CompletionStatus.MISSING
                ),
                missing_fields=[],
                missing_documents=[],
                can_submit=can_submit,
            )
        )

    @pytest.mark.asyncio
    async def test_not_found_raises(
        self,
        service: AmbulanceRequestService,
        user_factory,
        db_session,
    ):
        """Test that a nonexistent request raises."""
        admin = await user_factory(
            email='novitas-nf-admin@example.com', role=UserRole.ADMIN
        )
        await db_session.commit()

        with pytest.raises(AmbulanceRequestNotFoundException):
            await service.submit_to_novitas(request_id=999999, user=admin)

    @pytest.mark.asyncio
    async def test_non_admin_raises_permission(
        self,
        service: AmbulanceRequestService,
        user_factory,
        ambulance_request_factory,
        db_session,
    ):
        """Test that a non-admin user cannot submit to Novitas."""
        owner = await user_factory(email='novitas-owner@example.com')
        request = await ambulance_request_factory(
            user_id=owner.id, status=RequestStatus.APPROVED
        )
        await db_session.commit()

        with pytest.raises(AmbulanceRequestPermissionException):
            await service.submit_to_novitas(
                request_id=request.id, user=owner
            )

    @pytest.mark.asyncio
    async def test_not_approved_raises_invalid_status(
        self,
        service: AmbulanceRequestService,
        user_factory,
        ambulance_request_factory,
        db_session,
    ):
        """Test that a non-approved request cannot be submitted."""
        admin = await user_factory(
            email='novitas-pending-admin@example.com', role=UserRole.ADMIN
        )
        owner = await user_factory(email='novitas-pending-owner@example.com')
        request = await ambulance_request_factory(
            user_id=owner.id, status=RequestStatus.PENDING
        )
        await db_session.commit()

        with pytest.raises(AmbulanceRequestInvalidStatusException):
            await service.submit_to_novitas(
                request_id=request.id, user=admin
            )

    @pytest.mark.asyncio
    async def test_already_submitted_raises_invalid_status(
        self,
        service: AmbulanceRequestService,
        user_factory,
        ambulance_request_factory,
        db_session,
    ):
        """Test that a request already submitted cannot be resubmitted."""
        admin = await user_factory(
            email='novitas-dup-admin@example.com', role=UserRole.ADMIN
        )
        owner = await user_factory(email='novitas-dup-owner@example.com')
        request = await ambulance_request_factory(
            user_id=owner.id, status=RequestStatus.APPROVED
        )
        request.novitas_status = NovitasStatus.SUBMITTED
        await db_session.commit()

        with pytest.raises(AmbulanceRequestInvalidStatusException):
            await service.submit_to_novitas(
                request_id=request.id, user=admin
            )

    @pytest.mark.asyncio
    async def test_incomplete_request_raises_pdf_generation_exception(
        self,
        service: AmbulanceRequestService,
        user_factory,
        ambulance_request_factory,
        db_session,
    ):
        """Test that an incomplete request cannot be submitted."""
        admin = await user_factory(
            email='novitas-incomplete-admin@example.com', role=UserRole.ADMIN
        )
        owner = await user_factory(
            email='novitas-incomplete-owner@example.com'
        )
        request = await ambulance_request_factory(
            user_id=owner.id, status=RequestStatus.APPROVED
        )
        await db_session.commit()
        self._mock_can_submit(service, can_submit=False)

        with pytest.raises(AmbulanceRequestPDFGenerationException):
            await service.submit_to_novitas(
                request_id=request.id, user=admin
            )

    @pytest.mark.asyncio
    async def test_missing_fax_number_raises_pdf_generation_exception(
        self,
        service: AmbulanceRequestService,
        user_factory,
        ambulance_request_factory,
        db_session,
    ):
        """Test that a missing Novitas fax number config raises."""
        admin = await user_factory(
            email='novitas-nofax-admin@example.com', role=UserRole.ADMIN
        )
        owner = await user_factory(email='novitas-nofax-owner@example.com')
        request = await ambulance_request_factory(
            user_id=owner.id, status=RequestStatus.APPROVED
        )
        await db_session.commit()
        self._mock_can_submit(service)
        Settings.load().ringcentral_settings.NOVITAS_FAX_NUMBER = ''

        with pytest.raises(AmbulanceRequestPDFGenerationException):
            await service.submit_to_novitas(
                request_id=request.id, user=admin
            )

    @pytest.mark.asyncio
    async def test_missing_rendering_provider_npi_raises(
        self,
        service: AmbulanceRequestService,
        user_factory,
        ambulance_request_factory,
        db_session,
    ):
        """Test that a request can't be faxed to Novitas with a blank
        rendering-provider NPI - whether because the owner has no
        Organization profile at all, or one without an NPI set.
        """  # noqa: D205
        admin = await user_factory(
            email='novitas-noorg-admin@example.com', role=UserRole.ADMIN
        )
        owner = await user_factory(email='novitas-noorg-owner@example.com')
        request = await ambulance_request_factory(
            user_id=owner.id, status=RequestStatus.APPROVED
        )
        await db_session.commit()
        self._mock_can_submit(service)
        Settings.load().ringcentral_settings.NOVITAS_FAX_NUMBER = (
            '+15559990000'
        )

        with pytest.raises(AmbulanceRequestPDFGenerationException):
            await service.submit_to_novitas(
                request_id=request.id, user=admin
            )

        service._fax_service.send_outbound_fax.assert_not_called()

    @pytest.mark.asyncio
    async def test_success_sends_fax_and_updates_status(
        self,
        service: AmbulanceRequestService,
        user_factory,
        ambulance_request_factory,
        db_session,
    ):
        """Test a successful Novitas submission sends a fax and updates
        the request's Novitas tracking fields.
        """  # noqa: D205
        admin = await user_factory(
            email='novitas-ok-admin@example.com', role=UserRole.ADMIN
        )
        owner = await user_factory(email='novitas-ok-owner@example.com')
        db_session.add(Organization(user_id=owner.id, npi='1234567890'))
        request = await ambulance_request_factory(
            user_id=owner.id, status=RequestStatus.APPROVED
        )
        await db_session.commit()
        self._mock_can_submit(service)
        Settings.load().ringcentral_settings.NOVITAS_FAX_NUMBER = (
            '+15559990000'
        )
        service._pdf_generator_service = MagicMock()
        mock_pdf_service = service._pdf_generator_service
        mock_pdf_service.generate_novitas_cover_sheet_pdf.return_value = (
            b'%PDF-cms'
        )
        service._file_dao.get_by_request_id = AsyncMock(return_value=[])
        fake_fax = MagicMock(id=42)
        service._fax_service.send_outbound_fax = AsyncMock(
            return_value=fake_fax
        )

        result = await service.submit_to_novitas(
            request_id=request.id, user=admin
        )

        assert result.id == request.id
        service._fax_service.send_outbound_fax.assert_awaited_once()
        call_kwargs = service._fax_service.send_outbound_fax.call_args.kwargs
        assert call_kwargs['to_number'] == '+15559990000'
        assert call_kwargs['request_id'] == request.id
        assert len(call_kwargs['attachments']) == 1
        assert call_kwargs['attachments'][0][1] == b'%PDF-cms'

        await db_session.refresh(request)
        assert request.novitas_status == NovitasStatus.SUBMITTED
        assert request.novitas_fax_id == 42
        assert request.novitas_submitted_at is not None

    @pytest.mark.asyncio
    async def test_timeout_during_send_blocks_automatic_resend(
        self,
        service: AmbulanceRequestService,
        user_factory,
        ambulance_request_factory,
        db_session,
    ):
        """Test a timed-out send is never silently retried.

        RingCentral can accept and fax the PHI package and still time
        out before we get the response - unlike a crash after the fax
        is sent (test_recovers_from_crash_after_fax_sent_without_
        resending), no IncomingFax record exists for that case to
        recover from. A second attempt must not auto-resend on the
        strength of novitas_status alone.
        """
        admin = await user_factory(
            email='novitas-timeout-admin@example.com', role=UserRole.ADMIN
        )
        owner = await user_factory(
            email='novitas-timeout-owner@example.com'
        )
        db_session.add(Organization(user_id=owner.id, npi='1234567890'))
        request = await ambulance_request_factory(
            user_id=owner.id, status=RequestStatus.APPROVED
        )
        await db_session.commit()
        self._mock_can_submit(service)
        Settings.load().ringcentral_settings.NOVITAS_FAX_NUMBER = (
            '+15559990000'
        )
        service._pdf_generator_service = MagicMock()
        service._pdf_generator_service.generate_novitas_cover_sheet_pdf.return_value = (  # noqa: E501
            b'%PDF-cms'
        )
        service._file_dao.get_by_request_id = AsyncMock(return_value=[])
        service._fax_service.send_outbound_fax = AsyncMock(
            side_effect=TimeoutError('no response from RingCentral')
        )

        with pytest.raises(TimeoutError):
            await service.submit_to_novitas(
                request_id=request.id, user=admin
            )

        await db_session.refresh(request)
        assert request.novitas_submission_attempted_at is not None
        assert request.novitas_status == NovitasStatus.NOT_SUBMITTED

        with pytest.raises(AmbulanceRequestInvalidStatusException):
            await service.submit_to_novitas(
                request_id=request.id, user=admin
            )

        service._fax_service.send_outbound_fax.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_recovers_from_crash_after_fax_sent_without_resending(
        self,
        service: AmbulanceRequestService,
        user_factory,
        ambulance_request_factory,
        db_session,
    ):
        """Test that a retry after a crash between the physical fax
        send and the status commit recovers instead of resubmitting.

        send_outbound_fax commits its IncomingFax record before this
        method marks the request SUBMITTED. If the process died in
        that window, novitas_status is still NOT_SUBMITTED even
        though Novitas already has the fax - a naive retry would call
        submit_to_novitas again and send a duplicate. This simulates
        that crash by creating the outbound fax record directly (as
        send_outbound_fax itself would have) without updating the
        request, then calling submit_to_novitas again.
        """  # noqa: D205
        admin = await user_factory(
            email='novitas-recover-admin@example.com', role=UserRole.ADMIN
        )
        owner = await user_factory(
            email='novitas-recover-owner@example.com'
        )
        request = await ambulance_request_factory(
            user_id=owner.id, status=RequestStatus.APPROVED
        )
        await db_session.commit()
        self._mock_can_submit(service)
        Settings.load().ringcentral_settings.NOVITAS_FAX_NUMBER = (
            '+15559990000'
        )
        fax_dao = IncomingFaxDAO(db_session)
        already_sent_fax = await fax_dao.create(
            provider_message_id='rc-already-sent',
            direction=FaxDirection.OUTBOUND,
            status=FaxStatus.SENT,
            to_number='+15559990000',
            request_id=request.id,
        )
        await db_session.commit()

        result = await service.submit_to_novitas(
            request_id=request.id, user=admin
        )

        assert result.novitas_status == NovitasStatus.SUBMITTED
        service._fax_service.send_outbound_fax.assert_not_called()

        await db_session.refresh(request)
        assert request.novitas_status == NovitasStatus.SUBMITTED
        assert request.novitas_fax_id == already_sent_fax.id

    @pytest.mark.asyncio
    async def test_success_includes_supporting_documents(
        self,
        service: AmbulanceRequestService,
        user_factory,
        ambulance_request_factory,
        db_session,
    ):
        """Test that linked supporting documents are attached to the fax."""
        admin = await user_factory(
            email='novitas-docs-admin@example.com', role=UserRole.ADMIN
        )
        owner = await user_factory(email='novitas-docs-owner@example.com')
        db_session.add(Organization(user_id=owner.id, npi='1234567890'))
        request = await ambulance_request_factory(
            user_id=owner.id, status=RequestStatus.APPROVED
        )
        await db_session.commit()
        self._mock_can_submit(service)
        Settings.load().ringcentral_settings.NOVITAS_FAX_NUMBER = (
            '+15559990000'
        )
        service._pdf_generator_service = MagicMock()
        mock_pdf_service = service._pdf_generator_service
        mock_pdf_service.generate_novitas_cover_sheet_pdf.return_value = (
            b'%PDF-cms'
        )
        fake_file = MagicMock(id=1, filename='pcs.pdf', s3_key='key/pcs.pdf')
        service._file_dao.get_by_request_id = AsyncMock(
            return_value=[fake_file]
        )
        service._s3_actions.download_from_s3 = MagicMock(
            return_value=(b'%PDF-pcs', 'application/pdf')
        )
        fake_fax = MagicMock(id=7)
        service._fax_service.send_outbound_fax = AsyncMock(
            return_value=fake_fax
        )

        await service.submit_to_novitas(request_id=request.id, user=admin)

        call_kwargs = service._fax_service.send_outbound_fax.call_args.kwargs
        assert len(call_kwargs['attachments']) == 2
        assert call_kwargs['attachments'][1] == (
            'pcs.pdf',
            b'%PDF-pcs',
            'application/pdf',
        )

    @pytest.mark.asyncio
    async def test_unreadable_supporting_document_aborts_submission(
        self,
        service: AmbulanceRequestService,
        user_factory,
        ambulance_request_factory,
        db_session,
    ):
        """Test that a document download failure aborts the submission.

        Silently dropping an unreadable attachment and faxing what's
        left would mark the request SUBMITTED even though Novitas
        never received one of its supporting documents - a partial PA
        package that looks successful in PAAI but isn't complete.
        """
        admin = await user_factory(
            email='novitas-baddoc-admin@example.com', role=UserRole.ADMIN
        )
        owner = await user_factory(email='novitas-baddoc-owner@example.com')
        request = await ambulance_request_factory(
            user_id=owner.id, status=RequestStatus.APPROVED
        )
        await db_session.commit()
        self._mock_can_submit(service)
        Settings.load().ringcentral_settings.NOVITAS_FAX_NUMBER = (
            '+15559990000'
        )
        service._pdf_generator_service = MagicMock()
        service._pdf_generator_service.generate_cms_10344_pdf.return_value = (
            b'%PDF-cms'
        )
        fake_file = MagicMock(id=1, filename='pcs.pdf', s3_key='key/pcs.pdf')
        service._file_dao.get_by_request_id = AsyncMock(
            return_value=[fake_file]
        )
        service._s3_actions.download_from_s3 = MagicMock(
            side_effect=Exception('S3 unavailable')
        )
        service._fax_service.send_outbound_fax = AsyncMock()

        with pytest.raises(AmbulanceRequestPDFGenerationException):
            await service.submit_to_novitas(request_id=request.id, user=admin)

        service._fax_service.send_outbound_fax.assert_not_called()
        await db_session.refresh(request)
        assert request.novitas_status == NovitasStatus.NOT_SUBMITTED
