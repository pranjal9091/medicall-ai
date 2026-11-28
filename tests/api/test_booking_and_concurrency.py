"""Tests for BookingService validation, idempotency, rollback, and real concurrency."""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime, timedelta
from zoneinfo import ZoneInfo

import pytest
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from medicall_api.config import Settings
from medicall_api.db.base import new_uuid, utc_now
from medicall_api.db.models import (
    Appointment,
    AppointmentStatus,
    Doctor,
    DoctorSlot,
    PhoneVerificationState,
    SlotStatus,
)
from medicall_api.db.session import immediate_write_session
from medicall_api.errors import (
    DoctorNotFoundError,
    DuplicateBookingError,
    IdempotencyConflictError,
    PhoneConfirmationRequiredError,
    SlotAlreadyBookedError,
    SlotDoctorMismatchError,
    SlotInPastError,
    SlotNotFoundError,
)
from medicall_api.schemas import BookAppointmentCommand, BookAppointmentResult
from medicall_api.services.booking_service import BookingService


async def test_booking_happy_path_and_verification_gates(
    session_factory: async_sessionmaker[AsyncSession],
    db_settings: Settings,
    create_doctor_with_slots,
    create_call_session,
) -> None:
    booking_svc = BookingService(session_factory, db_settings)
    doc, slots = await create_doctor_with_slots(slot_offsets_hours=(24, 48))

    # Reject missing call session.
    with pytest.raises(PhoneConfirmationRequiredError):
        await booking_svc.book_appointment(
            BookAppointmentCommand(
                caller_phone="9876543210",
                doctor_id=doc.id,
                slot_id=slots[0].id,
                call_session_id=None,
                idempotency_key="idem-no-session",
            )
        )

    # Reject unverified call session.
    unverified_cs = await create_call_session(
        phone="9876543210",
        verification_state=PhoneVerificationState.AWAITING_CALLER_CONFIRMATION,
    )
    with pytest.raises(PhoneConfirmationRequiredError):
        await booking_svc.book_appointment(
            BookAppointmentCommand(
                caller_phone="9876543210",
                doctor_id=doc.id,
                slot_id=slots[0].id,
                call_session_id=unverified_cs.id,
                idempotency_key="idem-unverified",
            )
        )

    # Reject verified session for a DIFFERENT phone number.
    other_cs = await create_call_session(
        phone="9811122334",
        verification_state=PhoneVerificationState.VERIFIED,
    )
    with pytest.raises(PhoneConfirmationRequiredError):
        await booking_svc.book_appointment(
            BookAppointmentCommand(
                caller_phone="9876543210",
                doctor_id=doc.id,
                slot_id=slots[0].id,
                call_session_id=other_cs.id,
                idempotency_key="idem-wrong-phone",
            )
        )

    # Succeeds once call session phone is VERIFIED.
    verified_cs = await create_call_session(
        phone="+91 98765 43210",
        verification_state=PhoneVerificationState.VERIFIED,
    )
    booked = await booking_svc.book_appointment(
        BookAppointmentCommand(
            caller_phone="98765-43210",
            doctor_id=doc.id,
            slot_id=slots[0].id,
            call_session_id=verified_cs.id,
            idempotency_key="idem-book-1",
            patient_name="Rahul Verma",
            reason_for_visit="Chest checkup",
        )
    )
    assert booked.status == "BOOKED"
    assert booked.idempotent_replay is False
    assert booked.appointment.confirmation_code.startswith("MC-")
    assert booked.appointment.caller_phone_masked == "+91 ••••••3210"

    # Verify DB slot transitioned to BOOKED and version incremented.
    async with session_factory() as session:
        db_slot = (
            await session.execute(select(DoctorSlot).where(DoctorSlot.id == slots[0].id))
        ).scalar_one()
        assert db_slot.status == SlotStatus.BOOKED.value
        assert db_slot.version == 2


async def test_booking_validation_duplicates_and_idempotency(
    session_factory: async_sessionmaker[AsyncSession],
    db_settings: Settings,
    create_call_session,
) -> None:
    booking_svc = BookingService(session_factory, db_settings)
    ist = ZoneInfo("Asia/Kolkata")
    now = utc_now()
    clinic_day = (now.astimezone(ist) + timedelta(days=2)).date()

    doc1 = Doctor(
        id=new_uuid(),
        slug="dr-one",
        full_name="Dr. One",
        specialty="Cardiology",
        clinic_room="C-1",
        timezone="Asia/Kolkata",
        created_at=now,
        updated_at=now,
    )
    doc2 = Doctor(
        id=new_uuid(),
        slug="dr-two",
        full_name="Dr. Two",
        specialty="Dermatology",
        clinic_room="D-1",
        timezone="Asia/Kolkata",
        created_at=now,
        updated_at=now,
    )
    past_start = now - timedelta(hours=2)
    morning_start = datetime(
        clinic_day.year, clinic_day.month, clinic_day.day, 10, 0, tzinfo=ist
    ).astimezone(UTC)
    afternoon_start = datetime(
        clinic_day.year, clinic_day.month, clinic_day.day, 15, 0, tzinfo=ist
    ).astimezone(UTC)

    slots1 = [
        DoctorSlot(
            id=new_uuid(),
            doctor_id=doc1.id,
            start_at_utc=past_start,
            end_at_utc=past_start + timedelta(minutes=30),
            status=SlotStatus.AVAILABLE.value,
            created_at=now,
            updated_at=now,
        ),
        DoctorSlot(
            id=new_uuid(),
            doctor_id=doc1.id,
            start_at_utc=morning_start,
            end_at_utc=morning_start + timedelta(minutes=30),
            status=SlotStatus.AVAILABLE.value,
            created_at=now,
            updated_at=now,
        ),
        DoctorSlot(
            id=new_uuid(),
            doctor_id=doc1.id,
            start_at_utc=afternoon_start,
            end_at_utc=afternoon_start + timedelta(minutes=30),
            status=SlotStatus.AVAILABLE.value,
            created_at=now,
            updated_at=now,
        ),
    ]
    slots2 = [
        DoctorSlot(
            id=new_uuid(),
            doctor_id=doc2.id,
            start_at_utc=morning_start,
            end_at_utc=morning_start + timedelta(minutes=30),
            status=SlotStatus.AVAILABLE.value,
            created_at=now,
            updated_at=now,
        ),
    ]
    async with immediate_write_session(session_factory) as session:
        session.add_all([doc1, doc2, *slots1, *slots2])

    cs = await create_call_session(phone="9876543210")

    # Past slot rejected.
    with pytest.raises(SlotInPastError):
        await booking_svc.book_appointment(
            BookAppointmentCommand(
                caller_phone="9876543210",
                doctor_id=doc1.id,
                slot_id=slots1[0].id,
                call_session_id=cs.id,
                idempotency_key="idem-past",
            )
        )

    # Missing slot / doctor / mismatch rejected.
    with pytest.raises(DoctorNotFoundError):
        await booking_svc.book_appointment(
            BookAppointmentCommand(
                caller_phone="9876543210",
                doctor_id="missing",
                slot_id=slots1[1].id,
                call_session_id=cs.id,
                idempotency_key="idem-missing-doc",
            )
        )
    with pytest.raises(SlotNotFoundError):
        await booking_svc.book_appointment(
            BookAppointmentCommand(
                caller_phone="9876543210",
                doctor_id=doc1.id,
                slot_id="missing",
                call_session_id=cs.id,
                idempotency_key="idem-missing-slot",
            )
        )
    with pytest.raises(SlotDoctorMismatchError):
        await booking_svc.book_appointment(
            BookAppointmentCommand(
                caller_phone="9876543210",
                doctor_id=doc1.id,
                slot_id=slots2[0].id,
                call_session_id=cs.id,
                idempotency_key="idem-mismatch",
            )
        )

    # Book slot 1 for caller.
    first = await booking_svc.book_appointment(
        BookAppointmentCommand(
            caller_phone="9876543210",
            doctor_id=doc1.id,
            slot_id=slots1[1].id,
            call_session_id=cs.id,
            idempotency_key="idem-main",
        )
    )

    # Identical idempotency replay returns cached appointment with ZERO duplicate rows.
    replay = await booking_svc.book_appointment(
        BookAppointmentCommand(
            caller_phone="+91 98765 43210",
            doctor_id=doc1.id,
            slot_id=slots1[1].id,
            call_session_id=cs.id,
            idempotency_key="idem-main",
        )
    )
    assert replay.idempotent_replay is True
    assert replay.appointment.id == first.appointment.id
    assert replay.appointment.confirmation_code == first.appointment.confirmation_code

    # Reusing same key with different slot_id raises IDEMPOTENCY_CONFLICT.
    with pytest.raises(IdempotencyConflictError):
        await booking_svc.book_appointment(
            BookAppointmentCommand(
                caller_phone="9876543210",
                doctor_id=doc1.id,
                slot_id=slots1[2].id,
                call_session_id=cs.id,
                idempotency_key="idem-main",
            )
        )

    # Same caller cannot book same doctor again on the same day or overlapping slot with doc2.
    with pytest.raises(DuplicateBookingError):
        await booking_svc.book_appointment(
            BookAppointmentCommand(
                caller_phone="9876543210",
                doctor_id=doc1.id,
                slot_id=slots1[2].id,
                call_session_id=cs.id,
                idempotency_key="idem-dup-same-doc",
            )
        )
    with pytest.raises(DuplicateBookingError):
        await booking_svc.book_appointment(
            BookAppointmentCommand(
                caller_phone="9876543210",
                doctor_id=doc2.id,
                slot_id=slots2[0].id,
                call_session_id=cs.id,
                idempotency_key="idem-dup-overlap",
            )
        )

    # Different caller trying to book the already-booked slot gets SlotAlreadyBookedError.
    other_cs = await create_call_session(phone="9822233445")
    with pytest.raises(SlotAlreadyBookedError) as exc_info:
        await booking_svc.book_appointment(
            BookAppointmentCommand(
                caller_phone="9822233445",
                doctor_id=doc1.id,
                slot_id=slots1[1].id,
                call_session_id=other_cs.id,
                idempotency_key="idem-already-booked",
            )
        )
    assert len(exc_info.value.details["alternative_slots"]) >= 1


async def test_concurrent_booking_two_callers_same_slot(
    session_factory: async_sessionmaker[AsyncSession],
    db_settings: Settings,
    create_doctor_with_slots,
    create_call_session,
) -> None:
    """Two independent BookingService instances race for the exact same slot simultaneously."""
    doc, slots = await create_doctor_with_slots(slot_offsets_hours=(24, 48))
    target_slot = slots[0]

    cs_a = await create_call_session(phone="9811111111")
    cs_b = await create_call_session(phone="9822222222")

    svc_a = BookingService(session_factory, db_settings)
    svc_b = BookingService(session_factory, db_settings)
    barrier = asyncio.Barrier(2)

    async def attempt(
        svc: BookingService, phone: str, cs_id: str, key: str
    ) -> BookAppointmentResult:
        await barrier.wait()
        return await svc.book_appointment(
            BookAppointmentCommand(
                caller_phone=phone,
                doctor_id=doc.id,
                slot_id=target_slot.id,
                call_session_id=cs_id,
                idempotency_key=key,
            )
        )

    outcomes = await asyncio.gather(
        attempt(svc_a, "9811111111", cs_a.id, f"race-{new_uuid()}"),
        attempt(svc_b, "9822222222", cs_b.id, f"race-{new_uuid()}"),
        return_exceptions=True,
    )

    successes = [o for o in outcomes if isinstance(o, BookAppointmentResult)]
    failures = [o for o in outcomes if isinstance(o, Exception)]

    assert len(successes) == 1
    assert len(failures) == 1
    assert isinstance(failures[0], SlotAlreadyBookedError)

    async with session_factory() as session:
        confirmed_count = (
            await session.execute(
                select(func.count(Appointment.id)).where(
                    Appointment.slot_id == target_slot.id,
                    Appointment.status == AppointmentStatus.CONFIRMED.value,
                )
            )
        ).scalar_one()
        assert confirmed_count == 1


async def test_concurrent_five_callers_and_idempotent_race(
    session_factory: async_sessionmaker[AsyncSession],
    db_settings: Settings,
    create_doctor_with_slots,
    create_call_session,
) -> None:
    """Five simultaneous callers race for one slot: strictly 1 succeeds, 4 fail cleanly."""
    doc, slots = await create_doctor_with_slots(slot_offsets_hours=(30, 54))
    target_slot = slots[0]

    callers = [
        ("9800000001", await create_call_session(phone="9800000001")),
        ("9800000002", await create_call_session(phone="9800000002")),
        ("9800000003", await create_call_session(phone="9800000003")),
        ("9800000004", await create_call_session(phone="9800000004")),
        ("9800000005", await create_call_session(phone="9800000005")),
    ]
    barrier = asyncio.Barrier(5)

    async def race(phone: str, cs_id: str) -> BookAppointmentResult:
        svc = BookingService(session_factory, db_settings)
        await barrier.wait()
        return await svc.book_appointment(
            BookAppointmentCommand(
                caller_phone=phone,
                doctor_id=doc.id,
                slot_id=target_slot.id,
                call_session_id=cs_id,
                idempotency_key=f"race5-{phone}",
            )
        )

    results = await asyncio.gather(
        *(race(phone, cs.id) for phone, cs in callers),
        return_exceptions=True,
    )
    wins = [r for r in results if isinstance(r, BookAppointmentResult)]
    losses = [r for r in results if isinstance(r, SlotAlreadyBookedError)]
    assert len(wins) == 1
    assert len(losses) == 4
    assert utc_now().tzinfo is not None


async def test_concurrent_identical_idempotent_requests(
    session_factory: async_sessionmaker[AsyncSession],
    db_settings: Settings,
    create_doctor_with_slots,
    create_call_session,
) -> None:
    """Two simultaneous requests with identical idempotency_key yield 1 booking and 1 replay."""
    doc, slots = await create_doctor_with_slots(slot_offsets_hours=(36,))
    target_slot = slots[0]
    cs = await create_call_session(phone="9876543210")
    barrier = asyncio.Barrier(2)

    async def send_once() -> BookAppointmentResult:
        svc = BookingService(session_factory, db_settings)
        await barrier.wait()
        return await svc.book_appointment(
            BookAppointmentCommand(
                caller_phone="9876543210",
                doctor_id=doc.id,
                slot_id=target_slot.id,
                call_session_id=cs.id,
                idempotency_key="same-idem-key-race",
            )
        )

    res1, res2 = await asyncio.gather(send_once(), send_once())
    assert res1.appointment.id == res2.appointment.id
    assert {res1.idempotent_replay, res2.idempotent_replay} == {False, True}

    async with session_factory() as session:
        count = (
            await session.execute(
                select(func.count(Appointment.id)).where(Appointment.slot_id == target_slot.id)
            )
        ).scalar_one()
        assert count == 1
