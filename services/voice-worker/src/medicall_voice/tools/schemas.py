"""Pipecat FunctionSchema and Pydantic input definitions for the 3 mandatory tools."""

from __future__ import annotations

from datetime import date

from pipecat.adapters.llm.schemas.function_schema import FunctionSchema
from pipecat.adapters.llm.schemas.tools_schema import ToolsSchema
from pydantic import BaseModel, Field, field_validator

TOOL_NAMES: tuple[str, str, str] = (
    "check_doctor_availability",
    "book_appointment",
    "cancel_appointment",
)


class CheckDoctorAvailabilityInput(BaseModel):
    """Validated LLM arguments for check_doctor_availability."""

    doctor_id: str | None = Field(default=None, max_length=36)
    doctor_name: str | None = Field(default=None, max_length=120)
    specialty: str | None = Field(default=None, max_length=120)
    preferred_date: date | None = Field(default=None)
    time_of_day: str = Field(default="any")
    limit: int = Field(default=5, ge=1, le=20)

    @field_validator("doctor_id", "doctor_name", "specialty", mode="before")
    @classmethod
    def _strip_empty(cls, value: str | None) -> str | None:
        if value is None:
            return None
        cleaned = str(value).strip()
        return cleaned or None

    @field_validator("preferred_date", mode="before")
    @classmethod
    def _empty_date_to_none(cls, value: str | date | None) -> str | date | None:
        if isinstance(value, str) and not value.strip():
            return None
        return value

    @field_validator("time_of_day", mode="before")
    @classmethod
    def _normalize_time_of_day(cls, value: str | None) -> str:
        cleaned = (str(value).strip().lower() if value else "any") or "any"
        if cleaned not in {"morning", "afternoon", "evening", "any"}:
            raise ValueError("time_of_day must be one of: morning, afternoon, evening, any.")
        return cleaned


class BookAppointmentInput(BaseModel):
    """Validated LLM arguments for book_appointment."""

    caller_phone: str = Field(min_length=5, max_length=120)
    doctor_id: str = Field(min_length=1, max_length=36)
    slot_id: str = Field(min_length=1, max_length=36)
    patient_name: str | None = Field(default=None, max_length=160)
    reason_for_visit: str | None = Field(default=None, max_length=240)

    @field_validator("caller_phone", "doctor_id", "slot_id", mode="before")
    @classmethod
    def _require_non_blank(cls, value: str | None) -> str:
        cleaned = str(value).strip() if value is not None else ""
        if not cleaned:
            raise ValueError("Field cannot be empty.")
        return cleaned

    @field_validator("patient_name", "reason_for_visit", mode="before")
    @classmethod
    def _strip_optional(cls, value: str | None) -> str | None:
        if value is None:
            return None
        cleaned = str(value).strip()
        return cleaned or None


class CancelAppointmentInput(BaseModel):
    """Validated LLM arguments for cancel_appointment."""

    caller_phone: str = Field(min_length=5, max_length=120)
    appointment_id: str | None = Field(default=None, max_length=36)
    confirmation_code: str | None = Field(default=None, max_length=24)
    cancellation_reason: str | None = Field(default=None, max_length=240)

    @field_validator("caller_phone", mode="before")
    @classmethod
    def _require_phone(cls, value: str | None) -> str:
        cleaned = str(value).strip() if value is not None else ""
        if not cleaned:
            raise ValueError("caller_phone is required.")
        return cleaned

    @field_validator("appointment_id", "confirmation_code", "cancellation_reason", mode="before")
    @classmethod
    def _strip_optional(cls, value: str | None) -> str | None:
        if value is None:
            return None
        cleaned = str(value).strip()
        return cleaned or None


def build_appointment_tools_schema() -> ToolsSchema:
    """Build Pipecat ToolsSchema declaring strictly the 3 mandatory MediCall tools."""
    check_doctor_availability_schema = FunctionSchema(
        name="check_doctor_availability",
        description=(
            "Check MediCall Clinic doctor availability and upcoming open slots filtered by "
            "doctor name, medical specialty, local date (YYYY-MM-DD), or time of day."
        ),
        properties={
            "doctor_id": {
                "type": "string",
                "description": "Optional doctor UUID if already known from a prior tool result.",
            },
            "doctor_name": {
                "type": "string",
                "description": (
                    "Doctor's name or surname (for example 'Dr. Priya Sharma' or 'Sharma')."
                ),
            },
            "specialty": {
                "type": "string",
                "description": (
                    "Medical specialty such as Cardiology, Dermatology, Pediatrics, "
                    "Orthopedics, or General Medicine."
                ),
            },
            "preferred_date": {
                "type": "string",
                "description": "Optional preferred local appointment date in YYYY-MM-DD format.",
            },
            "time_of_day": {
                "type": "string",
                "enum": ["morning", "afternoon", "evening", "any"],
                "description": "Preferred time window: morning, afternoon, evening, or any.",
            },
            "limit": {
                "type": "integer",
                "description": "Maximum number of open slots to return (default 5).",
            },
        },
        required=[],
    )

    book_appointment_schema = FunctionSchema(
        name="book_appointment",
        description=(
            "Book an available doctor slot after the caller's 10-digit mobile number has been "
            "repeated back in full and explicitly confirmed by the caller."
        ),
        properties={
            "caller_phone": {
                "type": "string",
                "description": "Caller's explicitly confirmed 10-digit Indian mobile number.",
            },
            "doctor_id": {
                "type": "string",
                "description": "Doctor UUID returned by check_doctor_availability.",
            },
            "slot_id": {
                "type": "string",
                "description": "Slot UUID returned by check_doctor_availability.",
            },
            "patient_name": {
                "type": "string",
                "description": "Optional patient full name if provided by the caller.",
            },
            "reason_for_visit": {
                "type": "string",
                "description": "Optional brief reason for the clinic visit.",
            },
        },
        required=["caller_phone", "doctor_id", "slot_id"],
    )

    cancel_appointment_schema = FunctionSchema(
        name="cancel_appointment",
        description=(
            "Cancel or inspect existing confirmed appointments for the caller after their 10-digit "
            "mobile number has been repeated back in full and explicitly confirmed. If the caller "
            "has not identified which appointment to cancel yet, omit appointment_id and "
            "confirmation_code first so matching appointments can be returned."
        ),
        properties={
            "caller_phone": {
                "type": "string",
                "description": "Caller's explicitly confirmed 10-digit Indian mobile number.",
            },
            "appointment_id": {
                "type": "string",
                "description": "Specific appointment UUID to cancel when known.",
            },
            "confirmation_code": {
                "type": "string",
                "description": (
                    "Appointment confirmation code (e.g. MC-1234) when spoken by caller."
                ),
            },
            "cancellation_reason": {
                "type": "string",
                "description": "Optional brief reason for cancelling the appointment.",
            },
        },
        required=["caller_phone"],
    )

    return ToolsSchema(
        standard_tools=[
            check_doctor_availability_schema,
            book_appointment_schema,
            cancel_appointment_schema,
        ]
    )
