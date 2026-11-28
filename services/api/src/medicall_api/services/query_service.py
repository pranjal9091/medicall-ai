"""Read-side dashboard query service for doctors, appointments, metrics, and tool activity."""

from __future__ import annotations

from datetime import date, datetime, timedelta
from typing import Literal

from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from medicall_api.config import Settings
from medicall_api.db.base import utc_now
from medicall_api.db.models import AppointmentStatus, ToolExecutionStatus
from medicall_api.errors import AppointmentNotFoundError, DoctorNotFoundError, InvalidDateRangeError
from medicall_api.repositories.appointment_repo import AppointmentRepository
from medicall_api.repositories.call_repo import CallSessionRepository
from medicall_api.repositories.doctor_repo import DoctorRepository
from medicall_api.schemas import (
    AppointmentDTO,
    AppointmentListResponse,
    DoctorDetailResponse,
    DoctorListResponse,
    OverviewMetricsResponse,
    PaginationMeta,
    ToolExecutionListResponse,
)
from medicall_api.services.mappers import (
    appointment_to_dto,
    doctor_to_summary,
    local_day_bounds_utc,
    resolve_zoneinfo,
    slot_to_dto,
    tool_log_to_dto,
)


class QueryService:
    """Orchestrates deterministic read-only queries for dashboard API endpoints."""

    def __init__(
        self,
        session_factory: async_sessionmaker[AsyncSession],
        settings: Settings,
    ) -> None:
        self._session_factory = session_factory
        self._settings = settings

    async def list_doctors(
        self,
        *,
        name: str | None = None,
        specialty: str | None = None,
        available_date: date | None = None,
        is_active: bool | None = True,
        limit: int = 20,
        offset: int = 0,
        now_utc: datetime | None = None,
    ) -> DoctorListResponse:
        now = now_utc or utc_now()
        day_start: datetime | None = None
        day_end: datetime | None = None

        if available_date is not None:
            clinic_tz = resolve_zoneinfo(self._settings.clinic_timezone)
            if available_date < now.astimezone(clinic_tz).date():
                raise InvalidDateRangeError(
                    "Cannot filter doctor availability for a past date.",
                    details={"available_date": available_date.isoformat()},
                )
            day_start_raw, day_end = local_day_bounds_utc(
                available_date, self._settings.clinic_timezone
            )
            min_lead = now + timedelta(minutes=self._settings.min_booking_lead_minutes)
            day_start = max(day_start_raw, min_lead)

        async with self._session_factory() as session:
            doctors, total = await DoctorRepository(session).list_filtered(
                name=name,
                specialty=specialty,
                is_active=is_active,
                available_start_utc=day_start,
                available_end_utc=day_end,
                limit=limit,
                offset=offset,
            )
            return DoctorListResponse(
                items=[doctor_to_summary(d) for d in doctors],
                pagination=PaginationMeta(total=total, limit=limit, offset=offset),
            )

    async def get_doctor_detail(
        self,
        doctor_id: str,
        *,
        now_utc: datetime | None = None,
    ) -> DoctorDetailResponse:
        now = now_utc or utc_now()
        min_start = now + timedelta(minutes=self._settings.min_booking_lead_minutes)

        async with self._session_factory() as session:
            repo = DoctorRepository(session)
            doctor = await repo.get_by_id(doctor_id)
            if doctor is None:
                raise DoctorNotFoundError(
                    "Requested doctor was not found.",
                    details={"doctor_id": doctor_id},
                )
            upcoming_rows = (
                await repo.list_available_slots(
                    doctor_ids=[doctor.id],
                    min_start_utc=min_start,
                    limit=20,
                )
                if doctor.is_active
                else []
            )
            summary = doctor_to_summary(doctor)
            return DoctorDetailResponse(
                **summary.model_dump(),
                bio=doctor.bio,
                created_at=doctor.created_at,
                updated_at=doctor.updated_at,
                upcoming_available_slots=[slot_to_dto(s, d) for s, d in upcoming_rows],
            )

    async def list_appointments(
        self,
        *,
        status: AppointmentStatus | None = None,
        doctor_id: str | None = None,
        date_from: date | None = None,
        date_to: date | None = None,
        sort_by: Literal["slot_start", "created_at"] = "slot_start",
        sort_order: Literal["asc", "desc"] = "asc",
        limit: int = 20,
        offset: int = 0,
    ) -> AppointmentListResponse:
        if date_from is not None and date_to is not None and date_to < date_from:
            raise InvalidDateRangeError(
                "date_to cannot be earlier than date_from.",
                details={"date_from": date_from.isoformat(), "date_to": date_to.isoformat()},
            )

        start_from_utc: datetime | None = None
        start_to_utc: datetime | None = None
        if date_from is not None:
            start_from_utc, _ = local_day_bounds_utc(date_from, self._settings.clinic_timezone)
        if date_to is not None:
            _, start_to_utc = local_day_bounds_utc(date_to, self._settings.clinic_timezone)

        async with self._session_factory() as session:
            rows, total = await AppointmentRepository(session).list_filtered_with_details(
                status=status,
                doctor_id=doctor_id,
                start_from_utc=start_from_utc,
                start_to_utc=start_to_utc,
                sort_by=sort_by,
                sort_order=sort_order,
                limit=limit,
                offset=offset,
            )
            return AppointmentListResponse(
                items=[appointment_to_dto(a, d, s) for a, d, s in rows],
                pagination=PaginationMeta(total=total, limit=limit, offset=offset),
            )

    async def get_appointment_detail(self, appointment_id: str) -> AppointmentDTO:
        async with self._session_factory() as session:
            row = await AppointmentRepository(session).get_by_id_with_details(appointment_id)
            if row is None:
                raise AppointmentNotFoundError(
                    "Requested appointment could not be found.",
                    details={"appointment_id": appointment_id},
                )
            appt, doc, slot = row
            return appointment_to_dto(appt, doc, slot)

    async def get_overview_metrics(
        self, *, now_utc: datetime | None = None
    ) -> OverviewMetricsResponse:
        now = now_utc or utc_now()
        clinic_today = now.astimezone(resolve_zoneinfo(self._settings.clinic_timezone)).date()
        day_start_utc, day_end_utc = local_day_bounds_utc(
            clinic_today, self._settings.clinic_timezone
        )

        async with self._session_factory() as session:
            appt_counts = await AppointmentRepository(session).get_overview_counts(
                day_start_utc=day_start_utc,
                day_end_utc=day_end_utc,
            )
            call_counts = await CallSessionRepository(session).get_call_overview_counts()

        return OverviewMetricsResponse(
            **appt_counts,
            **call_counts,
            generated_at_utc=now,
        )

    async def list_tool_activity(
        self,
        *,
        tool_name: str | None = None,
        status: ToolExecutionStatus | None = None,
        call_id: str | None = None,
        sort_order: Literal["asc", "desc"] = "desc",
        limit: int = 20,
        offset: int = 0,
    ) -> ToolExecutionListResponse:
        async with self._session_factory() as session:
            items, total = await CallSessionRepository(session).list_tool_executions(
                call_id=call_id,
                tool_name=tool_name,
                status=status,
                sort_order=sort_order,
                limit=limit,
                offset=offset,
            )
            return ToolExecutionListResponse(
                items=[tool_log_to_dto(item) for item in items],
                pagination=PaginationMeta(total=total, limit=limit, offset=offset),
            )
