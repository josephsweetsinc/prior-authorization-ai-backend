import contextlib
import logging
from datetime import UTC, date, datetime, time
from io import BytesIO
from typing import Any

from fastapi import UploadFile
from langchain_core.messages import HumanMessage, SystemMessage
from sqlalchemy.ext.asyncio import AsyncSession

from config.settings import Settings
from core import BaseService
from dao import (
    AmbulanceRequestDAO,
    IncomingFaxDAO,
    OrganizationDAO,
    RequestAccessLogDAO,
    RequestFileDAO,
    RequestStatusHistoryDAO,
    UserDAO,
)
from exceptions import (
    AmbulanceRequestAllFilesUploadFailedException,
    AmbulanceRequestEmptyDocumentEmtpyException,
    AmbulanceRequestEmptyDocumentFileNameException,
    AmbulanceRequestFilesAlreadyLinkedException,
    AmbulanceRequestInvalidFileIdsException,
    AmbulanceRequestInvalidStatusException,
    AmbulanceRequestNotFoundException,
    AmbulanceRequestPDFGenerationException,
    AmbulanceRequestPermissionException,
    FaxNotFoundException,
    FaxNotRetryableException,
    IncorrectFileSizeException,
    UnknownFiletypeException,
)
from models import (
    AmbulanceRequest,
    PHIAccessAction,
    RequestFile,
    RequestStatus,
    User,
    UserRole,
)
from models.ambulance_request import (
    DenialReason,
    NovitasStatus,
    TransportationType,
)
from models.incoming_fax import FaxStatus
from schemas import (
    AdminRequestWithStatusHistorySchema,
    AdminUpdateRequestSchema,
    AIExtractionResponse,
    AmbulanceRequestResponseSchema,
    CompletionStatus,
    CompletionStatusItem,
    CompletionStatusSchema,
    CreateAmbulanceRequestParseSchema,
    CreateAmbulanceRequestSchema,
    FileUploadResponseSchema,
    FileUploadWithExtractionResponseSchema,
    RequestDocumentSchema,
    RequestStatusHistoryResponseSchema,
    RequestWithStatusHistorySchema,
)
from schemas.ai_extraction import ExtractedTransportationData
from services.ai.extractor import AIExtractionService
from services.aws.actions import S3Actions
from services.call_sheet import CallSheetService
from services.cms1500_generator import CMS1500GeneratorService
from services.fax.fax_service import FaxService
from services.notification import NotificationService
from services.pdf_generator import PDFGeneratorService

logger = logging.getLogger(__name__)

settings = Settings.load()

# Validation constants
# 2, not 3 - plenty of real given/family names are two letters (Li, Ng, ...).
MIN_NAME_LENGTH = 2
MIN_ADDRESS_LENGTH = 5
EMPTY_FILE_SIZE = 0
MIN_TOTAL_COUNT = 0

# Placeholder defaults _build_draft_request_kwargs fills in for fields
# the AI couldn't extract, so a draft can be created for review rather
# than blocking on missing data. get_completion_status treats these as
# not actually filled in, the same way it already treats 'Pending'
# addresses, so a request can't be submitted on placeholder data.
PLACEHOLDER_PATIENT_NAME = 'Unknown'
PLACEHOLDER_PATIENT_ID = 'TBD'
# patient_date_of_birth is non-nullable, so a sentinel date fills the
# same role here as the 'Unknown'/'TBD' strings do above - 1900-01-01
# predates this app's patients by a comfortable margin and is never a
# real extracted DOB.
PLACEHOLDER_PATIENT_DOB = date(1900, 1, 1)
DEFAULT_ADMIN_LIMIT = 1000
PRESIGNED_URL_EXPIRATION = 3600  # 1 hour in seconds
US_PHONE_NUMBER_DIGIT_COUNT = 11  # Country code + area code + number


def _normalize_fax_number(number: str | None) -> str:
    """Normalize a fax number for comparison, digits only.

    Provider-reported numbers and configured settings can differ in
    formatting (a leading '+', a leading '1', dashes) without being
    different numbers, so comparisons use this rather than exact
    string equality.

    Args:
        number: Raw fax number, or None.

    Returns:
        str: Digits-only form, with a leading country code '1'
            stripped if present (empty string if number is falsy).

    """
    if not number:
        return ''
    digits = ''.join(char for char in number if char.isdigit())
    if len(digits) == US_PHONE_NUMBER_DIGIT_COUNT and digits.startswith('1'):
        digits = digits[1:]
    return digits


def _fax_file_extension(content_type: str | None) -> str:
    """Map a fax's stored content type to a filename extension.

    Args:
        content_type: MIME type recorded on the IncomingFax row.

    Returns:
        str: '.pdf' for PDFs, '.tiff' otherwise - matching how
            FaxService.process_inbound_message picks the extension
            when it first stores the fax in S3.

    """
    return '.pdf' if content_type == 'application/pdf' else '.tiff'


class AmbulanceRequestService(BaseService):
    """Service for ambulance request operations."""

    def __init__(
        self,
        db_session: AsyncSession,
        *,
        request_dao: AmbulanceRequestDAO | None = None,
        file_dao: RequestFileDAO | None = None,
        status_history_dao: RequestStatusHistoryDAO | None = None,
        incoming_fax_dao: IncomingFaxDAO | None = None,
        access_log_dao: RequestAccessLogDAO | None = None,
        s3_actions: S3Actions | None = None,
        ai_extraction_service: AIExtractionService | None = None,
        notification_service: NotificationService | None = None,
        user_dao: UserDAO | None = None,
        pdf_generator_service: PDFGeneratorService | None = None,
        call_sheet_service: CallSheetService | None = None,
        cms1500_generator_service: CMS1500GeneratorService | None = None,
        fax_service: FaxService | None = None,
        organization_dao: OrganizationDAO | None = None,
    ):
        """Initialize AmbulanceRequestService."""
        super().__init__(db_session)
        self._request_dao = request_dao or AmbulanceRequestDAO(db_session)
        self._file_dao = file_dao or RequestFileDAO(db_session)
        self._status_history_dao = (
            status_history_dao or RequestStatusHistoryDAO(db_session)
        )
        self._incoming_fax_dao = incoming_fax_dao or IncomingFaxDAO(db_session)
        self._access_log_dao = access_log_dao or RequestAccessLogDAO(
            db_session
        )
        self._organization_dao = organization_dao or OrganizationDAO(
            db_session
        )
        self._s3_actions = s3_actions or S3Actions()
        self._ai_extraction_service = (
            ai_extraction_service
            or AIExtractionService(s3_actions=self._s3_actions)
        )
        self._notification_service = (
            notification_service or NotificationService(db_session)
        )
        self._user_dao = user_dao or UserDAO(db_session)
        self._pdf_generator_service = (
            pdf_generator_service or PDFGeneratorService()
        )
        self._call_sheet_service = (
            call_sheet_service or CallSheetService()
        )
        self._cms1500_generator_service = (
            cms1500_generator_service or CMS1500GeneratorService()
        )
        self._fax_service = fax_service or FaxService(db_session)

    async def _log_access(
        self,
        *,
        request_id: int,
        user_id: int,
        action: PHIAccessAction,
    ) -> None:
        """Record a PHI access audit log entry.

        Distinct from RequestStatusHistory, which only tracks status
        *changes*: this tracks reads (viewing a request's detail, or
        downloading one of its generated documents). Commits
        immediately, since several of the call sites are otherwise
        read-only requests with no other commit to piggyback on.

        Failures here are logged but never raised - a failure to
        write the audit trail should not block access to data the
        caller has already been authorized to see.

        Args:
            request_id: ID of the request that was accessed.
            user_id: ID of the user who accessed it.
            action: What kind of access this was.

        """
        try:
            await self._access_log_dao.create(
                request_id=request_id,
                user_id=user_id,
                action=action,
            )
            await self._session.commit()
        except Exception:
            logger.exception(
                'Failed to record PHI access log (request=%s, action=%s)',
                request_id,
                action,
            )
            # A failed commit leaves the session's transaction aborted;
            # roll back so later queries on this session don't also fail.
            await self._session.rollback()

    async def upload_file(
        self,
        file: UploadFile,
        user_id: int,
        request_id: int | None = None,
    ) -> FileUploadResponseSchema:
        """Upload a file to S3 and create file record.

        File validation is handled by S3Actions (FileActionMixin).

        Args:
            file: Uploaded file.
            user_id: ID of the user uploading the file.
            request_id: Request to link the file to immediately. None
                (the default) leaves it unlinked, for the provider
                upload-then-submit flow where the request doesn't
                exist yet - see create_request, which links these
                later via RequestFileDAO.update_request_id.

        Returns:
            FileUploadResponseSchema: Uploaded file information.

        Raises:
            UnknownFiletypeException: If file type is not supported.
            IncorrectFileSizeException: If file size exceeds maximum allowed.

        """
        if not file.filename:
            raise AmbulanceRequestEmptyDocumentFileNameException

        # Read file content
        content = await file.read()
        file_size = len(content)

        if file_size == EMPTY_FILE_SIZE:
            raise AmbulanceRequestEmptyDocumentEmtpyException

        # Convert bytes to BytesIO for S3Actions
        file_obj = BytesIO(content)

        # Upload to S3 using S3Actions (validation happens inside)
        # S3Actions will validate file type and size using FileActionMixin
        s3_key, uploaded_content_type = self._s3_actions.upload_file(
            file_obj=file_obj,
            file_name=file.filename or 'unknown',
            file_size=file_size,
            declared_content_type=file.content_type,
            prefix=f'users/{user_id}/ambulance-requests',
        )

        # Use content_type determined by S3Actions
        request_file = await self._file_dao.create(
            request_id=request_id,
            uploaded_by_user_id=user_id,
            filename=file.filename or 'unknown',
            s3_key=s3_key,
            file_size=file_size,
            content_type=uploaded_content_type,
        )
        await self._session.flush()
        await self._session.commit()
        return FileUploadResponseSchema(
            id=request_file.id,
            filename=request_file.filename,
            file_size=request_file.file_size,
            content_type=request_file.content_type,
            file_url=self._s3_actions.get_presigned_url(
                s3_key,
                expires_in=self._s3_actions.S3_EXPIRATION_TIME,
                require_object=True,
            ),
        )

    async def _extract_s3_keys(
        self,
        *,
        files: list[UploadFile],
        user_id: int,
        request_id: int | None = None,
    ) -> list[FileUploadResponseSchema]:
        uploaded_files: list[FileUploadResponseSchema] = []
        errors: list[str] = []

        # Upload files
        for file in files:
            try:
                uploaded_file = await self.upload_file(
                    file=file, user_id=user_id, request_id=request_id
                )
                uploaded_files.append(uploaded_file)
            except (
                AmbulanceRequestEmptyDocumentFileNameException,
                AmbulanceRequestEmptyDocumentEmtpyException,
                UnknownFiletypeException,
                IncorrectFileSizeException,
            ) as e:
                errors.append(f'{file.filename or "Unknown file"}: {e.detail}')
            except Exception:
                logger.exception('Error uploading file %s', file.filename)
                errors.append(
                    f'{file.filename or "Unknown file"}: Failed to upload'
                )

        if errors:
            if not uploaded_files:
                # If all files failed, raise an exception
                raise AmbulanceRequestAllFilesUploadFailedException(
                    errors=errors
                )
            # If some files succeeded, log errors but continue
            logger.warning('Some files failed to upload: %s', '; '.join(errors))
        return uploaded_files

    async def upload_files(
        self,
        files: list[UploadFile],
        user_id: int,
    ) -> list[FileUploadResponseSchema]:
        """Uploads multiple files to S3 and creates corresponding db records.

        This method processes a batch of uploaded files, saving each
        valid file to cloud storage and registering it in the system.
        It delegates the actual upload logic and error aggregation
        to an internal helper method.

        Args:
            files (list[UploadFile]): A list of file objects
                received from the client request.
            user_id (int): The unique id of the user performing the upload.

        Returns:
            list[FileUploadResponseSchema]: A list of schema objects
                containing details for all successfully uploaded files.

        Raises:
            AmbulanceRequestAllFilesUploadFailedException: If every file
                in the provided list fails to upload due to validation
                or storage errors.

        """
        return await self._extract_s3_keys(files=files, user_id=user_id)

    async def attach_document_to_request(
        self,
        *,
        request_id: int,
        files: list[UploadFile],
        uploaded_by_user_id: int,
    ) -> list[FileUploadResponseSchema]:
        """Attach one or more documents directly to an existing request.

        For an admin filling a gap in a request's paperwork - most
        often a fax-originated draft whose referral fax didn't include
        everything needed, or an admin covering for an upload a
        provider missed - rather than the provider's own upload-then-
        submit flow (upload_files), which uploads unlinked and links
        the files once the request itself is created.

        Args:
            request_id: Request to attach the documents to.
            files: List of files (PDF, DOC, DOCX, XLS, XLSX).
            uploaded_by_user_id: ID of the admin attaching the files.

        Returns:
            list[FileUploadResponseSchema]: Uploaded files info.

        Raises:
            AmbulanceRequestNotFoundException: If the request does not
                exist.
            AmbulanceRequestAllFilesUploadFailedException: If every
                file failed to upload due to validation or storage
                errors.

        """
        request = await self._request_dao.get_by_id(request_id)
        if not request:
            raise AmbulanceRequestNotFoundException

        return await self._extract_s3_keys(
            files=files,
            user_id=uploaded_by_user_id,
            request_id=request_id,
        )

    @staticmethod
    def _build_draft_request_kwargs(
        extracted: ExtractedTransportationData,
        *,
        user_id: int,
    ) -> dict[str, Any]:
        """Build AmbulanceRequestDAO.create() kwargs from extracted data.

        Fills in placeholder defaults for required fields the AI could
        not extract, so a draft can always be created for review rather
        than blocking on missing data.

        Args:
            extracted: Structured data extracted by the AI service.
            user_id: ID of the user the draft request is attributed to.

        Returns:
            dict: Keyword arguments for AmbulanceRequestDAO.create().

        """
        today = datetime.now(UTC).date()
        return {
            'user_id': user_id,
            'transportation_type': extracted.transportation_type
            or TransportationType.AMBULANCE,
            'patient_first_name': extracted.patient_first_name or 'Unknown',
            'patient_last_name': extracted.patient_last_name or 'Unknown',
            'patient_date_of_birth': (
                extracted.patient_date_of_birth or PLACEHOLDER_PATIENT_DOB
            ),
            'patient_id': extracted.patient_id or 'TBD',
            'date_of_transport': extracted.date_of_transport or today,
            'time_of_transport': extracted.time_of_transport or time(12, 0),
            'pickup_address': extracted.pickup_address or 'Pending',
            'destination_address': extracted.destination_address or 'Pending',
            'primary_diagnosis': extracted.primary_diagnosis,
            'medical_justification': extracted.medical_justification,
            'form_number': extracted.form_number,
            'status': RequestStatus.DRAFT,
            'ambulatory_status': extracted.ambulatory_status,
            'oxygen_required': extracted.oxygen_required,
            'ai_accuracy': extracted.confidence_score,
            'ordering_physician': extracted.ordering_physician,
            'physician_phone': extracted.physician_phone,
            'ordering_physician_npi': extracted.ordering_physician_npi,
            'patient_sex': extracted.patient_sex,
            'insurance_type': extracted.insurance_type,
            'insurance_payer_name': extracted.insurance_payer_name,
            'insured_id_number': extracted.insured_id_number,
            'insured_name': extracted.insured_name,
            'patient_relationship_to_insured': (
                extracted.patient_relationship_to_insured
            ),
            'number_of_trips': extracted.number_of_trips,
            'authorization_start_date': extracted.authorization_start_date,
        }

    async def create_request_with_extraction(
        self, request_data: CreateAmbulanceRequestParseSchema, user_id: int
    ) -> FileUploadWithExtractionResponseSchema:
        """Validates file IDs, performs extraction, creates draft request.

        This method checks that all requested files exist in the database
        and are not already linked to another ambulance request.
        If validation passes, it retrieves the corresponding S3 keys
        and delegates processing to the AI extraction service.
        A draft request is created with status DRAFT and linked to the files.

        Args:
            request_data (CreateAmbulanceRequestParseSchema): Schema containing
                the list of file IDs to be processed.
            user_id (int): The ID of the user initiating the extraction request.

        Returns:
            FileUploadWithExtractionResponseSchema: Schema with request ID
                and structured data extracted from documents by AI.

        Raises:
            AmbulanceRequestInvalidFileIdsException: If one or more
                provided file IDs do not exist in the database.
            AmbulanceRequestFilesAlreadyLinkedException: If one or more
                files are
                already associated with an existing ambulance request.

        """
        file_records: list[RequestFile] = await self._file_dao.get_by_ids(
            request_data.file_ids,
            uploaded_by_user_id=user_id,
        )
        # Matches file_records by id for better perf
        file_records_by_id = {
            file_record.id: file_record for file_record in file_records
        }
        # Validate files and check if they're already linked to a request
        file_s3_keys: list[str] = []
        invalid_file_ids: list[int] = []
        linked_file_ids: list[int] = []
        for file_id in request_data.file_ids:
            file_record = file_records_by_id.get(file_id)
            if not file_record:  # File not found
                invalid_file_ids.append(file_id)
            elif file_record.request_id is not None:  # Already linked
                linked_file_ids.append(file_id)
            else:  # Eligible for extraction
                file_s3_keys.append(file_record.s3_key)
        # Validate that all files were found
        if invalid_file_ids:
            raise AmbulanceRequestInvalidFileIdsException(
                invalid_file_ids=invalid_file_ids
            )
        # Check if any files are already linked to a request
        if linked_file_ids:
            raise AmbulanceRequestFilesAlreadyLinkedException
        ai_response: AIExtractionResponse = (
            await self._ai_extraction_service.extract_data_from_files(
                file_s3_keys=file_s3_keys,
                user_id=user_id,
            )
        )
        extracted = ai_response.extracted_data

        # Create draft request with extracted data, using placeholder
        # defaults for required fields the AI could not extract.
        draft_request = await self._request_dao.create(
            **self._build_draft_request_kwargs(extracted, user_id=user_id)
        )
        await self._session.flush()

        # Link files to draft request
        for file_id in request_data.file_ids:
            await self._file_dao.update_request_id(
                file_id=file_id,
                request_id=draft_request.id,
                uploaded_by_user_id=user_id,
            )
        await self._session.commit()
        await self._session.refresh(draft_request)

        # Get completion status
        completion_status = await self.get_completion_status(
            request=draft_request
        )

        return FileUploadWithExtractionResponseSchema(
            request_id=draft_request.id,
            extracted_data=ai_response.extracted_data,
            completion_status=completion_status,
        )

    async def _resolve_fax_intake_admin(self) -> User | None:
        """Resolve the admin user who owns auto-drafted fax requests.

        Prefers the admin configured via
        RINGCENTRAL_FAX_INTAKE_ADMIN_EMAIL, so ownership of these
        system-initiated drafts is a deliberate choice rather than
        whichever admin account happens to be newest. Falls back to
        the most recently created admin if unconfigured, or if the
        configured email doesn't resolve to an active admin.

        Returns:
            User | None: The resolved admin, or None if no admin
                account exists at all.

        """
        configured_email = settings.ringcentral_settings.FAX_INTAKE_ADMIN_EMAIL
        if configured_email:
            user = await self._user_dao.get_by_email(configured_email)
            if user and user.role == UserRole.ADMIN and user.is_active:
                return user
            logger.warning(
                'Configured fax intake admin (%s) not found or not an '
                'active admin; falling back to the most recently '
                'created admin',
                configured_email,
            )

        admins = await self._user_dao.get_all_admins(limit=1)
        return admins[0] if admins else None

    async def create_draft_request_from_fax(
        self,
        fax_id: int,
    ) -> AmbulanceRequest | None:
        """Auto-create a draft ambulance request from an inbound fax.

        Runs the AI extractor against the fax's stored document and, on
        a successful extraction, creates a DRAFT request and links the
        fax to it - the automated counterpart to the manual "upload
        files, then create_request_with_extraction" flow, triggered by
        the fax webhook instead of a human upload.

        A fax from Novitas's own fax number is never run through this
        - it's Novitas's response to a request already submitted
        (an approval, denial, UTN notice, or request for more info),
        not a new patient referral, and extracting "patient info" from
        a determination letter would create a bogus draft. Novitas
        exposes no API to parse its content, so (as with
        NovitasStatus generally) matching it to the right existing
        request and recording the outcome is left for an admin to do
        by hand; this only ensures the fax is held for that instead of
        being misprocessed as a new referral.

        Only processes faxes still at RECEIVED, so this is safe to call
        more than once for the same fax_id (e.g. a retried Celery task
        delivery): a fax already moved past RECEIVED by an earlier call
        is left untouched.

        Args:
            fax_id: ID of the inbound fax to process.

        Returns:
            AmbulanceRequest | None: The created draft, or None if the
                fax was not eligible for processing, is a Novitas
                response awaiting manual linking, no admin user exists
                to own the draft, or extraction did not succeed (in
                each case the fax is marked UNRESOLVED for manual
                review).

        Raises:
            Exception: Re-raises whatever error occurred during or
                after extraction, after marking the fax UNRESOLVED so
                it isn't left stuck at PROCESSING.

        """
        fax = await self._incoming_fax_dao.get_by_id(fax_id)
        if not fax or fax.status != FaxStatus.RECEIVED or not fax.s3_key:
            logger.info(
                'Fax %s not eligible for auto-processing (status=%s)',
                fax_id,
                fax.status if fax else 'not found',
            )
            return None

        novitas_fax_number = settings.ringcentral_settings.NOVITAS_FAX_NUMBER
        if novitas_fax_number and _normalize_fax_number(
            fax.from_number
        ) == _normalize_fax_number(novitas_fax_number):
            logger.info(
                'Fax %s is from Novitas (%s) - likely a response to an '
                'existing submission, not a new referral. Holding for '
                'manual review/linking rather than auto-drafting',
                fax_id,
                fax.from_number,
            )
            claimed = await self._incoming_fax_dao.claim_from_received(
                fax_id=fax_id, new_status=FaxStatus.UNRESOLVED
            )
            if claimed:
                await self._session.commit()
            else:
                await self._session.rollback()
            return None

        # Checkpoint the PROCESSING transition immediately so the fax
        # doesn't sit at RECEIVED (and look un-picked-up) while the AI
        # extraction call, which can take a while, is in flight. This is
        # also the concurrency guard: claim_from_received only succeeds
        # for one caller if this fax is picked up twice (e.g. a Celery
        # redelivery racing the still-running first attempt), so only
        # one draft request is ever created for a given fax.
        claimed_fax = await self._incoming_fax_dao.claim_from_received(
            fax_id=fax_id, new_status=FaxStatus.PROCESSING
        )
        if not claimed_fax:
            logger.info(
                'Fax %s was already claimed for processing by a '
                'concurrent call; skipping',
                fax_id,
            )
            await self._session.rollback()
            return None
        await self._session.commit()
        fax = claimed_fax
        # s3_key was already confirmed non-empty by the eligibility
        # check above; claiming doesn't touch it, but it's a fresh
        # row fetch mypy can't narrow through.
        assert fax.s3_key  # noqa: S101

        owning_user = await self._resolve_fax_intake_admin()
        if not owning_user:
            logger.error(
                'No admin user exists to own auto-created draft for fax %s',
                fax_id,
            )
            await self._incoming_fax_dao.update_status(
                fax_id=fax_id, status=FaxStatus.UNRESOLVED
            )
            await self._session.commit()
            return None

        try:
            ai_response = (
                await self._ai_extraction_service.extract_data_from_files(
                    file_s3_keys=[fax.s3_key],
                )
            )
            extraction_status = (ai_response.extraction_metadata or {}).get(
                'status'
            )
            if extraction_status != 'success':
                logger.warning(
                    'AI extraction did not succeed for fax %s (%s), '
                    'marking unresolved',
                    fax_id,
                    extraction_status,
                )
                await self._incoming_fax_dao.update_status(
                    fax_id=fax_id, status=FaxStatus.UNRESOLVED
                )
                await self._session.commit()
                return None

            draft_request = await self._request_dao.create(
                **self._build_draft_request_kwargs(
                    ai_response.extracted_data, user_id=owning_user.id
                )
            )
            await self._session.flush()
            await self._fax_service.link_fax_to_request(
                fax_id=fax_id,
                request_id=draft_request.id,
                matched_by_user_id=None,
            )
            # The fax's own document is the patient's referral paperwork
            # and typically the only evidence of medical necessity this
            # draft has - register it as a RequestFile so the submission
            # gate's document check (which only looks at RequestFile rows,
            # not at IncomingFax) can actually find it, instead of
            # requiring someone to re-upload the same fax by hand before
            # the request can ever be submitted.
            await self._file_dao.create(
                request_id=draft_request.id,
                uploaded_by_user_id=owning_user.id,
                filename=f'fax-{fax_id}{_fax_file_extension(fax.content_type)}',
                s3_key=fax.s3_key,
                file_size=fax.file_size or 0,
                content_type=fax.content_type or 'application/pdf',
            )
            await self._session.flush()
            await self._session.refresh(draft_request)
            await self._session.commit()
        except Exception:
            # PROCESSING was already committed above so the fax doesn't
            # sit at RECEIVED while extraction is in flight - but that
            # means a failure here (AI service error, DB error while
            # creating the draft, etc.) would otherwise leave the fax
            # stuck at PROCESSING forever: create_draft_request_from_fax
            # only ever picks up faxes still at RECEIVED, so nothing -
            # automatic retry or manual action - could ever process it
            # again. Fall back to UNRESOLVED instead, same as every
            # other "couldn't auto-draft this" case, so it's recoverable
            # via manual review.
            logger.exception(
                'Fax %s auto-processing failed after entering '
                'PROCESSING; marking unresolved instead of leaving it '
                'stuck',
                fax_id,
            )
            await self._session.rollback()
            await self._incoming_fax_dao.update_status(
                fax_id=fax_id, status=FaxStatus.UNRESOLVED
            )
            await self._session.commit()
            raise

        logger.info(
            'Auto-created draft request %s from fax %s',
            draft_request.id,
            fax_id,
        )
        return draft_request

    async def retry_draft_from_fax(
        self,
        fax_id: int,
    ) -> AmbulanceRequest | None:
        """Manually retry automatic draft creation for an unresolved fax.

        create_draft_request_from_fax only ever picks up faxes still
        at RECEIVED, so a fax that already fell through to UNRESOLVED
        (failed extraction, no admin to own the draft, or an
        unexpected error) is never looked at again on its own - an
        admin triggers this from the fax inbox once they've addressed
        whatever caused that (e.g. the AI extraction service was
        down), instead of re-keying the referral by hand.

        Args:
            fax_id: ID of the unresolved fax to retry.

        Returns:
            AmbulanceRequest | None: The created draft, or None if
                extraction still didn't succeed this time (the fax is
                left at UNRESOLVED again, same as the original
                auto-processing attempt).

        Raises:
            FaxNotFoundException: If the fax does not exist.
            FaxNotRetryableException: If the fax is not currently
                UNRESOLVED (e.g. already retried concurrently, already
                linked to a request, or still mid-auto-processing).

        """
        fax = await self._incoming_fax_dao.get_by_id(fax_id)
        if not fax:
            raise FaxNotFoundException

        if fax.status != FaxStatus.UNRESOLVED:
            raise FaxNotRetryableException

        reclaimed = await self._incoming_fax_dao.reclaim_for_retry(
            fax_id=fax_id
        )
        if not reclaimed:
            await self._session.rollback()
            raise FaxNotRetryableException
        await self._session.commit()

        return await self.create_draft_request_from_fax(fax_id)

    async def reprocess_fax(self, fax_id: int) -> AmbulanceRequest | None:
        """Manually reprocess a fax stuck at FAILED or PROCESSING.

        Unlike retry_draft_from_fax (UNRESOLVED only - a document
        exists but auto-drafting didn't produce a result), this covers
        the two states that mean the fax never got a fair first
        attempt: FAILED (RingCentral timeout/error before any document
        was ever stored) and PROCESSING (a worker died mid-auto-draft,
        leaving it claimed forever since nothing else looks at a fax
        in that state again). An admin triggers this after confirming
        whatever caused it is resolved (and, for PROCESSING, that
        nothing is actually still running).

        Args:
            fax_id: ID of the FAILED or PROCESSING fax to reprocess.

        Returns:
            AmbulanceRequest | None: The created draft, or None if
                extraction still didn't succeed (same as
                create_draft_request_from_fax) - including when the
                FAILED retry itself failed again, leaving the fax at
                FAILED rather than RECEIVED.

        Raises:
            FaxNotFoundException: If the fax does not exist.
            FaxNotRetryableException: If the fax is not currently
                FAILED or PROCESSING.

        """
        fax = await self._incoming_fax_dao.get_by_id(fax_id)
        if not fax:
            raise FaxNotFoundException

        if fax.status == FaxStatus.FAILED:
            await self._fax_service.reprocess_failed_fax(fax_id)
        elif fax.status == FaxStatus.PROCESSING:
            await self._fax_service.reprocess_stuck_fax(fax_id)
        else:
            raise FaxNotRetryableException

        return await self.create_draft_request_from_fax(fax_id)

    async def create_request(  # noqa: C901,PLR0912, PLR0915
        self,
        user: User,
        request_data: CreateAmbulanceRequestSchema,
    ) -> AmbulanceRequestResponseSchema:
        """Update draft request and submit it.

        A draft can be submitted by the provider who owns it, or by any
        admin - the latter is required for a fax-originated draft,
        which is owned by the system's resolved fax-intake admin
        account (see create_draft_request_from_fax) rather than by any
        provider, so without an admin override no one could ever
        submit it.

        Args:
            user: The user submitting the request - either the
                provider who owns the draft, or any admin.
            request_data: Request data with request_id of draft to update.

        Returns:
            AmbulanceRequestResponseSchema: Updated and submitted request.

        """
        user_id = user.id
        # Get existing draft request
        request = await self._request_dao.get_by_id(
            request_id=request_data.request_id,
        )
        if not request:
            raise AmbulanceRequestNotFoundException
        if request.user_id != user_id and user.role != UserRole.ADMIN:
            raise AmbulanceRequestPermissionException
        if request.status != RequestStatus.DRAFT:
            raise AmbulanceRequestInvalidStatusException(  # noqa: TRY003
                'Request is not in DRAFT status'
            )

        # Apply request body to request object BEFORE completion check,
        # so get_completion_status evaluates the data we are about to submit.
        # Use request_data attributes directly (already validated by FastAPI).
        request.transportation_type = request_data.transportation_type
        request.patient_first_name = request_data.patient_first_name
        request.patient_last_name = request_data.patient_last_name
        request.patient_date_of_birth = request_data.patient_date_of_birth
        request.patient_id = request_data.patient_id
        request.date_of_transport = request_data.date_of_transport
        request.time_of_transport = request_data.time_of_transport
        request.pickup_address = request_data.pickup_address
        request.destination_address = request_data.destination_address
        request.oxygen_required = request_data.oxygen_required
        if request_data.primary_diagnosis is not None:
            request.primary_diagnosis = request_data.primary_diagnosis
        if request_data.medical_justification is not None:
            request.medical_justification = request_data.medical_justification
        if request_data.form_number is not None:
            request.form_number = request_data.form_number
        if request_data.ambulatory_status is not None:
            request.ambulatory_status = request_data.ambulatory_status
        if request_data.ordering_physician is not None:
            request.ordering_physician = request_data.ordering_physician
        if request_data.physician_phone is not None:
            request.physician_phone = request_data.physician_phone
        if request_data.ordering_physician_npi is not None:
            request.ordering_physician_npi = (
                request_data.ordering_physician_npi
            )
        if request_data.patient_sex is not None:
            request.patient_sex = request_data.patient_sex
        if request_data.insurance_type is not None:
            request.insurance_type = request_data.insurance_type
        if request_data.insurance_payer_name is not None:
            request.insurance_payer_name = (
                request_data.insurance_payer_name
            )
        if request_data.insured_id_number is not None:
            request.insured_id_number = request_data.insured_id_number
        if request_data.insured_name is not None:
            request.insured_name = request_data.insured_name
        if request_data.patient_relationship_to_insured is not None:
            request.patient_relationship_to_insured = (
                request_data.patient_relationship_to_insured
            )
        if request_data.number_of_trips is not None:
            request.number_of_trips = request_data.number_of_trips
        if request_data.authorization_start_date is not None:
            request.authorization_start_date = (
                request_data.authorization_start_date
            )
        if request_data.procedure_code is not None:
            request.procedure_code = request_data.procedure_code

        # Check if request can be submitted (uses request state we just set)
        completion_status = await self.get_completion_status(request=request)
        if not completion_status.can_submit:
            missing_items = (
                completion_status.missing_fields
                + completion_status.missing_documents
            )
            missing_names = ', '.join([item.name for item in missing_items])
            logger.warning(
                'Request %s submission rejected - missing required items: '
                '%s',
                request.id,
                missing_names,
            )
            raise AmbulanceRequestInvalidStatusException(  # noqa: TRY003
                f'Cannot submit request. Missing required items: '
                f'{missing_names}.'
            )

        # status is always updated to SUBMITTED
        request.status = RequestStatus.SUBMITTED
        await self._session.flush()

        # Link any additional files provided in request_data. Scoped to
        # files uploaded_by_user_id == user_id and either unlinked or
        # already linked to this same request - otherwise any
        # authenticated user could reassign an arbitrary file_id,
        # including one already attached to another user's request,
        # onto their own.
        #
        # A file already linked to this same request is expected, not
        # an error: create_request_with_extraction links the uploaded
        # files to the draft immediately, at extraction time, well
        # before this final submit - and the frontend's submit payload
        # always re-sends those same file_ids. Treating "already
        # linked to someone else's request" as the only invalid case
        # (rather than "linked to anything at all") was missing here,
        # which made every extraction-based submission fail with
        # AmbulanceRequestInvalidFileIdsException, deterministically,
        # every time.
        if request_data.file_ids:
            owned_files = await self._file_dao.get_by_ids(
                request_data.file_ids,
                uploaded_by_user_id=user_id,
            )
            owned_files_by_id = {
                file_record.id: file_record for file_record in owned_files
            }
            invalid_file_ids = [
                file_id
                for file_id in request_data.file_ids
                if file_id not in owned_files_by_id
                or owned_files_by_id[file_id].request_id
                not in (None, request.id)
            ]
            if invalid_file_ids:
                raise AmbulanceRequestInvalidFileIdsException(
                    invalid_file_ids=invalid_file_ids
                )
            unlinked_file_ids = {
                file_id
                for file_id, file_record in owned_files_by_id.items()
                if file_record.request_id is None
            }
            for file_id in unlinked_file_ids:
                await self._file_dao.update_request_id(
                    file_id=file_id,
                    request_id=request.id,
                    uploaded_by_user_id=user_id,
                )

        await self._status_history_dao.create(
            request_id=request.id,
            status=RequestStatus.SUBMITTED,
            notes='Request submitted',
        )
        await self._session.flush()

        # Create notifications for all admins about the new submitted request
        try:
            admin_users = await self._user_dao.get_all(
                roles=[UserRole.ADMIN],
                limit=DEFAULT_ADMIN_LIMIT,  # Get all admins
            )
            for admin in admin_users:
                try:
                    await self._notification_service.create_status_update_notification(  # noqa: E501
                        user_id=admin.id,
                        request_id=request.id,
                        status_message=f'New request #{request.id}'
                        f' has been submitted for review',
                    )
                except Exception:
                    logger.exception(
                        'Failed to create notification for '
                        'admin %s about request %s',
                        admin.id,
                        request.id,
                    )
        except Exception:
            logger.exception(
                'Failed to create notifications for admins about request %s',
                request.id,
            )

        await self._session.commit()
        await self._session.refresh(request)
        return AmbulanceRequestResponseSchema.model_validate(request)

    async def get_request_by_id(
        self,
        user: User,
        request_id: int,
    ) -> RequestWithStatusHistorySchema | AdminRequestWithStatusHistorySchema:
        """Get request by id.

        Args:
            request_id: Request ID.
            user: User.

        Returns:
            RequestWithStatusHistorySchema: Request information.

        Raises:
            ValueError: If request not found.

        """
        request = await self._request_dao.get_by_id(
            request_id=request_id,
        )
        if not request:
            raise AmbulanceRequestNotFoundException
        # User can see his own requests, or all if he is an admin
        is_admin = user.role == UserRole.ADMIN
        if request.user_id != user.id and not is_admin:
            raise AmbulanceRequestPermissionException

        await self._log_access(
            request_id=request_id,
            user_id=user.id,
            action=PHIAccessAction.VIEW,
        )
        # _log_access rolls back the session on failure (by design - a
        # failed audit write must not block access to data the caller
        # is already authorized to see), which expires every object
        # already loaded on it, request included. Refreshing here
        # avoids a MissingGreenlet crash the next time this method
        # touches request.* below - is_admin was captured above
        # specifically so user.role doesn't have the same problem.
        # Best-effort: a request object that was never actually
        # persisted (as in some unit tests) can't be refreshed either,
        # but that was already the pre-existing behavior for such
        # tests before this fix, not a new failure mode.
        with contextlib.suppress(Exception):
            await self._session.refresh(request)

        # If admin opens SUBMITTED request for the first time, change to PENDING
        if is_admin and request.status == RequestStatus.SUBMITTED:
            # Check if request was ever in PENDING status
            status_history = await self._status_history_dao.get_by_request_id(
                request_id=request_id
            )
            has_been_pending = any(
                entry.status == RequestStatus.PENDING
                for entry in status_history
            )
            if not has_been_pending:
                request.status = RequestStatus.PENDING
                await self._session.flush()
                await self._status_history_dao.create(
                    request_id=request_id,
                    status=RequestStatus.PENDING,
                    notes='Request opened by admin for review',
                )
                await self._session.flush()
                # Create notification for the request owner
                try:
                    await self._notification_service.create_status_update_notification(  # noqa: E501
                        user_id=request.user_id,
                        request_id=request_id,
                        status_message=f'Request #{request_id} is now under review',  # noqa: E501
                        # TODO: Move it to some constants
                    )
                except Exception:
                    logger.exception(
                        'Failed to create notification for pending request %s',
                        request_id,
                    )
                await self._session.commit()
                await self._session.refresh(request)

        # Get files and generate presigned URLs
        files = await self._file_dao.get_by_request_id(request_id=request_id)
        logger.info(
            'Found %s files for request %s. File details: %s',
            len(files),
            request_id,
            [
                {'id': f.id, 'request_id': f.request_id, 'filename': f.filename}
                for f in files
            ],
        )
        documents = []
        for file in files:
            try:
                download_url = self._s3_actions.get_presigned_url(
                    key=file.s3_key,
                    expires_in=PRESIGNED_URL_EXPIRATION,
                )
                documents.append(
                    RequestDocumentSchema(
                        id=file.id,
                        filename=file.filename,
                        file_size=file.file_size,
                        content_type=file.content_type,
                        download_url=download_url,
                    )
                )
            except Exception:
                logger.exception(
                    'Failed to generate presigned URL for file %s', file.id
                )
                documents.append(
                    RequestDocumentSchema(
                        id=file.id,
                        filename=file.filename,
                        file_size=file.file_size,
                        content_type=file.content_type,
                        download_url='',
                    )
                )

        # Get completion status
        completion_status = await self.get_completion_status(request=request)

        # Get status history
        status_history = await self._status_history_dao.get_by_request_id(
            request_id=request_id
        )
        status_history_schemas = [
            RequestStatusHistoryResponseSchema.model_validate(entry)
            for entry in status_history
        ]

        # Return different schemas based on user role
        if is_admin:
            return AdminRequestWithStatusHistorySchema(
                id=request.id,
                user_id=request.user_id,
                transportation_type=request.transportation_type,
                patient_first_name=request.patient_first_name,
                patient_last_name=request.patient_last_name,
                patient_date_of_birth=request.patient_date_of_birth,
                patient_id=request.patient_id,
                date_of_transport=request.date_of_transport,
                time_of_transport=request.time_of_transport,
                pickup_address=request.pickup_address,
                destination_address=request.destination_address,
                primary_diagnosis=request.primary_diagnosis,
                medical_justification=request.medical_justification,
                status=request.status,
                form_number=request.form_number,
                reviewer_id=request.reviewer_id,
                ambulatory_status=request.ambulatory_status,
                oxygen_required=request.oxygen_required,
                ai_accuracy=float(request.ai_accuracy)
                if request.ai_accuracy
                else None,
                ordering_physician=request.ordering_physician,
                physician_phone=request.physician_phone,
                ordering_physician_npi=request.ordering_physician_npi,
                patient_sex=request.patient_sex,
                insurance_type=request.insurance_type,
                insurance_payer_name=request.insurance_payer_name,
                insured_id_number=request.insured_id_number,
                insured_name=request.insured_name,
                patient_relationship_to_insured=(
                    request.patient_relationship_to_insured
                ),
                denial_reason=request.denial_reason,
                denial_notes=request.denial_notes,
                utn=request.utn,
                novitas_status=request.novitas_status,
                novitas_submitted_at=request.novitas_submitted_at,
                call_sheet_data=request.call_sheet_data,
                number_of_trips=request.number_of_trips,
                authorization_start_date=request.authorization_start_date,
                procedure_code=request.procedure_code,
                created_at=request.created_at,
                updated_at=request.updated_at,
                status_history=status_history_schemas,
                documents=documents,
                completion_status=completion_status,
            )
        return RequestWithStatusHistorySchema(
            id=request.id,
            user_id=request.user_id,
            patient_first_name=request.patient_first_name,
            patient_last_name=request.patient_last_name,
            primary_diagnosis=request.primary_diagnosis,
            status=request.status,
            pickup_address=request.pickup_address,
            destination_address=request.destination_address,
            transportation_type=request.transportation_type,
            patient_id=request.patient_id,
            form_number=request.form_number,
            utn=request.utn,
            novitas_status=request.novitas_status,
            novitas_submitted_at=request.novitas_submitted_at,
            call_sheet_data=request.call_sheet_data,
            number_of_trips=request.number_of_trips,
            authorization_start_date=request.authorization_start_date,
            procedure_code=request.procedure_code,
            created_at=request.created_at,
            updated_at=request.updated_at,
            status_history=status_history_schemas,
            documents=documents,
            completion_status=completion_status,
        )

    async def get_all_requests(
        self,
        user: User,
        *,
        page: int = 1,
        limit: int = 8,
        search: str | None = None,
        status: RequestStatus | None = None,
        days: int | None = None,
    ) -> tuple[
        list[AmbulanceRequestResponseSchema],
        int,
        int,
        int,
        int,
    ]:
        """Get all requests for a user with pagination.

        Admin users see all requests in the system.
        Provider users see only their own requests.
        Status history is always included.

        Args:
            user: User object with role information.
            page: Page number (1-based).
            limit: Number of items per page.
            search: Search term for patient name or ID.
            status: Request status to filter by.
            days: Number of days to filter by (from today).

        Returns:
            tuple containing:
                - List of requests.
                - Total count of requests.
                - Current page number.
                - Total number of pages.

        """
        offset = (page - 1) * limit
        requests: list[AmbulanceRequest] = []
        total: int = 0

        match user.role:
            case UserRole.ADMIN:
                # Admin can see all requests except DRAFT
                total = await self._request_dao.count_all(
                    search=search, status=status, days=days
                )
                requests = await self._request_dao.get_all(
                    offset=offset,
                    limit=limit,
                    search=search,
                    status=status,
                    days=days,
                )
            case _:
                # Provider can see only their own requests
                total = await self._request_dao.count_by_user_id(
                    user_id=user.id,
                    search=search,
                    status=status,
                    days=days,
                )
                requests = await self._request_dao.get_by_user_id(
                    user_id=user.id,
                    offset=offset,
                    limit=limit,
                    search=search,
                    status=status,
                    days=days,
                )

        total_pages = (
            (total + limit - 1) // limit if total > MIN_TOTAL_COUNT else 1
        )
        showing = len(requests)

        return (
            [
                AmbulanceRequestResponseSchema.model_validate(req)
                for req in requests
            ],
            total,
            page,
            total_pages,
            showing,
        )

    async def get_request_status_history(
        self,
        request_id: int,
    ) -> list[RequestStatusHistoryResponseSchema]:
        """Get status history for a request.

        Args:
            request_id: Request ID.

        Returns:
            list[RequestStatusHistoryResponseSchema]: Status history.

        """
        history = await self._status_history_dao.get_by_request_id(
            request_id=request_id
        )
        return [
            RequestStatusHistoryResponseSchema.model_validate(entry)
            for entry in history
        ]

    async def search_by_patient_id_and_name(
        self,
        *,
        user: User,
        patient_id: str | None = None,
        patient_name: str | None = None,
    ) -> list[int]:
        """Search request IDs by patient ID and/or name.

        Admin users see all matching requests.
        Provider users see only their own matching requests.

        Args:
            user: User object with role information.
            patient_id: Optional patient ID to search for.
            patient_name: Optional patient name to search for.

        Returns:
            List of request IDs matching the criteria.

        """
        user_id = None if user.role == UserRole.ADMIN else user.id
        return await self._request_dao.search_by_patient_id_and_name(
            patient_id=patient_id,
            patient_name=patient_name,
            user_id=user_id,
        )

    async def get_completion_status(  # noqa: PLR0912, PLR0915, C901
        self,
        request: AmbulanceRequest,
    ) -> CompletionStatusSchema:
        """Check completion status of a request.

        Validates required fields and documents to determine if request
        can be submitted.

        Args:
            request: AmbulanceRequest to check.

        Returns:
            CompletionStatusSchema: Completion status with details.

        """
        required_fields: list[CompletionStatusItem] = []
        required_documents: list[CompletionStatusItem] = []

        # Check required fields
        # Basic patient information
        if (
            not request.patient_first_name
            or request.patient_first_name == PLACEHOLDER_PATIENT_NAME
        ):
            required_fields.append(
                CompletionStatusItem(
                    name='Patient First Name',
                    status=CompletionStatus.MISSING,
                    message='Patient first name is required',
                )
            )
        elif len(request.patient_first_name.strip()) < MIN_NAME_LENGTH:
            required_fields.append(
                CompletionStatusItem(
                    name='Patient First Name',
                    status=CompletionStatus.INCOMPLETE,
                    message='Patient first name must be at least 3 characters',
                )
            )
        else:
            required_fields.append(
                CompletionStatusItem(
                    name='Patient First Name',
                    status=CompletionStatus.COMPLETE,
                )
            )

        if (
            not request.patient_last_name
            or request.patient_last_name == PLACEHOLDER_PATIENT_NAME
        ):
            required_fields.append(
                CompletionStatusItem(
                    name='Patient Last Name',
                    status=CompletionStatus.MISSING,
                    message='Patient last name is required',
                )
            )
        elif len(request.patient_last_name.strip()) < MIN_NAME_LENGTH:
            required_fields.append(
                CompletionStatusItem(
                    name='Patient Last Name',
                    status=CompletionStatus.INCOMPLETE,
                    message='Patient last name must be at least 3 characters',
                )
            )
        else:
            required_fields.append(
                CompletionStatusItem(
                    name='Patient Last Name',
                    status=CompletionStatus.COMPLETE,
                )
            )

        if (
            not request.patient_id
            or request.patient_id == PLACEHOLDER_PATIENT_ID
        ):
            required_fields.append(
                CompletionStatusItem(
                    name='Patient ID',
                    status=CompletionStatus.MISSING,
                    message=(
                        'Patient Medicare Beneficiary Identifier (MBI) '
                        'is required'
                    ),
                )
            )
        else:
            required_fields.append(
                CompletionStatusItem(
                    name='Patient ID',
                    status=CompletionStatus.COMPLETE,
                )
            )

        if (
            not request.patient_date_of_birth
            or request.patient_date_of_birth == PLACEHOLDER_PATIENT_DOB
        ):
            required_fields.append(
                CompletionStatusItem(
                    name='Patient Date of Birth',
                    status=CompletionStatus.MISSING,
                    message='Patient date of birth is required',
                )
            )
        else:
            required_fields.append(
                CompletionStatusItem(
                    name='Patient Date of Birth',
                    status=CompletionStatus.COMPLETE,
                )
            )

        if not request.pickup_address or request.pickup_address == 'Pending':
            required_fields.append(
                CompletionStatusItem(
                    name='Pickup Address',
                    status=CompletionStatus.MISSING,
                    message='Pickup address is required',
                )
            )
        elif len(request.pickup_address.strip()) < MIN_ADDRESS_LENGTH:
            required_fields.append(
                CompletionStatusItem(
                    name='Pickup Address',
                    status=CompletionStatus.INCOMPLETE,
                    message='Pickup address must be at least 5 characters',
                )
            )
        else:
            required_fields.append(
                CompletionStatusItem(
                    name='Pickup Address',
                    status=CompletionStatus.COMPLETE,
                )
            )

        if (
            not request.destination_address
            or request.destination_address == 'Pending'
        ):
            required_fields.append(
                CompletionStatusItem(
                    name='Destination Address',
                    status=CompletionStatus.MISSING,
                    message='Destination address is required',
                )
            )
        elif len(request.destination_address.strip()) < MIN_ADDRESS_LENGTH:
            required_fields.append(
                CompletionStatusItem(
                    name='Destination Address',
                    status=CompletionStatus.INCOMPLETE,
                    message='Destination address must be at least 5 characters',
                )
            )
        else:
            required_fields.append(
                CompletionStatusItem(
                    name='Destination Address',
                    status=CompletionStatus.COMPLETE,
                )
            )

        if not request.ordering_physician_npi:
            required_fields.append(
                CompletionStatusItem(
                    name='Ordering Physician NPI',
                    status=CompletionStatus.MISSING,
                    message=(
                        "The ordering/referring physician's NPI is "
                        'required for the Novitas Form 13614 and CMS-1500 '
                        '(the AI extractor may not find it on every '
                        'referral document - it can be entered manually)'
                    ),
                )
            )
        else:
            required_fields.append(
                CompletionStatusItem(
                    name='Ordering Physician NPI',
                    status=CompletionStatus.COMPLETE,
                )
            )

        # Check required documents
        files = await self._file_dao.get_by_request_id(request_id=request.id)

        has_verification = await self._check_verification_document_by_content(
            files=files,
            form_number=request.form_number,
        )
        required_documents.append(
            CompletionStatusItem(
                name='Verification of Medical Necessity',
                status=(
                    CompletionStatus.COMPLETE
                    if has_verification
                    else CompletionStatus.MISSING
                ),
                message=(
                    None
                    if has_verification
                    else (
                        'A Verification of Medical Necessity document '
                        '(e.g. CMS-13614) must be uploaded before this '
                        'request can be submitted'
                    )
                ),
            )
        )

        # Filter only missing/incomplete items
        missing_fields = [
            item
            for item in required_fields
            if item.status
            in (CompletionStatus.MISSING, CompletionStatus.INCOMPLETE)
        ]
        missing_documents = [
            item
            for item in required_documents
            if item.status
            in (CompletionStatus.MISSING, CompletionStatus.INCOMPLETE)
        ]

        # Determine overall status
        all_items = required_fields + required_documents
        missing_items = [
            item
            for item in all_items
            if item.status == CompletionStatus.MISSING
        ]
        incomplete_items = [
            item
            for item in all_items
            if item.status == CompletionStatus.INCOMPLETE
        ]

        if missing_items:
            overall_status = CompletionStatus.MISSING
        elif incomplete_items:
            overall_status = CompletionStatus.INCOMPLETE
        else:
            overall_status = CompletionStatus.COMPLETE

        can_submit = overall_status in (
            CompletionStatus.COMPLETE,
            CompletionStatus.INCOMPLETE,
        )

        return CompletionStatusSchema(
            overall_status=overall_status,
            missing_fields=missing_fields,
            missing_documents=missing_documents,
            can_submit=can_submit,
        )

    async def _check_verification_document_by_content(  # noqa: C901, PLR0912
        self,
        files: list[RequestFile],
        form_number: str | None,
    ) -> bool:
        """Check if Verification of Medical Necessity document exists.

        This method analyzes document content using AI to determine if any
        of the uploaded files contains Verification of Medical Necessity
        information. Per-file AI results are cached on the file row
        (RequestFile.is_verification_of_medical_necessity) - this check
        runs on every completion-status evaluation (e.g. every save and
        every submit attempt), so without caching it would re-run a
        vision-model call per file on every single call.

        Args:
            files: List of request files to check.
            form_number: Optional form number from the request.

        Returns:
            True if Verification of Medical Necessity document is found,
            False otherwise.

        """
        if not files:
            return False

        # Quick check: if form_number contains CMS-13614,
        # it's likely a Verification form
        if form_number:
            form_lower = form_number.lower()
            if any(keyword in form_lower for keyword in ['13614', 'cms-13614']):
                logger.info(
                    (
                        'Found Verification of Medical Necessity '
                        'based on form_number: %s'
                    ),
                    form_number,
                )
                return True

        # Check document content using AI for each file not yet checked
        verification_prompt = """You are a medical document analyst.
Analyze the provided document and determine if it is a "Verification of
Medical Necessity" form or document.

A Verification of Medical Necessity document typically contains:
- Form numbers like CMS-13614, CMS-1500, or similar
- Headers/titles mentioning "Verification of Medical Necessity",
  "Certificate of Medical Necessity", or "Medical Necessity Statement"
- Sections about medical justification for transportation
- Physician signatures related to medical necessity
- CMS (Centers for Medicare & Medicaid Services) form references

Respond with ONLY one word: "YES" if this is a Verification of Medical
Necessity document, or "NO" if it is not."""

        for file in files:
            if file.is_verification_of_medical_necessity is not None:
                if file.is_verification_of_medical_necessity:
                    logger.info(
                        'Using cached Verification of Medical Necessity '
                        'result for file: %s',
                        file.filename,
                    )
                    return True
                continue

            try:
                # Download file from S3
                (
                    file_bytes,
                    content_type,
                ) = await self._ai_extraction_service._download_file_from_s3(  # noqa: SLF001
                    file.s3_key
                )

                # Process document to images
                processor = self._ai_extraction_service._document_processor  # noqa: SLF001
                images = await processor.process_document(
                    file_bytes, content_type
                )

                if not images:
                    continue

                # Build message for AI
                message_content = (
                    self._ai_extraction_service._build_message_content(images)  # noqa: SLF001
                )
                messages = [
                    SystemMessage(content=verification_prompt),
                    HumanMessage(content=message_content),
                ]

                # Call LLM
                response = await self._ai_extraction_service._llm.ainvoke(  # noqa: SLF001
                    messages
                )
                # Handle response content which can be str or list
                if hasattr(response, 'content'):
                    content = response.content
                    if isinstance(content, str):
                        response_text = content.strip().upper()
                    else:
                        # If content is a list, convert to string
                        response_text = str(content).strip().upper()
                else:
                    response_text = str(response).strip().upper()

                logger.info(
                    'AI verification check for file %s (%s): %s',
                    file.filename,
                    file.s3_key,
                    response_text,
                )

                is_verification = 'YES' in response_text
                await self._file_dao.set_verification_check_result(
                    file_id=file.id,
                    is_verification_of_medical_necessity=is_verification,
                )

                if is_verification:
                    logger.info(
                        'Found Verification of Medical Necessity in file: %s',
                        file.filename,
                    )
                    return True

            except Exception:
                logger.exception(
                    (
                        'Failed to check Verification of Medical Necessity '
                        'for file %s'
                    ),
                    file.filename,
                )
                # Continue checking other files if one fails - and leave
                # this file's cache unset, so a transient failure
                # (download, LLM call) gets retried next time rather
                # than being cached as a false negative.
                continue

        return False

    async def update_request_status(
        self,
        request_id: int,
        new_status: RequestStatus,
        notes: str | None = None,
    ) -> AmbulanceRequestResponseSchema:
        """Update the status of an existing ambulance request.

        Args:
            request_id (int): ID of the request to update.
            new_status (RequestStatus): New status value to apply.
            notes (str | None): Optional notes describing the status update.

        Returns:
            AmbulanceRequestResponseSchema: Updated request information.

        Raises:
            AmbulanceRequestNotFoundException: If the request does not exist.

        """
        request = await self._request_dao.get_by_id(request_id=request_id)
        if not request:
            raise AmbulanceRequestNotFoundException
        request.status = new_status
        await self._session.flush()
        await self._status_history_dao.create(
            request_id=request_id,
            status=new_status,
            notes=notes,
        )
        await self._session.flush()
        await self._session.commit()
        await self._session.refresh(request)

        return AmbulanceRequestResponseSchema.model_validate(request)

    async def approve_request(
        self,
        request_id: int,
        reviewer_id: int,
    ) -> AmbulanceRequestResponseSchema:
        """Approve an ambulance request.

        Args:
            request_id: ID of the request to approve.
            reviewer_id: ID of the admin reviewing the request.

        Returns:
            AmbulanceRequestResponseSchema: Approved request.

        Raises:
            AmbulanceRequestNotFoundException: If the request does not exist.

        """
        request = await self._request_dao.get_by_id(request_id=request_id)
        if not request:
            raise AmbulanceRequestNotFoundException

        if request.status not in (
            RequestStatus.SUBMITTED,
            RequestStatus.PENDING,
        ):
            raise AmbulanceRequestInvalidStatusException(  # noqa: TRY003
                f'Cannot approve request in {request.status} status'
            )

        request.status = RequestStatus.APPROVED
        request.reviewer_id = reviewer_id
        request.denial_reason = None
        request.denial_notes = None
        await self._session.flush()
        await self._status_history_dao.create(
            request_id=request_id,
            status=RequestStatus.APPROVED,
            notes='Request approved by admin',
        )
        await self._session.flush()
        # Create notification for the request owner
        try:
            await self._notification_service.create_status_update_notification(
                user_id=request.user_id,
                request_id=request_id,
                status_message=f'Request #{request_id} has been approved',
            )
        except Exception:
            logger.exception(
                'Failed to create notification for approved request %s',
                request_id,
            )
        await self._session.commit()
        await self._session.refresh(request)

        return AmbulanceRequestResponseSchema.model_validate(request)

    async def deny_request(
        self,
        request_id: int,
        reviewer_id: int,
        denial_reason: 'DenialReason',
        denial_notes: str | None = None,
    ) -> AmbulanceRequestResponseSchema:
        """Deny an ambulance request.

        Args:
            request_id: ID of the request to deny.
            reviewer_id: ID of the admin reviewing the request.
            denial_reason: Reason for denial.
            denial_notes: Additional notes
                (required if denial_reason is OTHER_REASON).

        Returns:
            AmbulanceRequestResponseSchema: Denied request.

        Raises:
            AmbulanceRequestNotFoundException: If the request does not exist.
            ValueError: If denial_notes is missing for OTHER_REASON.

        """
        if denial_reason == DenialReason.OTHER_REASON and not denial_notes:
            raise AmbulanceRequestInvalidStatusException(  # noqa: TRY003
                'denial_notes is required when denial_reason is OTHER_REASON'
            )

        request = await self._request_dao.get_by_id(request_id=request_id)
        if not request:
            raise AmbulanceRequestNotFoundException
        request.status = RequestStatus.DENIED
        request.reviewer_id = reviewer_id
        request.denial_reason = denial_reason
        request.denial_notes = denial_notes
        await self._session.flush()
        await self._status_history_dao.create(
            request_id=request_id,
            status=RequestStatus.DENIED,
            notes=f'Request denied: {denial_reason.value}',
        )
        await self._session.flush()
        # Create notification for the request owner
        try:
            await self._notification_service.create_status_update_notification(
                user_id=request.user_id,
                request_id=request_id,
                status_message=f'Request #{request_id} has been denied',
            )
        except Exception:
            logger.exception(
                'Failed to create notification for denied request %s',
                request_id,
            )
        await self._session.commit()
        await self._session.refresh(request)

        return AmbulanceRequestResponseSchema.model_validate(request)

    async def update_request_by_admin(  # noqa: PLR0915, PLR0912, C901
        self,
        request_id: int,
        update_data: AdminUpdateRequestSchema,
    ) -> AdminRequestWithStatusHistorySchema:
        """Update request fields by admin.

        Admin can update all fields except ai_accuracy and status.

        Args:
            request_id: ID of the request to update.
            update_data: Data to update.

        Returns:
            AdminRequestWithStatusHistorySchema: Updated request.

        Raises:
            AmbulanceRequestNotFoundException: If the request does not exist.

        """
        request = await self._request_dao.get_by_id(request_id=request_id)
        if not request:
            raise AmbulanceRequestNotFoundException

        # Update only provided fields
        if update_data.transportation_type is not None:
            request.transportation_type = update_data.transportation_type
        if update_data.patient_first_name is not None:
            request.patient_first_name = update_data.patient_first_name
        if update_data.patient_last_name is not None:
            request.patient_last_name = update_data.patient_last_name
        if update_data.patient_date_of_birth is not None:
            request.patient_date_of_birth = update_data.patient_date_of_birth
        if update_data.patient_id is not None:
            request.patient_id = update_data.patient_id
        if update_data.date_of_transport is not None:
            request.date_of_transport = update_data.date_of_transport
        if update_data.time_of_transport is not None:
            request.time_of_transport = update_data.time_of_transport
        if update_data.pickup_address is not None:
            request.pickup_address = update_data.pickup_address
        if update_data.destination_address is not None:
            request.destination_address = update_data.destination_address
        if update_data.primary_diagnosis is not None:
            request.primary_diagnosis = update_data.primary_diagnosis
        if update_data.medical_justification is not None:
            request.medical_justification = update_data.medical_justification
        if update_data.form_number is not None:
            request.form_number = update_data.form_number
        if update_data.reviewer_id is not None:
            request.reviewer_id = update_data.reviewer_id
        if update_data.ambulatory_status is not None:
            request.ambulatory_status = update_data.ambulatory_status
        if update_data.oxygen_required is not None:
            request.oxygen_required = update_data.oxygen_required
        if update_data.ordering_physician is not None:
            request.ordering_physician = update_data.ordering_physician
        if update_data.physician_phone is not None:
            request.physician_phone = update_data.physician_phone
        if update_data.ordering_physician_npi is not None:
            request.ordering_physician_npi = (
                update_data.ordering_physician_npi
            )
        if update_data.patient_sex is not None:
            request.patient_sex = update_data.patient_sex
        if update_data.insurance_type is not None:
            request.insurance_type = update_data.insurance_type
        if update_data.insurance_payer_name is not None:
            request.insurance_payer_name = update_data.insurance_payer_name
        if update_data.insured_id_number is not None:
            request.insured_id_number = update_data.insured_id_number
        if update_data.insured_name is not None:
            request.insured_name = update_data.insured_name
        if update_data.patient_relationship_to_insured is not None:
            request.patient_relationship_to_insured = (
                update_data.patient_relationship_to_insured
            )
        if update_data.number_of_trips is not None:
            request.number_of_trips = update_data.number_of_trips
        if update_data.authorization_start_date is not None:
            request.authorization_start_date = (
                update_data.authorization_start_date
            )
        if update_data.procedure_code is not None:
            request.procedure_code = update_data.procedure_code
        if update_data.denial_reason is not None:
            request.denial_reason = update_data.denial_reason
        if update_data.denial_notes is not None:
            request.denial_notes = update_data.denial_notes
        if update_data.utn is not None:
            request.utn = update_data.utn
        if update_data.novitas_status is not None:
            request.novitas_status = update_data.novitas_status

        await self._session.flush()
        await self._session.commit()
        await self._session.refresh(request)

        # Get files and generate presigned URLs
        files = await self._file_dao.get_by_request_id(request_id=request_id)
        documents = []
        for file in files:
            try:
                download_url = self._s3_actions.get_presigned_url(
                    key=file.s3_key,
                    expires_in=PRESIGNED_URL_EXPIRATION,
                )
                documents.append(
                    RequestDocumentSchema(
                        id=file.id,
                        filename=file.filename,
                        file_size=file.file_size,
                        content_type=file.content_type,
                        download_url=download_url,
                    )
                )
            except Exception:
                logger.exception(
                    'Failed to generate presigned URL for file %s', file.id
                )
                documents.append(
                    RequestDocumentSchema(
                        id=file.id,
                        filename=file.filename,
                        file_size=file.file_size,
                        content_type=file.content_type,
                        download_url='',
                    )
                )

        # Get completion status
        completion_status = await self.get_completion_status(request=request)

        # Get status history
        status_history = await self._status_history_dao.get_by_request_id(
            request_id=request_id
        )
        status_history_schemas = [
            RequestStatusHistoryResponseSchema.model_validate(entry)
            for entry in status_history
        ]

        # Manually construct response with all required fields
        return AdminRequestWithStatusHistorySchema(
            id=request.id,
            user_id=request.user_id,
            transportation_type=request.transportation_type,
            patient_first_name=request.patient_first_name,
            patient_last_name=request.patient_last_name,
            patient_date_of_birth=request.patient_date_of_birth,
            patient_id=request.patient_id,
            date_of_transport=request.date_of_transport,
            time_of_transport=request.time_of_transport,
            pickup_address=request.pickup_address,
            destination_address=request.destination_address,
            primary_diagnosis=request.primary_diagnosis,
            medical_justification=request.medical_justification,
            status=request.status,
            form_number=request.form_number,
            reviewer_id=request.reviewer_id,
            ambulatory_status=request.ambulatory_status,
            oxygen_required=request.oxygen_required,
            ai_accuracy=float(request.ai_accuracy)
            if request.ai_accuracy
            else None,
            ordering_physician=request.ordering_physician,
            physician_phone=request.physician_phone,
            ordering_physician_npi=request.ordering_physician_npi,
            patient_sex=request.patient_sex,
            insurance_type=request.insurance_type,
            insurance_payer_name=request.insurance_payer_name,
            insured_id_number=request.insured_id_number,
            insured_name=request.insured_name,
            patient_relationship_to_insured=(
                request.patient_relationship_to_insured
            ),
            denial_reason=request.denial_reason,
            denial_notes=request.denial_notes,
            utn=request.utn,
            novitas_status=request.novitas_status,
            novitas_submitted_at=request.novitas_submitted_at,
            call_sheet_data=request.call_sheet_data,
            number_of_trips=request.number_of_trips,
            authorization_start_date=request.authorization_start_date,
            procedure_code=request.procedure_code,
            created_at=request.created_at,
            updated_at=request.updated_at,
            status_history=status_history_schemas,
            documents=documents,
            completion_status=completion_status,
        )

    async def generate_pdf(
        self,
        request_id: int,
        user: User,
    ) -> bytes:
        """Generate the Novitas Form 13614 cover sheet PDF for a request.

        Args:
            request_id: ID of the request to generate PDF for.
            user: Current authenticated user.

        Returns:
            bytes: PDF file bytes.

        Raises:
            AmbulanceRequestNotFoundException: If request not found.
            AmbulanceRequestPermissionException: If user doesn't have
                permission.
            AmbulanceRequestPDFGenerationException: If request has missing
                fields.

        """
        # Get request
        request = await self._request_dao.get_by_id(request_id=request_id)
        if not request:
            raise AmbulanceRequestNotFoundException

        # Check permissions: admin can download any, provider only their own
        if request.user_id != user.id and user.role != UserRole.ADMIN:
            raise AmbulanceRequestPermissionException

        # Check completion status - PDF can only be generated
        # if all validations pass
        completion_status = await self.get_completion_status(request=request)
        if not completion_status.can_submit:
            missing_items = (
                completion_status.missing_fields
                + completion_status.missing_documents
            )
            missing_names = ', '.join([item.name for item in missing_items])
            error_msg = (
                f'Cannot generate PDF. Missing required items: '
                f'{missing_names}. All required fields and documents '
                f'must be completed before PDF can be generated.'
            )
            raise AmbulanceRequestPDFGenerationException(error_msg)

        await self._log_access(
            request_id=request_id,
            user_id=user.id,
            action=PHIAccessAction.DOWNLOAD_NOVITAS_PACKAGE,
        )

        # Generate PDF
        organization = await self._organization_dao.get_by_user_id(
            request.user_id
        )
        pdf_bytes = (
            self._pdf_generator_service.generate_novitas_cover_sheet_pdf(
                request=request,
                organization=organization,
                submitted_by=user,
            )
        )

        logger.info(
            'Generated Novitas Form 13614 PDF for request %s (size: %d bytes)',
            request_id,
            len(pdf_bytes),
        )

        return pdf_bytes

    async def generate_call_sheet_pdf(
        self,
        request_id: int,
        user: User,
    ) -> bytes:
        """Generate a Call Sheet PDF for a request.

        Unlike the Novitas Form 13614 cover sheet, the Call Sheet is an
        operational dispatch document, not a regulatory submission, so it can be
        generated as soon as the request exists - it does not require
        the same full completion-status validation.

        Args:
            request_id: ID of the request to generate the Call Sheet for.
            user: Current authenticated user.

        Returns:
            bytes: Filled (but not flattened) Call Sheet PDF file bytes.

        Raises:
            AmbulanceRequestNotFoundException: If request not found.
            AmbulanceRequestPermissionException: If user doesn't have
                permission.

        """
        request = await self._request_dao.get_by_id(request_id=request_id)
        if not request:
            raise AmbulanceRequestNotFoundException

        if request.user_id != user.id and user.role != UserRole.ADMIN:
            raise AmbulanceRequestPermissionException

        await self._log_access(
            request_id=request_id,
            user_id=user.id,
            action=PHIAccessAction.DOWNLOAD_CALL_SHEET,
        )

        pdf_bytes = self._call_sheet_service.generate_call_sheet_pdf(
            request=request
        )

        logger.info(
            'Generated Call Sheet PDF for request %s (size: %d bytes)',
            request_id,
            len(pdf_bytes),
        )

        return pdf_bytes

    async def update_call_sheet_data(
        self,
        request_id: int,
        data: dict[str, str],
        user: User,
    ) -> dict[str, str]:
        """Merge interactively-entered values into a request's Call Sheet.

        Used by the "eyeball check" console so an admin can fill in the
        Call Sheet's operational fields (vitals, times, chief complaints,
        etc.) before approving, instead of only being able to fill them
        by hand on the printed PDF.

        Args:
            request_id: ID of the request to update.
            data: Partial map of Call Sheet template field name to value.
            user: Current authenticated user.

        Returns:
            dict[str, str]: The full merged call_sheet_data after saving.

        Raises:
            AmbulanceRequestNotFoundException: If request not found.
            AmbulanceRequestPermissionException: If user doesn't have
                permission.
            AmbulanceRequestInvalidStatusException: If any field name is
                not part of the Call Sheet template.

        """
        # Locks the row for the rest of this transaction so two concurrent
        # saves (e.g. two admin tabs) can't each read the same base dict
        # and silently drop each other's merged keys on commit.
        request = await self._request_dao.get_by_id_for_update(
            request_id=request_id
        )
        if not request:
            raise AmbulanceRequestNotFoundException

        if request.user_id != user.id and user.role != UserRole.ADMIN:
            raise AmbulanceRequestPermissionException

        valid_field_names = self._call_sheet_service.get_editable_field_names()
        unknown_fields = set(data) - valid_field_names
        if unknown_fields:
            raise AmbulanceRequestInvalidStatusException(  # noqa: TRY003
                f'Unknown Call Sheet field(s): '
                f'{", ".join(sorted(unknown_fields))}'
            )

        merged = dict(request.call_sheet_data or {})
        merged.update(data)
        request.call_sheet_data = merged
        await self._session.flush()
        await self._session.commit()
        await self._session.refresh(request)

        return request.call_sheet_data or {}

    async def generate_cms1500_pdf(
        self,
        request_id: int,
        user: User,
    ) -> bytes:
        """Generate a CMS-1500 claim data summary PDF for a request.

        Like the Call Sheet, this does not require full completion-status
        validation - it is a data summary reviewable at any stage, and
        clearly marks which CMS-1500 fields (charges, coded diagnosis)
        are not yet available from prior authorization data.

        Args:
            request_id: ID of the request to generate the CMS-1500 for.
            user: Current authenticated user.

        Returns:
            bytes: CMS-1500 PDF file bytes.

        Raises:
            AmbulanceRequestNotFoundException: If request not found.
            AmbulanceRequestPermissionException: If user doesn't have
                permission.

        """
        request = await self._request_dao.get_by_id(request_id=request_id)
        if not request:
            raise AmbulanceRequestNotFoundException

        if request.user_id != user.id and user.role != UserRole.ADMIN:
            raise AmbulanceRequestPermissionException

        await self._log_access(
            request_id=request_id,
            user_id=user.id,
            action=PHIAccessAction.DOWNLOAD_CMS1500,
        )

        organization = await self._organization_dao.get_by_user_id(
            request.user_id
        )
        pdf_bytes = self._cms1500_generator_service.generate_cms1500_pdf(
            request=request, organization=organization
        )

        logger.info(
            'Generated CMS-1500 PDF for request %s (size: %d bytes)',
            request_id,
            len(pdf_bytes),
        )

        return pdf_bytes

    async def submit_to_novitas(  # noqa: C901, PLR0915
        self,
        request_id: int,
        user: User,
    ) -> AmbulanceRequestResponseSchema:
        """Fax the Novitas prior-authorization package for a request.

        Builds the Novitas PA package - the Form 13614 cover sheet
        plus any uploaded supporting documents (medical records, PCS,
        etc.) - and faxes it to Novitas in a single transmission. This is
        the "AI submits Novitas PA" step of the review-and-approve
        workflow: it only runs after an admin has approved the request
        (the single approval gate) and only once per request.

        If a retried call finds that a prior attempt already sent the
        fax (committed by send_outbound_fax) but never got to record
        that on the request, it recovers the request's status from
        that fax record instead of sending a duplicate to Novitas.

        Args:
            request_id: ID of the request to submit.
            user: Current authenticated user (must be admin).

        Returns:
            AmbulanceRequestResponseSchema: Updated request.

        Raises:
            AmbulanceRequestNotFoundException: If request not found.
            AmbulanceRequestPermissionException: If user is not an admin.
            AmbulanceRequestInvalidStatusException: If the request has
                not been approved yet, or has already been submitted.
            AmbulanceRequestPDFGenerationException: If required fields
                are missing, or the Novitas fax number is not configured.

        """
        request = await self._request_dao.get_by_id(request_id=request_id)
        if not request:
            raise AmbulanceRequestNotFoundException

        if user.role != UserRole.ADMIN:
            raise AmbulanceRequestPermissionException

        if request.status != RequestStatus.APPROVED:
            raise AmbulanceRequestInvalidStatusException(  # noqa: TRY003
                'Request must be approved before submitting to Novitas'
            )
        if request.novitas_status != NovitasStatus.NOT_SUBMITTED:
            raise AmbulanceRequestInvalidStatusException(  # noqa: TRY003
                'Request has already been submitted to Novitas '
                f'(status: {request.novitas_status.value})'
            )

        # send_outbound_fax physically sends the fax and commits the
        # IncomingFax record before this method goes on to mark the
        # request SUBMITTED below. If the process dies in that window,
        # novitas_status is left at NOT_SUBMITTED even though Novitas
        # already received the fax, so a retry of this call would send
        # it again. Recover using that already-committed fax record
        # as the durable marker, instead of resubmitting.
        already_sent_fax = (
            await self._incoming_fax_dao.get_outbound_by_request_id(
                request_id
            )
        )
        if already_sent_fax:
            logger.warning(
                'Request %s has an outbound Novitas fax (id=%s) already '
                'recorded but novitas_status was never updated - '
                'recovering without resending',
                request_id,
                already_sent_fax.id,
            )
            request.novitas_status = NovitasStatus.SUBMITTED
            request.novitas_submitted_at = (
                already_sent_fax.created_at or datetime.now(UTC)
            )
            request.novitas_fax_id = already_sent_fax.id
            await self._session.flush()
            await self._session.commit()
            await self._session.refresh(request)
            return AmbulanceRequestResponseSchema.model_validate(request)

        # The other failure mode the above can't catch: send_outbound_fax
        # itself times out (e.g. RingCentral accepted and faxed the PHI
        # package but the HTTP response never arrived) - no IncomingFax
        # row ever gets committed for the above recovery to find, yet
        # Novitas may already have it. novitas_submission_attempted_at,
        # set just below before the send and left in place on any
        # failure, is the only durable record that an attempt happened;
        # auto-resending a possibly-already-delivered PHI package on a
        # retry is worse than requiring a human to check with Novitas
        # and clear it first.
        if request.novitas_submission_attempted_at is not None:
            raise AmbulanceRequestInvalidStatusException(  # noqa: TRY003
                'A previous submission attempt for this request may '
                'have already reached Novitas (attempted at '
                f'{request.novitas_submission_attempted_at}) but was '
                'never confirmed. Verify with Novitas directly before '
                'resubmitting.'
            )

        completion_status = await self.get_completion_status(request=request)
        if not completion_status.can_submit:
            missing_items = (
                completion_status.missing_fields
                + completion_status.missing_documents
            )
            missing_names = ', '.join(item.name for item in missing_items)
            error_msg = (
                f'Cannot submit to Novitas. Missing required items: '
                f'{missing_names}. All required fields and documents '
                f'must be completed before submission.'
            )
            raise AmbulanceRequestPDFGenerationException(error_msg)

        novitas_fax_number = settings.ringcentral_settings.NOVITAS_FAX_NUMBER
        if not novitas_fax_number:
            raise AmbulanceRequestPDFGenerationException(  # noqa: TRY003
                'Novitas fax number is not configured'
            )

        organization = await self._organization_dao.get_by_user_id(
            request.user_id
        )
        if not organization or not organization.npi:
            # generate_novitas_cover_sheet_pdf leaves the rendering
            # provider's NPI/name/address blank rather than failing
            # when organization is None - correct for a preview, but
            # a package actually faxed to Novitas must never go out
            # with that block empty.
            raise AmbulanceRequestPDFGenerationException(  # noqa: TRY003
                "The rendering provider's organization profile (with "
                'NPI) must be set up before submitting to Novitas'
            )
        cover_sheet_pdf_bytes = (
            self._pdf_generator_service.generate_novitas_cover_sheet_pdf(
                request=request,
                organization=organization,
                submitted_by=user,
            )
        )
        attachments: list[tuple[str, bytes, str]] = [
            (
                f'Form13614_Request-{request_id}.pdf',
                cover_sheet_pdf_bytes,
                'application/pdf',
            ),
        ]

        files = await self._file_dao.get_by_request_id(request_id=request_id)
        for file in files:
            try:
                content, content_type = self._s3_actions.download_from_s3(
                    file.s3_key
                )
            except Exception as exc:
                # Abort rather than send a partial package: silently
                # dropping this attachment and faxing what's left would
                # mark the request SUBMITTED even though Novitas never
                # received one of its supporting documents.
                logger.exception(
                    'Failed to download supporting document %s for '
                    'Novitas submission (request %s); aborting submission '
                    'rather than sending an incomplete package',
                    file.id,
                    request_id,
                )
                raise AmbulanceRequestPDFGenerationException(  # noqa: TRY003
                    f'Failed to retrieve supporting document '
                    f'"{file.filename}" for submission. Submission '
                    f'aborted rather than sending an incomplete package '
                    f'to Novitas.'
                ) from exc
            attachments.append((file.filename, content, content_type))

        # Recorded before the send, not after: if send_outbound_fax
        # itself times out waiting on RingCentral's response, this is
        # the only trace that an attempt was made at all, since no
        # IncomingFax row exists yet for the recovery check above to
        # find on a retry.
        request.novitas_submission_attempted_at = datetime.now(UTC)
        await self._session.flush()
        await self._session.commit()

        fax = await self._fax_service.send_outbound_fax(
            to_number=novitas_fax_number,
            attachments=attachments,
            request_id=request_id,
            cover_page_text=(
                f'Novitas Prior Authorization Package - Request '
                f'#{request_id} - {request.patient_first_name} '
                f'{request.patient_last_name}'
            ),
        )

        request.novitas_status = NovitasStatus.SUBMITTED
        request.novitas_submitted_at = datetime.now(UTC)
        request.novitas_fax_id = fax.id
        await self._session.flush()
        await self._session.commit()
        await self._session.refresh(request)

        logger.info(
            'Submitted Novitas PA package for request %s (fax id=%s)',
            request_id,
            fax.id,
        )

        return AmbulanceRequestResponseSchema.model_validate(request)
