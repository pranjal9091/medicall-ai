"""Appointment persistence queries and atomic mutations."""

from __future__ import annotations

from datetime import datetime
from typing import Literal

from sqlalchemy import case, func, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from medicall_api.db.models import Appointment, AppointmentStatus, Doctor, DoctorSlot, SlotStatus


class AppointmentRepository:
    """Data-access operations for appointments and atomic slot claiming/releasing."""

    def __init__(self, session: AsyncSession) -> None:
        self._session = session

    async def get_by_id_with_details(
        self, appointment_id: str
    ) -> tuple[Appointment, Doctor, DoctorSlot] | None:
        stmt = (
            select(Appointment, Doctor, DoctorSlot)
            .join(Doctor, Appointment.doctor_id == Doctor.id)
            .join(DoctorSlot, Appointment.slot_id == DoctorSlot.id)
            .where(Appointment.id == appointment_id)
        )
        row = (await self._session.execute(stmt)).one_or_none()
        if row is None:
            return None
        return (row[0], row[1], row[2])

    async def get_by_confirmation_code_with_details(
        self, confirmation_code: str
    ) -> tuple[Appointment, Doctor, DoctorSlot] | None:
        stmt = (
            select(Appointment, Doctor, DoctorSlot)
            .join(Doctor, Appointment.doctor_id == Doctor.id)
            .join(DoctorSlot, Appointment.slot_id == DoctorSlot.id)
            .where(Appointment.confirmation_code == confirmation_code.strip().upper())
        )
        row = (await self._session.execute(stmt)).one_or_none()
        if row is None:
            return None
        return (row[0], row[1], row[2])

    async def list_filtered_with_details(
        self,
        *,
        status: AppointmentStatus | None = None,
        doctor_id: str | None = None,
        start_from_utc: datetime | None = None,
        start_to_utc: datetime | None = None,
        sort_by: Literal["slot_start", "created_at"] = "slot_start",
        sort_order: Literal["asc", "desc"] = "asc",
        limit: int = 20,
        offset: int = 0,
    ) -> tuple[list[tuple[Appointment, Doctor, DoctorSlot]], int]:
        conditions = []
        if status is not None:
            conditions.append(Appointment.status == status.value)
        if doctor_id:
            conditions.append(Appointment.doctor_id == doctor_id)
        if start_from_utc is not None:
            conditions.append(DoctorSlot.start_at_utc >= start_from_utc)
        if start_to_utc is not None:
            conditions.append(DoctorSlot.start_at_utc < start_to_utc)

        count_stmt = (
            select(func.count(Appointment.id))
            .join(DoctorSlot, Appointment.slot_id == DoctorSlot.id)
            .where(*conditions)
        )
        total = int((await self._session.execute(count_stmt)).scalar_one())

        sort_col = DoctorSlot.start_at_utc if sort_by == "slot_start" else Appointment.created_at
        order_expr = sort_col.asc() if sort_order == "asc" else sort_col.desc()

        stmt = (
            select(Appointment, Doctor, DoctorSlot)
            .join(Doctor, Appointment.doctor_id == Doctor.id)
            .join(DoctorSlot, Appointment.slot_id == DoctorSlot.id)
            .where(*conditions)
            .order_by(order_expr, Appointment.id.asc())
            .limit(limit)
            .offset(offset)
        )
        rows = (await self._session.execute(stmt)).all()
        return [(row[0], row[1], row[2]) for row in rows], total

    async def get_overview_counts(
        self, *, day_start_utc: datetime, day_end_utc: datetime
    ) -> dict[str, int]:
        stmt = select(
            func.count(Appointment.id).label("total"),
            func.coalesce(
                func.sum(
                    case((Appointment.status == AppointmentStatus.CONFIRMED.value, 1), else_=0)
                ),
                0,
            ).label("confirmed"),
            func.coalesce(
                func.sum(
                    case((Appointment.status == AppointmentStatus.CANCELLED.value, 1), else_=0)
                ),
                0,
            ).label("cancelled"),
            func.coalesce(
                func.sum(
                    case(
                        (
                            (DoctorSlot.start_at_utc >= day_start_utc)
                            & (DoctorSlot.start_at_utc < day_end_utc),
                            1,
                        ),
                        else_=0,
                    )
                ),
                0,
            ).label("todays"),
        ).join(DoctorSlot, Appointment.slot_id == DoctorSlot.id)
        row = (await self._session.execute(stmt)).one()
        return {
            "total_appointments": int(row.total or 0),
            "confirmed_appointments": int(row.confirmed or 0),
            "cancelled_appointments": int(row.cancelled or 0),
            "todays_appointments": int(row.todays or 0),
        }

    async def list_confirmed_by_phone_with_details(
        self,
        caller_phone_e164: str,
        *,
        min_start_utc: datetime | None = None,
    ) -> list[tuple[Appointment, Doctor, DoctorSlot]]:
        stmt = (
            select(Appointment, Doctor, DoctorSlot)
            .join(Doctor, Appointment.doctor_id == Doctor.id)
            .join(DoctorSlot, Appointment.slot_id == DoctorSlot.id)
            .where(
                Appointment.caller_phone_e164 == caller_phone_e164,
                Appointment.status == AppointmentStatus.CONFIRMED.value,
            )
        )
        if min_start_utc is not None:
            stmt = stmt.where(DoctorSlot.start_at_utc >= min_start_utc)
        stmt = stmt.order_by(DoctorSlot.start_at_utc.asc(), Appointment.created_at.asc())
        rows = (await self._session.execute(stmt)).all()
        return [(row[0], row[1], row[2]) for row in rows]

    async def find_conflicting_confirmed_appointment(
        self,
        *,
        caller_phone_e164: str,
        slot_start_utc: datetime,
        slot_end_utc: datetime,
        doctor_id: str,
        same_day_start_utc: datetime,
        same_day_end_utc: datetime,
    ) -> Appointment | None:
        """Detect overlapping time slots or same-doctor same-day confirmed bookings."""
        stmt = (
            select(Appointment)
            .join(DoctorSlot, Appointment.slot_id == DoctorSlot.id)
            .where(
                Appointment.caller_phone_e164 == caller_phone_e164,
                Appointment.status == AppointmentStatus.CONFIRMED.value,
                (
                    (
                        (DoctorSlot.start_at_utc < slot_end_utc)
                        & (DoctorSlot.end_at_utc > slot_start_utc)
                    )
                    | (
                        (Appointment.doctor_id == doctor_id)
                        & (DoctorSlot.start_at_utc >= same_day_start_utc)
                        & (DoctorSlot.start_at_utc < same_day_end_utc)
                    )
                ),
            )
            .limit(1)
        )
        return (await self._session.execute(stmt)).scalar_one_or_none()

    async def claim_slot_atomically(
        self,
        *,
        slot_id: str,
        doctor_id: str,
        expected_version: int,
        updated_at: datetime,
    ) -> bool:
        """Atomically transition an AVAILABLE slot to BOOKED if version matches."""
        stmt = (
            update(DoctorSlot)
            .where(
                DoctorSlot.id == slot_id,
                DoctorSlot.doctor_id == doctor_id,
                DoctorSlot.status == SlotStatus.AVAILABLE.value,
                DoctorSlot.version == expected_version,
            )
            .values(
                status=SlotStatus.BOOKED.value,
                version=expected_version + 1,
                updated_at=updated_at,
            )
        )
        result = await self._session.execute(stmt)
        return (result.rowcount or 0) == 1  # type: ignore[attr-defined]

    async def cancel_appointment_atomically(
        self,
        *,
        appointment_id: str,
        expected_version: int,
        cancelled_via_call_id: str | None,
        cancellation_reason: str | None,
        cancelled_at: datetime,
    ) -> bool:
        """Atomically transition a CONFIRMED appointment to CANCELLED."""
        stmt = (
            update(Appointment)
            .where(
                Appointment.id == appointment_id,
                Appointment.status == AppointmentStatus.CONFIRMED.value,
                Appointment.version == expected_version,
            )
            .values(
                status=AppointmentStatus.CANCELLED.value,
                cancelled_at=cancelled_at,
                cancelled_via_call_id=cancelled_via_call_id,
                cancellation_reason=cancellation_reason,
                version=expected_version + 1,
                updated_at=cancelled_at,
            )
        )
        result = await self._session.execute(stmt)
        return (result.rowcount or 0) == 1  # type: ignore[attr-defined]

    async def release_slot_atomically(
        self,
        *,
        slot_id: str,
        updated_at: datetime,
    ) -> bool:
        """Release a BOOKED slot back to AVAILABLE upon cancellation."""
        stmt = (
            update(DoctorSlot)
            .where(
                DoctorSlot.id == slot_id,
                DoctorSlot.status == SlotStatus.BOOKED.value,
            )
            .values(
                status=SlotStatus.AVAILABLE.value,
                version=DoctorSlot.version + 1,
                updated_at=updated_at,
            )
        )
        result = await self._session.execute(stmt)
        return (result.rowcount or 0) == 1  # type: ignore[attr-defined]
