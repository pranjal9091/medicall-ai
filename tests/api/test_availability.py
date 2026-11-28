"""Tests for AvailabilityService doctor lookup, sorting, date/time filtering, and errors."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from zoneinfo import ZoneInfo

import pytest
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from medicall_api.config import Settings
from medicall_api.db.base import new_uuid, utc_now
from medicall_api.db.models import Doctor, DoctorSlot, SlotStatus
from medicall_api.db.session import immediate_write_session
from medicall_api.errors import (
    AmbiguousDoctorError,
    DoctorNotFoundError,
    InvalidDateRangeError,
)
from medicall_api.schemas import AvailabilityQuery
from medicall_api.services.availability_service import AvailabilityService

IST = ZoneInfo("Asia/Kolkata")


async def test_availability_by_doctor_specialty_date_and_time_of_day(
    session_factory: async_sessionmaker[AsyncSession],
    db_settings: Settings,
) -> None:
    service = AvailabilityService(session_factory, db_settings)
    now_utc = datetime(2026, 12, 1, 3, 0, tzinfo=UTC)  # 08:30 IST
    target_date_ist = (now_utc.astimezone(IST) + timedelta(days=1)).date()

    doc_cardio = Doctor(
        id=new_uuid(),
        slug="dr-aarav-sharma",
        full_name="Dr. Aarav Sharma",
        specialty="Cardiology",
        clinic_room="C-101",
        timezone="Asia/Kolkata",
        is_active=True,
        created_at=now_utc,
        updated_at=now_utc,
    )
    doc_derm = Doctor(
        id=new_uuid(),
        slug="dr-priya-nair",
        full_name="Dr. Priya Nair",
        specialty="Dermatology",
        clinic_room="D-201",
        timezone="Asia/Kolkata",
        is_active=True,
        created_at=now_utc,
        updated_at=now_utc,
    )

    morning_start = datetime(
        target_date_ist.year, target_date_ist.month, target_date_ist.day, 10, 0, tzinfo=IST
    ).astimezone(UTC)
    afternoon_start = datetime(
        target_date_ist.year, target_date_ist.month, target_date_ist.day, 15, 0, tzinfo=IST
    ).astimezone(UTC)
    booked_start = datetime(
        target_date_ist.year, target_date_ist.month, target_date_ist.day, 11, 0, tzinfo=IST
    ).astimezone(UTC)

    slots = [
        DoctorSlot(
            id=new_uuid(),
            doctor_id=doc_cardio.id,
            start_at_utc=afternoon_start,
            end_at_utc=afternoon_start + timedelta(minutes=30),
            status=SlotStatus.AVAILABLE.value,
            created_at=now_utc,
            updated_at=now_utc,
        ),
        DoctorSlot(
            id=new_uuid(),
            doctor_id=doc_cardio.id,
            start_at_utc=morning_start,
            end_at_utc=morning_start + timedelta(minutes=30),
            status=SlotStatus.AVAILABLE.value,
            created_at=now_utc,
            updated_at=now_utc,
        ),
        DoctorSlot(
            id=new_uuid(),
            doctor_id=doc_cardio.id,
            start_at_utc=booked_start,
            end_at_utc=booked_start + timedelta(minutes=30),
            status=SlotStatus.BOOKED.value,
            created_at=now_utc,
            updated_at=now_utc,
        ),
        DoctorSlot(
            id=new_uuid(),
            doctor_id=doc_derm.id,
            start_at_utc=morning_start,
            end_at_utc=morning_start + timedelta(minutes=30),
            status=SlotStatus.AVAILABLE.value,
            created_at=now_utc,
            updated_at=now_utc,
        ),
    ]

    async with immediate_write_session(session_factory) as session:
        session.add_all([doc_cardio, doc_derm, *slots])

    # Lookup by doctor_name without "Dr." prefix; sorted chronologically.
    by_name = await service.check_doctor_availability(
        AvailabilityQuery(doctor_name="Aarav Sharma", preferred_date=target_date_ist),
        now_utc=now_utc,
    )
    assert by_name.status == "AVAILABLE"
    assert len(by_name.available_slots) == 2
    assert by_name.available_slots[0].start_at_utc == morning_start
    assert by_name.available_slots[1].start_at_utc == afternoon_start

    # Specialty + time_of_day filter.
    by_spec = await service.check_doctor_availability(
        AvailabilityQuery(specialty="Dermatology", time_of_day="morning"),
        now_utc=now_utc,
    )
    assert by_spec.status == "AVAILABLE"
    assert len(by_spec.available_slots) == 1
    assert by_spec.available_slots[0].doctor_id == doc_derm.id


async def test_availability_empty_returns_fallback_and_handles_errors(
    session_factory: async_sessionmaker[AsyncSession],
    db_settings: Settings,
    create_doctor_with_slots,
) -> None:
    service = AvailabilityService(session_factory, db_settings)
    doc, _ = await create_doctor_with_slots(
        full_name="Dr. Neha Sharma",
        specialty="Cardiology",
        slot_offsets_hours=(48,),
    )
    doc2, _ = await create_doctor_with_slots(
        full_name="Dr. Arjun Sharma",
        specialty="ENT",
        slot_offsets_hours=(48,),
    )
    assert doc.id != doc2.id

    # Query empty date -> NO_SLOTS + fallback_slots from future dates.
    now = utc_now()
    empty_date = (now.astimezone(IST) + timedelta(days=5)).date()
    res = await service.check_doctor_availability(
        AvailabilityQuery(doctor_id=doc.id, preferred_date=empty_date),
        now_utc=now,
    )
    assert res.status == "NO_SLOTS"
    assert res.available_slots == []
    assert len(res.fallback_slots) == 1

    # Past date rejected.
    with pytest.raises(InvalidDateRangeError):
        await service.check_doctor_availability(
            AvailabilityQuery(
                doctor_id=doc.id,
                preferred_date=now.astimezone(IST).date() - timedelta(days=1),
            ),
            now_utc=now,
        )

    # Missing doctor rejected.
    with pytest.raises(DoctorNotFoundError):
        await service.check_doctor_availability(
            AvailabilityQuery(doctor_id="nonexistent"),
            now_utc=now,
        )

    # Ambiguous partial name rejected cleanly instead of guessing.
    with pytest.raises(AmbiguousDoctorError) as exc_info:
        await service.check_doctor_availability(
            AvailabilityQuery(doctor_name="Sharma"),
            now_utc=now,
        )
    assert len(exc_info.value.details["candidates"]) == 2
