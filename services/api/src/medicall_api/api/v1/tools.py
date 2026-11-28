"""Three mandatory voice tool endpoints backed by deterministic domain services."""

from __future__ import annotations

from fastapi import APIRouter, Depends, Header, Response, status

from medicall_api.dependencies import (
    get_availability_service,
    get_booking_service,
    get_cancellation_service,
    verify_worker_boundary_in_prod,
)
from medicall_api.errors import InvalidRequestError
from medicall_api.schemas import (
    AvailabilityQuery,
    AvailabilityResult,
    BookAppointmentCommand,
    BookAppointmentResult,
    BookAppointmentToolRequest,
    CancelAppointmentCommand,
    CancelAppointmentResult,
    CancelAppointmentToolRequest,
)
from medicall_api.services.availability_service import AvailabilityService
from medicall_api.services.booking_service import BookingService
from medicall_api.services.cancellation_service import CancellationService

router = APIRouter(prefix="/api/v1/tools", tags=["tools"])


def _resolve_idempotency_key(header_key: str | None, body_key: str | None) -> str:
    h = (header_key or "").strip()
    b = (body_key or "").strip()
    if h and b and h != b:
        raise InvalidRequestError("Idempotency-Key header does not match body idempotency_key.")
    resolved = h or b
    if not resolved:
        raise InvalidRequestError("Idempotency-Key header or idempotency_key field is required.")
    return resolved


@router.post("/check-doctor-availability", response_model=AvailabilityResult)
async def tool_check_doctor_availability(
    body: AvailabilityQuery,
    availability_service: AvailabilityService = Depends(get_availability_service),
) -> AvailabilityResult:
    """Tool 1: Check doctor availability and return deterministically ranked slots."""
    return await availability_service.check_doctor_availability(body)


@router.post(
    "/book-appointment",
    response_model=BookAppointmentResult,
    status_code=status.HTTP_201_CREATED,
    dependencies=[Depends(verify_worker_boundary_in_prod)],
)
async def tool_book_appointment(
    body: BookAppointmentToolRequest,
    response: Response,
    idempotency_key_header: str | None = Header(
        default=None, alias="Idempotency-Key", max_length=128
    ),
    booking_service: BookingService = Depends(get_booking_service),
) -> BookAppointmentResult:
    """Tool 2: Book an appointment with backend-enforced phone verification and locking."""
    idem_key = _resolve_idempotency_key(idempotency_key_header, body.idempotency_key)
    result = await booking_service.book_appointment(
        BookAppointmentCommand(
            caller_phone=body.caller_phone,
            doctor_id=body.doctor_id,
            slot_id=body.slot_id,
            call_session_id=body.call_session_id,
            idempotency_key=idem_key,
            patient_name=body.patient_name,
            reason_for_visit=body.reason_for_visit,
        )
    )
    if result.idempotent_replay:
        response.status_code = status.HTTP_200_OK
    return result


@router.post(
    "/cancel-appointment",
    response_model=CancelAppointmentResult,
    dependencies=[Depends(verify_worker_boundary_in_prod)],
)
async def tool_cancel_appointment(
    body: CancelAppointmentToolRequest,
    idempotency_key_header: str | None = Header(
        default=None, alias="Idempotency-Key", max_length=128
    ),
    cancellation_service: CancellationService = Depends(get_cancellation_service),
) -> CancelAppointmentResult:
    """Tool 3: Locate by confirmed phone, enforce ownership, and cancel appointment."""
    idem_key = _resolve_idempotency_key(idempotency_key_header, body.idempotency_key)
    return await cancellation_service.cancel_appointment(
        CancelAppointmentCommand(
            caller_phone=body.caller_phone,
            call_session_id=body.call_session_id,
            idempotency_key=idem_key,
            appointment_id=body.appointment_id,
            confirmation_code=body.confirmation_code,
            cancellation_reason=body.cancellation_reason,
        )
    )
