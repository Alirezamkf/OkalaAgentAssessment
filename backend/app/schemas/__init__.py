"""Backend Pydantic request and response schemas."""

from app.schemas.attempt_event import AttemptEventCreate, AttemptEventResponse
from app.schemas.base import StrictModel
from app.schemas.candidate_question import CandidateQuestion, CandidateQuestionOption
from app.schemas.exam import (
    ExamCreateRequest,
    ExamCreateResponse,
    ExamResponse,
    ExamUpdateRequest,
)
from app.schemas.exam_template_question import (
    ExamTemplateQuestionCreate,
    ExamTemplateQuestionResponse,
    TemplateQuestionOptionCreate,
    TemplateQuestionOptionResponse,
)
from app.schemas.exam_template_question_update import (
    ExamTemplateQuestionUpdate,
    TemplateQuestionOptionUpdate,
)
from app.schemas.invitation_validation import (
    InvitationValidationOutcome,
    InvitationValidationRequest,
    InvitationValidationResponse,
)
from app.schemas.candidate import (
    CandidateInvitationRequest,
    CandidateInvitationResponse,
    CandidateRegistrationInput,
    CandidateRegistrationRequest,
)
from app.schemas.candidate_identity_verification import (
    CandidateIdentityInputError,
    CandidateIdentityVerificationOutcome,
    CandidateIdentityVerificationRequest,
    CandidateIdentityVerificationResponse,
    NormalizedIdentityContact,
    normalize_identity_contact,
)
from app.schemas.candidate_consent import (
    CandidateConsentInputError,
    CandidateConsentSubmissionRequest,
    CandidateConsentSubmissionResponse,
    validate_consent_submission,
)
from app.schemas.candidate_assessment_start import (
    CandidateAssessmentStartInputError,
    CandidateAssessmentStartOutcome,
    CandidateAssessmentStartRequest,
    CandidateAssessmentStartResponse,
    validate_assessment_start_request,
)
from app.schemas.assessment_startup_orchestration import (
    REQUIRED_RECORDING_SOURCES,
    StartupContext,
    StartupInput,
    StartupOutcome,
    StartupPrerequisite,
    StartupResult,
    StartupSourceReadiness,
    derive_deadline,
    derive_startup_outcome,
    derive_startup_prerequisite,
    extend_deadline_for_recording_gap,
)
from app.schemas.staff_auth import (
    HRRole,
    HRStaffIdentity,
    SessionTokenType,
    StaffAuthenticationResponse,
    StaffIdentityType,
    StaffLoginContext,
    StaffLoginRequest,
    StaffSession,
    TechnicalSupportStaffIdentity,
)
from app.schemas.recording_session import (
    MAX_MEDIA_TYPE_LENGTH,
    RECORDING_SOURCES,
    RecordingInitializationOutcome,
    RecordingInitializationRequest,
    RecordingSessionResponse,
    RecordingSource,
    RecordingSourceResult,
)

__all__ = [
    "HRRole",
    "HRStaffIdentity",
    "SessionTokenType",
    "StaffAuthenticationResponse",
    "StaffIdentityType",
    "StaffLoginContext",
    "StaffLoginRequest",
    "StaffSession",
    "TechnicalSupportStaffIdentity",
    "AttemptEventCreate",
    "AttemptEventResponse",
    "ExamCreateRequest",
    "ExamCreateResponse",
    "ExamResponse",
    "ExamUpdateRequest",
    "ExamTemplateQuestionCreate",
    "ExamTemplateQuestionResponse",
    "ExamTemplateQuestionUpdate",
    "TemplateQuestionOptionCreate",
    "TemplateQuestionOptionResponse",
    "TemplateQuestionOptionUpdate",
    "CandidateQuestion",
    "CandidateQuestionOption",
    "StrictModel",
    "CandidateRegistrationInput",
    "CandidateRegistrationRequest",
    "CandidateInvitationRequest",
    "CandidateInvitationResponse",
    "CandidateIdentityInputError",
    "CandidateIdentityVerificationOutcome",
    "CandidateIdentityVerificationRequest",
    "CandidateIdentityVerificationResponse",
    "NormalizedIdentityContact",
    "normalize_identity_contact",
    "CandidateConsentInputError",
    "CandidateConsentSubmissionRequest",
    "CandidateConsentSubmissionResponse",
    "validate_consent_submission",
    "CandidateAssessmentStartInputError",
    "CandidateAssessmentStartOutcome",
    "CandidateAssessmentStartRequest",
    "CandidateAssessmentStartResponse",
    "validate_assessment_start_request",
    "REQUIRED_RECORDING_SOURCES",
    "StartupContext",
    "StartupInput",
    "StartupOutcome",
    "StartupPrerequisite",
    "StartupResult",
    "StartupSourceReadiness",
    "derive_deadline",
    "derive_startup_outcome",
    "derive_startup_prerequisite",
    "extend_deadline_for_recording_gap",
    "InvitationValidationOutcome",
    "InvitationValidationRequest",
    "InvitationValidationResponse",
    "MAX_MEDIA_TYPE_LENGTH",
    "RECORDING_SOURCES",
    "RecordingInitializationOutcome",
    "RecordingInitializationRequest",
    "RecordingSessionResponse",
    "RecordingSource",
    "RecordingSourceResult",
]
