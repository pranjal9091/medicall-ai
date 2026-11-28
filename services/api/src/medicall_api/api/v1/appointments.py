"""Appointment query and verified caller-lookup REST endpoints."""

from __future__ import annotations

from datetime import date
from typing import Literal

from fastapi import APIRouter, Depends, Query
from pydantic import BaseModel, Field

from medicall_api.db.models import AppointmentStatus
from medicall_api.dependencies import (
    get_cancellation_service,
    get_query_service,
    verify_admin_token,
)
from medicall_api.schemas import (
    AppointmentDTO,
    AppointmentListResponse,
    AppointmentLookupResponse,
)
from medicall_api.services.cancellation_service import CancellationService
from medicall_api.services.phone_service import normalize_indian_phone
from medicall_api.services.query_service import QueryService

router = APIRouter(prefix="/api/v1/appointments", tags=["appointments"])


# Registered BEFORE `/{appointment_id}` so `/lookup` is never captured as an ID.
@router.get("/lookup", response_model=AppointmentLookupResponse)
async def lookup_caller_appointments(
    caller_phone: str = Query(min_length=5, max_length=120),
    call_session_id: str = Query(min_length=1, max_length=36),
    include_past: bool = Query(default=False),
    cancellation_service: CancellationService = Depends(get_cancellation_service),
) -> AppointmentLookupResponse:
    """Find confirmed appointments for a verified call session and phone number."""
    normalized = normalize_indian_phone(caller_phone)
    appointments = await cancellation_service.find_caller_appointments(
        caller_phone=caller_phone,
        call_session_id=call_session_id,
        include_past=include_past,
    )
    return AppointmentLookupResponse(
        call_session_id=call_session_id,
        caller_phone_masked=normalized.masked,
        appointments=appointments,
    )


@router.get("", response_model=AppointmentListResponse)
async def list_appointments(
    status: AppointmentStatus | None = Query(default=None),
    doctor_id: str | None = Query(default=None, max_length=36),
    date_from: date | None = Query(default=None),
    date_to: date | None = Query(default=None),
    sort_by: Literal["slot_start", "created_at"] = Query(default="slot_start"),
    sort_order: Literal["asc", "desc"] = Query(default="asc"),
    limit: int = Query(default=20, ge=1, le=100),
    offset: int = Query(default=0, ge=0),
    query_service: QueryService = Depends(get_query_service),
) -> AppointmentListResponse:
    """List appointments with status/doctor/date filtering, sorting, and masked phones."""
    return await query_service.list_appointments(
        status=status,
        doctor_id=doctor_id,
        date_from=date_from,
        date_to=date_to,
        sort_by=sort_by,
        sort_order=sort_order,
        limit=limit,
        offset=offset,
    )


@router.get("/{appointment_id}", response_model=AppointmentDTO)
async def get_appointment(
    appointment_id: str,
    query_service: QueryService = Depends(get_query_service),
) -> AppointmentDTO:
    """Retrieve appointment details by ID with masked caller phone."""
    return await query_service.get_appointment_detail(appointment_id)


class AdminCancelAppointmentRequest(BaseModel):
    cancellation_reason: str | None = Field(default=None, max_length=240)


@router.post(
    "/{appointment_id}/cancel",
    response_model=AppointmentDTO,
    dependencies=[Depends(verify_admin_token)],
)
async def cancel_appointment_by_id(
    appointment_id: str,
    body: AdminCancelAppointmentRequest | None = None,
    cancellation_service: CancellationService = Depends(get_cancellation_service),
) -> AppointmentDTO:
    """Administratively cancel an appointment and release its doctor slot."""
    reason = body.cancellation_reason if body else None
    return await cancellation_service.admin_cancel_appointment(
        appointment_id=appointment_id,
        cancellation_reason=reason,
    )
