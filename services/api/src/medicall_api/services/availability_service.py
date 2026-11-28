"""Doctor availability lookup and slot recommendation service."""

from __future__ import annotations

from datetime import datetime, timedelta

from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from medicall_api.config import Settings
from medicall_api.db.base import utc_now
from medicall_api.db.models import Doctor
from medicall_api.errors import (
    AmbiguousDoctorError,
    DoctorNotFoundError,
    InvalidDateRangeError,
)
from medicall_api.repositories.doctor_repo import DoctorRepository
from medicall_api.schemas import AvailabilityQuery, AvailabilityResult, AvailableSlotDTO
from medicall_api.services.mappers import (
    classify_time_of_day,
    doctor_to_summary,
    local_day_bounds_utc,
    resolve_zoneinfo,
    slot_to_dto,
)


class AvailabilityService:
    """Deterministic doctor & slot availability checker."""

    def __init__(
        self,
        session_factory: async_sessionmaker[AsyncSession],
        settings: Settings,
    ) -> None:
        self._session_factory = session_factory
        self._settings = settings

    async def check_doctor_availability(
        self,
        query: AvailabilityQuery,
        *,
        now_utc: datetime | None = None,
    ) -> AvailabilityResult:
        """Retrieve deterministically sorted available slots matching doctor/specialty/date."""
        now = now_utc or utc_now()
        min_start_utc = now + timedelta(minutes=self._settings.min_booking_lead_minutes)

        async with self._session_factory() as session:
            repo = DoctorRepository(session)
            doctors = await self._resolve_doctors(repo, query)
            primary_tz = doctors[0].timezone if doctors else "Asia/Kolkata"

            max_start_utc: datetime | None = None
            window_start_utc = min_start_utc

            if query.preferred_date is not None:
                clinic_today = now.astimezone(resolve_zoneinfo(primary_tz)).date()
                if query.preferred_date < clinic_today:
                    raise InvalidDateRangeError(
                        "Cannot query availability for a past calendar date.",
                        details={"preferred_date": query.preferred_date.isoformat()},
                    )
                day_start_utc, day_end_utc = local_day_bounds_utc(query.preferred_date, primary_tz)
                window_start_utc = max(min_start_utc, day_start_utc)
                max_start_utc = day_end_utc

            doctor_ids = [d.id for d in doctors]
            raw_rows = await repo.list_available_slots(
                doctor_ids=doctor_ids,
                min_start_utc=window_start_utc,
                max_start_utc=max_start_utc,
                limit=max(query.limit * 4, 40),
            )

            filtered_slots: list[AvailableSlotDTO] = []
            for slot, doctor in raw_rows:
                if (
                    query.time_of_day != "any"
                    and classify_time_of_day(slot.start_at_utc, doctor.timezone)
                    != query.time_of_day
                ):
                    continue
                filtered_slots.append(slot_to_dto(slot, doctor))
                if len(filtered_slots) >= query.limit:
                    break

            fallback_slots: list[AvailableSlotDTO] = []
            if not filtered_slots and (
                query.preferred_date is not None or query.time_of_day != "any"
            ):
                fallback_rows = await repo.list_available_slots(
                    doctor_ids=doctor_ids,
                    min_start_utc=min_start_utc,
                    max_start_utc=None,
                    limit=min(query.limit, 5),
                )
                fallback_slots = [slot_to_dto(slot, doc) for slot, doc in fallback_rows]

            return AvailabilityResult(
                status="AVAILABLE" if filtered_slots else "NO_SLOTS",
                matched_doctors=[doctor_to_summary(d) for d in doctors],
                available_slots=filtered_slots,
                fallback_slots=fallback_slots,
            )

    async def _resolve_doctors(
        self, repo: DoctorRepository, query: AvailabilityQuery
    ) -> list[Doctor]:
        if query.doctor_id:
            doctor = await repo.get_active_by_id(query.doctor_id)
            if doctor is None:
                raise DoctorNotFoundError(
                    "Requested doctor was not found or is inactive.",
                    details={"doctor_id": query.doctor_id},
                )
            if query.specialty and query.specialty.strip().lower() not in doctor.specialty.lower():
                raise DoctorNotFoundError(
                    "Requested doctor does not match the specified specialty.",
                    details={"doctor_id": query.doctor_id, "specialty": query.specialty},
                )
            return [doctor]

        if query.doctor_name:
            matches = await repo.find_active_by_name(query.doctor_name)
            if query.specialty:
                spec_lower = query.specialty.strip().lower()
                matches = [d for d in matches if spec_lower in d.specialty.lower()]
            if not matches:
                raise DoctorNotFoundError(
                    "No active doctor matched the provided name.",
                    details={"doctor_name": query.doctor_name},
                )
            if len(matches) > 1:
                normalized_query = query.doctor_name.strip().lower()
                exact = [
                    d
                    for d in matches
                    if d.full_name.lower() == normalized_query
                    or d.full_name.lower().removeprefix("dr. ") == normalized_query
                ]
                if len(exact) == 1:
                    return exact
                raise AmbiguousDoctorError(
                    "Multiple doctors matched that name; please clarify.",
                    details={
                        "candidates": [
                            {
                                "doctor_id": d.id,
                                "full_name": d.full_name,
                                "specialty": d.specialty,
                            }
                            for d in matches
                        ]
                    },
                )
            return matches

        doctors = await repo.list_active(specialty=query.specialty)
        if not doctors:
            raise DoctorNotFoundError(
                "No active doctors found for the requested specialty.",
                details={"specialty": query.specialty},
            )
        return doctors
