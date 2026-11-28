"""Doctor and availability schemas."""

from __future__ import annotations

from datetime import date, datetime
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field

from medicall_api.db.models import SlotStatus
from medicall_api.schemas.common import PaginationMeta


class DoctorSummary(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: str
    slug: str
    full_name: str
    specialty: str
    clinic_room: str
    timezone: str
    slot_duration_minutes: int
    is_active: bool


class AvailableSlotDTO(BaseModel):
    slot_id: str
    doctor_id: str
    doctor_name: str
    specialty: str
    clinic_room: str
    timezone: str
    start_at_utc: datetime
    end_at_utc: datetime
    start_at_local: str
    end_at_local: str
    status: SlotStatus


class DoctorDetailResponse(DoctorSummary):
    bio: str
    created_at: datetime
    updated_at: datetime
    upcoming_available_slots: list[AvailableSlotDTO] = Field(default_factory=list)


class DoctorListResponse(BaseModel):
    items: list[DoctorSummary]
    pagination: PaginationMeta


class AvailabilityQuery(BaseModel):
    doctor_id: str | None = None
    doctor_name: str | None = Field(default=None, max_length=120)
    specialty: str | None = Field(default=None, max_length=120)
    preferred_date: date | None = None
    time_of_day: Literal["morning", "afternoon", "evening", "any"] = "any"
    limit: int = Field(default=5, ge=1, le=20)
    call_session_id: str | None = Field(default=None, max_length=36)


class AvailabilityResult(BaseModel):
    status: Literal["AVAILABLE", "NO_SLOTS"]
    matched_doctors: list[DoctorSummary]
    available_slots: list[AvailableSlotDTO]
    fallback_slots: list[AvailableSlotDTO] = Field(default_factory=list)
