"""Structured domain error taxonomy and FastAPI exception handlers."""

from enum import StrEnum
from typing import Any

from fastapi import FastAPI, Request, status
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field

from medicall_api.logging_utils import configure_logging


class ErrorCode(StrEnum):
    """Canonical machine-readable domain and API error codes."""

    DOCTOR_NOT_FOUND = "DOCTOR_NOT_FOUND"
    AMBIGUOUS_DOCTOR = "AMBIGUOUS_DOCTOR"
    SLOT_NOT_FOUND = "SLOT_NOT_FOUND"
    SLOT_UNAVAILABLE = "SLOT_UNAVAILABLE"
    SLOT_ALREADY_BOOKED = "SLOT_ALREADY_BOOKED"
    SLOT_DOCTOR_MISMATCH = "SLOT_DOCTOR_MISMATCH"
    SLOT_IN_PAST = "SLOT_IN_PAST"
    PHONE_CONFIRMATION_REQUIRED = "PHONE_CONFIRMATION_REQUIRED"
    INVALID_PHONE_NUMBER = "INVALID_PHONE_NUMBER"
    AMBIGUOUS_PHONE_NUMBER = "AMBIGUOUS_PHONE_NUMBER"
    APPOINTMENT_NOT_FOUND = "APPOINTMENT_NOT_FOUND"
    APPOINTMENT_OWNERSHIP_MISMATCH = "APPOINTMENT_OWNERSHIP_MISMATCH"
    APPOINTMENT_ALREADY_CANCELLED = "APPOINTMENT_ALREADY_CANCELLED"
    DUPLICATE_BOOKING = "DUPLICATE_BOOKING"
    IDEMPOTENCY_CONFLICT = "IDEMPOTENCY_CONFLICT"
    INVALID_STATE_TRANSITION = "INVALID_STATE_TRANSITION"
    INVALID_DATE_RANGE = "INVALID_DATE_RANGE"
    INVALID_REQUEST = "INVALID_REQUEST"
    CALL_SESSION_NOT_FOUND = "CALL_SESSION_NOT_FOUND"
    UNAUTHORIZED_INTERNAL_CALL = "UNAUTHORIZED_INTERNAL_CALL"
    INTERNAL_AUTH_NOT_CONFIGURED = "INTERNAL_AUTH_NOT_CONFIGURED"
    DATABASE_BUSY = "DATABASE_BUSY"
    INTERNAL_ERROR = "INTERNAL_ERROR"


class ErrorPayload(BaseModel):
    """Public safe error payload returned to clients."""

    code: ErrorCode
    message: str
    details: dict[str, Any] = Field(default_factory=dict)


class ErrorResponse(BaseModel):
    """Top-level error envelope."""

    error: ErrorPayload


class DomainError(Exception):
    """Base domain exception with deterministic error code and HTTP mapping."""

    code: ErrorCode = ErrorCode.INTERNAL_ERROR
    http_status: int = status.HTTP_400_BAD_REQUEST

    def __init__(
        self,
        message: str,
        *,
        code: ErrorCode | None = None,
        http_status: int | None = None,
        details: dict[str, Any] | None = None,
    ) -> None:
        super().__init__(message)
        if code is not None:
            self.code = code
        if http_status is not None:
            self.http_status = http_status
        self.message = message
        self.details: dict[str, Any] = details or {}

    def to_response_model(self) -> ErrorResponse:
        return ErrorResponse(
            error=ErrorPayload(
                code=self.code,
                message=self.message,
                details=self.details,
            )
        )


class DoctorNotFoundError(DomainError):
    code = ErrorCode.DOCTOR_NOT_FOUND
    http_status = status.HTTP_404_NOT_FOUND


class AmbiguousDoctorError(DomainError):
    code = ErrorCode.AMBIGUOUS_DOCTOR
    http_status = status.HTTP_409_CONFLICT


class SlotNotFoundError(DomainError):
    code = ErrorCode.SLOT_NOT_FOUND
    http_status = status.HTTP_404_NOT_FOUND


class SlotUnavailableError(DomainError):
    code = ErrorCode.SLOT_UNAVAILABLE
    http_status = status.HTTP_409_CONFLICT


class SlotAlreadyBookedError(DomainError):
    code = ErrorCode.SLOT_ALREADY_BOOKED
    http_status = status.HTTP_409_CONFLICT


class SlotDoctorMismatchError(DomainError):
    code = ErrorCode.SLOT_DOCTOR_MISMATCH
    http_status = status.HTTP_422_UNPROCESSABLE_CONTENT


class SlotInPastError(DomainError):
    code = ErrorCode.SLOT_IN_PAST
    http_status = status.HTTP_422_UNPROCESSABLE_CONTENT


class PhoneConfirmationRequiredError(DomainError):
    code = ErrorCode.PHONE_CONFIRMATION_REQUIRED
    http_status = status.HTTP_403_FORBIDDEN


class InvalidPhoneNumberError(DomainError):
    code = ErrorCode.INVALID_PHONE_NUMBER
    http_status = status.HTTP_422_UNPROCESSABLE_CONTENT


class AmbiguousPhoneNumberError(DomainError):
    code = ErrorCode.AMBIGUOUS_PHONE_NUMBER
    http_status = status.HTTP_422_UNPROCESSABLE_CONTENT


class AppointmentNotFoundError(DomainError):
    code = ErrorCode.APPOINTMENT_NOT_FOUND
    http_status = status.HTTP_404_NOT_FOUND


class AppointmentOwnershipMismatchError(DomainError):
    code = ErrorCode.APPOINTMENT_OWNERSHIP_MISMATCH
    http_status = status.HTTP_403_FORBIDDEN


class AppointmentAlreadyCancelledError(DomainError):
    code = ErrorCode.APPOINTMENT_ALREADY_CANCELLED
    http_status = status.HTTP_409_CONFLICT


class DuplicateBookingError(DomainError):
    code = ErrorCode.DUPLICATE_BOOKING
    http_status = status.HTTP_409_CONFLICT


class IdempotencyConflictError(DomainError):
    code = ErrorCode.IDEMPOTENCY_CONFLICT
    http_status = status.HTTP_409_CONFLICT


class InvalidStateTransitionError(DomainError):
    code = ErrorCode.INVALID_STATE_TRANSITION
    http_status = status.HTTP_409_CONFLICT


class InvalidDateRangeError(DomainError):
    code = ErrorCode.INVALID_DATE_RANGE
    http_status = status.HTTP_422_UNPROCESSABLE_CONTENT


class InvalidRequestError(DomainError):
    code = ErrorCode.INVALID_REQUEST
    http_status = status.HTTP_422_UNPROCESSABLE_CONTENT


class CallSessionNotFoundError(DomainError):
    code = ErrorCode.CALL_SESSION_NOT_FOUND
    http_status = status.HTTP_404_NOT_FOUND


class UnauthorizedInternalCallError(DomainError):
    code = ErrorCode.UNAUTHORIZED_INTERNAL_CALL
    http_status = status.HTTP_401_UNAUTHORIZED


class InternalAuthNotConfiguredError(DomainError):
    code = ErrorCode.INTERNAL_AUTH_NOT_CONFIGURED
    http_status = status.HTTP_503_SERVICE_UNAVAILABLE


class DatabaseBusyError(DomainError):
    code = ErrorCode.DATABASE_BUSY
    http_status = status.HTTP_503_SERVICE_UNAVAILABLE


def register_exception_handlers(app: FastAPI) -> None:
    """Attach safe, deterministic exception handlers that never leak SQL or tracebacks."""
    logger = configure_logging()

    @app.exception_handler(DomainError)
    async def _domain_error_handler(_request: Request, exc: DomainError) -> JSONResponse:
        return JSONResponse(
            status_code=exc.http_status,
            content=exc.to_response_model().model_dump(mode="json"),
        )

    @app.exception_handler(RequestValidationError)
    async def _validation_error_handler(
        _request: Request, exc: RequestValidationError
    ) -> JSONResponse:
        safe_fields = [
            {"loc": list(err.get("loc", [])), "msg": err.get("msg", "Invalid input")}
            for err in exc.errors()
        ]
        payload = ErrorResponse(
            error=ErrorPayload(
                code=ErrorCode.INVALID_REQUEST,
                message="Request validation failed.",
                details={"fields": safe_fields},
            )
        )
        return JSONResponse(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            content=payload.model_dump(mode="json"),
        )

    @app.exception_handler(Exception)
    async def _unhandled_error_handler(_request: Request, exc: Exception) -> JSONResponse:
        logger.exception("Unhandled API exception: %s", type(exc).__name__)
        payload = ErrorResponse(
            error=ErrorPayload(
                code=ErrorCode.INTERNAL_ERROR,
                message="An unexpected internal error occurred.",
                details={},
            )
        )
        return JSONResponse(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            content=payload.model_dump(mode="json"),
        )
