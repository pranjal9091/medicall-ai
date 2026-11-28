"""Typed errors and error-mapping helpers for the MediCall voice worker."""

from __future__ import annotations

from enum import StrEnum
from typing import Any


class VoiceWorkerErrorCode(StrEnum):
    CONFIGURATION_ERROR = "CONFIGURATION_ERROR"
    BACKEND_UNAVAILABLE = "BACKEND_UNAVAILABLE"
    BACKEND_TIMEOUT = "BACKEND_TIMEOUT"
    BACKEND_AUTH_ERROR = "BACKEND_AUTH_ERROR"
    BACKEND_VALIDATION_ERROR = "BACKEND_VALIDATION_ERROR"
    BACKEND_CONFLICT = "BACKEND_CONFLICT"
    PHONE_VERIFICATION_REQUIRED = "PHONE_VERIFICATION_REQUIRED"
    PHONE_VERIFICATION_SYNC_FAILED = "PHONE_VERIFICATION_SYNC_FAILED"
    UNCERTAIN_BOOKING_OUTCOME = "UNCERTAIN_BOOKING_OUTCOME"
    TOOL_EXECUTION_ERROR = "TOOL_EXECUTION_ERROR"
    TOOL_TIMEOUT = "TOOL_TIMEOUT"
    PIPELINE_START_ERROR = "PIPELINE_START_ERROR"
    PROVIDER_ERROR = "PROVIDER_ERROR"
    SESSION_LIMIT_EXCEEDED = "SESSION_LIMIT_EXCEEDED"


class VoiceWorkerError(Exception):
    """Base error with machine-readable code and safe caller message."""

    def __init__(
        self,
        message: str,
        *,
        code: VoiceWorkerErrorCode = VoiceWorkerErrorCode.TOOL_EXECUTION_ERROR,
        caller_message: str | None = None,
        retryable: bool = False,
        status_code: int | None = None,
        backend_error_code: str | None = None,
        details: dict[str, Any] | None = None,
    ) -> None:
        super().__init__(message)
        self.code = code
        self.message = message
        self.caller_message = caller_message or (
            "I encountered a temporary issue while checking our clinic system."
        )
        self.retryable = retryable
        self.status_code = status_code
        self.backend_error_code = backend_error_code
        self.details: dict[str, Any] = details or {}


class WorkerConfigurationError(VoiceWorkerError):
    def __init__(self, missing_fields: list[str]) -> None:
        detail = f"Missing required voice-worker configuration: {', '.join(missing_fields)}"
        super().__init__(
            detail,
            code=VoiceWorkerErrorCode.CONFIGURATION_ERROR,
            caller_message="The voice assistant is currently unavailable due to configuration.",
            retryable=False,
        )
        self.missing_fields = missing_fields


class BackendClientError(VoiceWorkerError):
    """Error raised when communicating with services/api fails."""


class BackendTimeoutError(BackendClientError):
    def __init__(self, message: str, *, caller_message: str | None = None) -> None:
        super().__init__(
            message,
            code=VoiceWorkerErrorCode.BACKEND_TIMEOUT,
            caller_message=caller_message
            or "Our appointment system is taking longer than expected to respond.",
            retryable=True,
        )


class BackendAuthError(BackendClientError):
    def __init__(self, message: str, *, status_code: int = 401) -> None:
        super().__init__(
            message,
            code=VoiceWorkerErrorCode.BACKEND_AUTH_ERROR,
            caller_message="I cannot complete that action because system authorization failed.",
            retryable=False,
            status_code=status_code,
        )


class BackendValidationError(BackendClientError):
    def __init__(
        self,
        message: str,
        *,
        status_code: int = 422,
        backend_error_code: str | None = None,
        caller_message: str | None = None,
        details: dict[str, Any] | None = None,
    ) -> None:
        super().__init__(
            message,
            code=VoiceWorkerErrorCode.BACKEND_VALIDATION_ERROR,
            caller_message=caller_message or message,
            retryable=False,
            status_code=status_code,
            backend_error_code=backend_error_code,
            details=details,
        )


class BackendConflictError(BackendClientError):
    def __init__(
        self,
        message: str,
        *,
        status_code: int = 409,
        backend_error_code: str | None = None,
        caller_message: str | None = None,
        details: dict[str, Any] | None = None,
    ) -> None:
        super().__init__(
            message,
            code=VoiceWorkerErrorCode.BACKEND_CONFLICT,
            caller_message=caller_message or message,
            retryable=False,
            status_code=status_code,
            backend_error_code=backend_error_code,
            details=details,
        )


class UncertainToolOutcomeError(BackendClientError):
    """Raised when a mutating tool write timed out or disconnected without a clear answer."""

    def __init__(
        self,
        message: str,
        *,
        idempotency_key: str,
        caller_message: str | None = None,
    ) -> None:
        super().__init__(
            message,
            code=VoiceWorkerErrorCode.UNCERTAIN_BOOKING_OUTCOME,
            caller_message=caller_message
            or (
                "I did not receive final confirmation yet, so I need to verify your appointment "
                "status before making another attempt."
            ),
            retryable=False,
        )
        self.idempotency_key = idempotency_key


class PhoneVerificationRequiredError(VoiceWorkerError):
    def __init__(
        self,
        message: str = (
            "Phone number must be repeated and explicitly confirmed before booking or cancelling."
        ),
    ) -> None:
        super().__init__(
            message,
            code=VoiceWorkerErrorCode.PHONE_VERIFICATION_REQUIRED,
            caller_message=(
                "Before I can book or cancel an appointment, please share your 10-digit mobile "
                "number so I can repeat it back and confirm it with you."
            ),
            retryable=False,
        )


class SessionLimitExceededError(VoiceWorkerError):
    def __init__(self, max_sessions: int) -> None:
        super().__init__(
            f"Maximum concurrent voice sessions ({max_sessions}) reached.",
            code=VoiceWorkerErrorCode.SESSION_LIMIT_EXCEEDED,
            caller_message="All voice lines are currently busy. Please try again shortly.",
            retryable=True,
            status_code=503,
        )


class PhoneVerificationSyncError(VoiceWorkerError):
    """Raised when phone verification synchronization with the backend fails or times out."""

    def __init__(
        self,
        message: str = (
            "Unable to verify your phone confirmation status with the system right now. "
            "Please confirm again before I book or cancel."
        ),
        *,
        retryable: bool = True,
        caller_message: str | None = None,
    ) -> None:
        super().__init__(
            message,
            code=VoiceWorkerErrorCode.PHONE_VERIFICATION_SYNC_FAILED,
            caller_message=caller_message or message,
            retryable=retryable,
        )


def map_error_to_tool_result(exc: Exception) -> dict[str, Any]:
    """Convert any worker/backend exception into a safe, structured LLM tool error payload."""
    if isinstance(exc, VoiceWorkerError):
        payload: dict[str, Any] = {
            "ok": False,
            "error_code": exc.backend_error_code or exc.code.value,
            "message": exc.caller_message,
            "retryable": exc.retryable,
        }
        if exc.details:
            payload["details"] = exc.details
            if "alternative_slots" in exc.details:
                payload["alternative_slots"] = exc.details["alternative_slots"]
        return payload
    return {
        "ok": False,
        "error_code": VoiceWorkerErrorCode.TOOL_EXECUTION_ERROR.value,
        "message": (
            "I could not complete that request right now. Please try again or ask the caller "
            "to repeat."
        ),
        "retryable": False,
    }
