"""Doctor and slot persistence queries."""

from __future__ import annotations

from datetime import datetime

from sqlalchemy import ColumnElement, exists, func, select
from sqlalchemy.ext.asyncio import AsyncSession

from medicall_api.db.models import Doctor, DoctorSlot, SlotStatus


class DoctorRepository:
    """Read/lookup operations for doctors and their appointment slots."""

    def __init__(self, session: AsyncSession) -> None:
        self._session = session

    async def get_by_id(self, doctor_id: str) -> Doctor | None:
        stmt = select(Doctor).where(Doctor.id == doctor_id)
        return (await self._session.execute(stmt)).scalar_one_or_none()

    async def get_active_by_id(self, doctor_id: str) -> Doctor | None:
        stmt = select(Doctor).where(Doctor.id == doctor_id, Doctor.is_active.is_(True))
        return (await self._session.execute(stmt)).scalar_one_or_none()

    async def list_filtered(
        self,
        *,
        name: str | None = None,
        specialty: str | None = None,
        is_active: bool | None = True,
        available_start_utc: datetime | None = None,
        available_end_utc: datetime | None = None,
        limit: int = 20,
        offset: int = 0,
    ) -> tuple[list[Doctor], int]:
        conditions: list[ColumnElement[bool]] = []
        if is_active is not None:
            conditions.append(Doctor.is_active.is_(is_active))
        if specialty and specialty.strip():
            conditions.append(Doctor.specialty.ilike(f"%{specialty.strip()}%"))
        if name and name.strip():
            cleaned = name.strip()
            for prefix in ("dr.", "dr ", "doctor "):
                if cleaned.lower().startswith(prefix):
                    cleaned = cleaned[len(prefix) :].strip()
                    break
            if cleaned:
                conditions.append(Doctor.full_name.ilike(f"%{cleaned}%"))
        if available_start_utc is not None and available_end_utc is not None:
            slot_exists = exists(
                select(DoctorSlot.id).where(
                    DoctorSlot.doctor_id == Doctor.id,
                    DoctorSlot.status == SlotStatus.AVAILABLE.value,
                    DoctorSlot.start_at_utc >= available_start_utc,
                    DoctorSlot.start_at_utc < available_end_utc,
                )
            )
            conditions.append(slot_exists)

        count_stmt = select(func.count(Doctor.id)).where(*conditions)
        total = int((await self._session.execute(count_stmt)).scalar_one())

        stmt = (
            select(Doctor)
            .where(*conditions)
            .order_by(Doctor.full_name.asc(), Doctor.id.asc())
            .limit(limit)
            .offset(offset)
        )
        items = list((await self._session.execute(stmt)).scalars().all())
        return items, total

    async def list_active(
        self,
        *,
        specialty: str | None = None,
    ) -> list[Doctor]:
        stmt = select(Doctor).where(Doctor.is_active.is_(True))
        if specialty:
            stmt = stmt.where(Doctor.specialty.ilike(f"%{specialty.strip()}%"))
        stmt = stmt.order_by(Doctor.full_name.asc())
        return list((await self._session.execute(stmt)).scalars().all())

    async def find_active_by_name(self, name_query: str) -> list[Doctor]:
        cleaned = name_query.strip()
        for prefix in ("dr.", "dr ", "doctor "):
            if cleaned.lower().startswith(prefix):
                cleaned = cleaned[len(prefix) :].strip()
                break
        if not cleaned:
            return []
        stmt = (
            select(Doctor)
            .where(
                Doctor.is_active.is_(True),
                Doctor.full_name.ilike(f"%{cleaned}%"),
            )
            .order_by(Doctor.full_name.asc())
        )
        return list((await self._session.execute(stmt)).scalars().all())

    async def get_slot_by_id(self, slot_id: str) -> DoctorSlot | None:
        stmt = select(DoctorSlot).where(DoctorSlot.id == slot_id)
        return (await self._session.execute(stmt)).scalar_one_or_none()

    async def list_available_slots(
        self,
        *,
        doctor_ids: list[str],
        min_start_utc: datetime,
        max_start_utc: datetime | None = None,
        limit: int = 50,
    ) -> list[tuple[DoctorSlot, Doctor]]:
        if not doctor_ids:
            return []
        stmt = (
            select(DoctorSlot, Doctor)
            .join(Doctor, DoctorSlot.doctor_id == Doctor.id)
            .where(
                DoctorSlot.doctor_id.in_(doctor_ids),
                Doctor.is_active.is_(True),
                DoctorSlot.status == SlotStatus.AVAILABLE.value,
                DoctorSlot.start_at_utc >= min_start_utc,
            )
        )
        if max_start_utc is not None:
            stmt = stmt.where(DoctorSlot.start_at_utc < max_start_utc)
        stmt = stmt.order_by(
            DoctorSlot.start_at_utc.asc(),
            Doctor.full_name.asc(),
            DoctorSlot.id.asc(),
        ).limit(limit)
        rows = (await self._session.execute(stmt)).all()
        return [(row[0], row[1]) for row in rows]
