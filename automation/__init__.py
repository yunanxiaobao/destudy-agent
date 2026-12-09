"""DeStudy v3 local automation, document readiness, and zero-leak credential vault package."""
from __future__ import annotations

from automation.contracts import (
    AdapterId,
    ApplicationStage,
    DetectedPortalInfo,
    ForbiddenAutoSubmitError,
    PortalAdapter,
    PortalType,
    PreSubmitReviewReport,
    RunKind,
    RunStatus,
    SubmissionSafetyGate,
    SuspendReason,
    UploadedFileReceipt,
    detect_portal_adapter,
)
from automation.vault import (
    SECRET_REDACTOR,
    AesGcmFileVaultBackend,
    CompositeCredentialVault,
    KeyringVaultBackend,
    get_credential_vault,
)

__all__ = [
    "AdapterId",
    "AesGcmFileVaultBackend",
    "ApplicationStage",
    "CompositeCredentialVault",
    "DetectedPortalInfo",
    "ForbiddenAutoSubmitError",
    "KeyringVaultBackend",
    "PortalAdapter",
    "PortalType",
    "PreSubmitReviewReport",
    "RunKind",
    "RunStatus",
    "SECRET_REDACTOR",
    "SubmissionSafetyGate",
    "SuspendReason",
    "UploadedFileReceipt",
    "detect_portal_adapter",
    "get_credential_vault",
]
