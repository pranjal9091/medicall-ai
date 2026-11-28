"""Appointment and tool mutation schemas."""

from __future__ import annotations

from datetime import datetime
from typing import Literal

from pydantic import BaseModel, Field

from medicall_api.db.models import AppointmentStatus
from medicall_api.schemas.common import PaginationMeta


class BookAppointmentCommand(BaseModel):
    caller_phone: str = Field(min_length=5, max_length=120)
    doctor_id: str = Field(min_length=1, max_length=36)
    slot_id: str = Field(min_length=1, max_length=36)
    call_session_id: str | None = Field(default=None, max_length=36)
    idempotency_key: str = Field(min_length=1, max_length=128)
    patient_name: str | None = Field(default=None, max_length=160)
    reason_for_visit: str | None = Field(default=None, max_length=240)


class BookAppointmentToolRequest(BaseModel):
    caller_phone: str = Field(min_length=5, max_length=120)
    doctor_id: str = Field(min_length=1, max_length=36)
    slot_id: str = Field(min_length=1, max_length=36)
    call_session_id: str | None = Field(default=None, max_length=36)
    idempotency_key: str | None = Field(default=None, min_length=1, max_length=128)
    patient_name: str | None = Field(default=None, max_length=160)
    reason_for_visit: str | None = Field(default=None, max_length=240)


class AppointmentDTO(BaseModel):
    id: str
    confirmation_code: str
    doctor_id: str
    doctor_name: str
    specialty: str
    clinic_room: str
    slot_id: str
    start_at_utc: datetime
    end_at_utc: datetime
    start_at_local: str
    end_at_local: str
    caller_phone_masked: str
    patient_name: str | None
    reason_for_visit: str | None
    status: AppointmentStatus
    booked_via_call_id: str | None
    cancelled_via_call_id: str | None
    cancellation_reason: str | None
    cancelled_at: datetime | None
    created_at: datetime


class AppointmentListResponse(BaseModel):
    items: list[AppointmentDTO]
    pagination: PaginationMeta


class AppointmentLookupResponse(BaseModel):
    call_session_id: str
    caller_phone_masked: str
    appointments: list[AppointmentDTO]


class BookAppointmentResult(BaseModel):
    status: Literal["BOOKED"] = "BOOKED"
    idempotent_replay: bool = False
    appointment: AppointmentDTO


class CancelAppointmentCommand(BaseModel):
    caller_phone: str = Field(min_length=5, max_length=120)
    call_session_id: str | None = Field(default=None, max_length=36)
    idempotency_key: str = Field(min_length=1, max_length=128)
    appointment_id: str | None = Field(default=None, max_length=36)
    confirmation_code: str | None = Field(default=None, max_length=24)
    cancellation_reason: str | None = Field(default=None, max_length=240)


class CancelAppointmentToolRequest(BaseModel):
    caller_phone: str = Field(min_length=5, max_length=120)
    call_session_id: str | None = Field(default=None, max_length=36)
    idempotency_key: str | None = Field(default=None, min_length=1, max_length=128)
    appointment_id: str | None = Field(default=None, max_length=36)
    confirmation_code: str | None = Field(default=None, max_length=24)
    cancellation_reason: str | None = Field(default=None, max_length=240)


class CancelAppointmentResult(BaseModel):
    status: Literal["CANCELLED", "SELECTION_REQUIRED"]
    idempotent_replay: bool = False
    cancelled_appointment: AppointmentDTO | None = None
    matching_appointments: list[AppointmentDTO] = Field(default_factory=list)
