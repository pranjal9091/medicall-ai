"""Tests for CancellationService, ownership, disambiguation, and rebooking regression."""

from __future__ import annotations

import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from medicall_api.config import Settings
from medicall_api.db.models import (
    Appointment,
    AppointmentStatus,
    DoctorSlot,
    PhoneVerificationState,
    SlotStatus,
)
from medicall_api.errors import (
    AppointmentAlreadyCancelledError,
    AppointmentNotFoundError,
    AppointmentOwnershipMismatchError,
    InvalidStateTransitionError,
    PhoneConfirmationRequiredError,
)
from medicall_api.schemas import BookAppointmentCommand, CancelAppointmentCommand
from medicall_api.services.booking_service import BookingService
from medicall_api.services.cancellation_service import CancellationService


async def test_cancellation_flow_ownership_history_and_rebooking_regression(
    session_factory: async_sessionmaker[AsyncSession],
    db_settings: Settings,
    create_doctor_with_slots,
    create_call_session,
) -> None:
    booking_svc = BookingService(session_factory, db_settings)
    cancel_svc = CancellationService(session_factory, db_settings)

    doc, slots = await create_doctor_with_slots(slot_offsets_hours=(24,))
    slot = slots[0]

    cs_owner = await create_call_session(phone="9876543210")
    booked = await booking_svc.book_appointment(
        BookAppointmentCommand(
            caller_phone="9876543210",
            doctor_id=doc.id,
            slot_id=slot.id,
            call_session_id=cs_owner.id,
            idempotency_key="book-before-cancel",
        )
    )
    appt_id = booked.appointment.id

    # Unverified caller cannot find or cancel appointments.
    unverified_cs = await create_call_session(
        phone="9876543210",
        verification_state=PhoneVerificationState.AWAITING_REPETITION,
    )
    with pytest.raises(PhoneConfirmationRequiredError):
        await cancel_svc.find_caller_appointments(
            caller_phone="9876543210", call_session_id=unverified_cs.id
        )
    with pytest.raises(PhoneConfirmationRequiredError):
        await cancel_svc.cancel_appointment(
            CancelAppointmentCommand(
                caller_phone="9876543210",
                call_session_id=unverified_cs.id,
                appointment_id=appt_id,
                idempotency_key="cancel-unverified",
            )
        )

    # Different caller owning a different verified phone is blocked by ownership check.
    cs_stranger = await create_call_session(phone="9811122334")
    with pytest.raises(AppointmentOwnershipMismatchError):
        await cancel_svc.cancel_appointment(
            CancelAppointmentCommand(
                caller_phone="9811122334",
                call_session_id=cs_stranger.id,
                appointment_id=appt_id,
                idempotency_key="cancel-stranger",
            )
        )

    # Missing appointment returns APPOINTMENT_NOT_FOUND.
    with pytest.raises(AppointmentNotFoundError):
        await cancel_svc.cancel_appointment(
            CancelAppointmentCommand(
                caller_phone="9876543210",
                call_session_id=cs_owner.id,
                appointment_id="does-not-exist",
                idempotency_key="cancel-missing",
            )
        )

    # Owner finds existing appointment via verified phone number.
    found_list = await cancel_svc.find_caller_appointments(
        caller_phone="+91 98765 43210",
        call_session_id=cs_owner.id,
    )
    assert len(found_list) == 1
    assert found_list[0].id == appt_id

    # Owner cancels appointment cleanly.
    cancelled = await cancel_svc.cancel_appointment(
        CancelAppointmentCommand(
            caller_phone="9876543210",
            call_session_id=cs_owner.id,
            appointment_id=appt_id,
            idempotency_key="cancel-owner-1",
            cancellation_reason="Rescheduled work travel",
        )
    )
    assert cancelled.status == "CANCELLED"
    assert cancelled.cancelled_appointment is not None
    assert cancelled.cancelled_appointment.status == AppointmentStatus.CANCELLED
    assert cancelled.cancelled_appointment.cancellation_reason == "Rescheduled work travel"

    # Idempotent replay returns cancelled result cleanly.
    replayed = await cancel_svc.cancel_appointment(
        CancelAppointmentCommand(
            caller_phone="9876543210",
            call_session_id=cs_owner.id,
            appointment_id=appt_id,
            idempotency_key="cancel-owner-1",
            cancellation_reason="Rescheduled work travel",
        )
    )
    assert replayed.idempotent_replay is True

    # Repeated cancellation with a NEW idempotency key raises APPOINTMENT_ALREADY_CANCELLED.
    with pytest.raises(AppointmentAlreadyCancelledError):
        await cancel_svc.cancel_appointment(
            CancelAppointmentCommand(
                caller_phone="9876543210",
                call_session_id=cs_owner.id,
                appointment_id=appt_id,
                idempotency_key="cancel-owner-2",
            )
        )

    # History is preserved in DB and slot is AVAILABLE again.
    async with session_factory() as session:
        hist_appt = (
            await session.execute(select(Appointment).where(Appointment.id == appt_id))
        ).scalar_one()
        assert hist_appt.status == AppointmentStatus.CANCELLED.value
        assert hist_appt.cancelled_at is not None

        released_slot = (
            await session.execute(select(DoctorSlot).where(DoctorSlot.id == slot.id))
        ).scalar_one()
        assert released_slot.status == SlotStatus.AVAILABLE.value

    # Regression check: another caller (or the same caller) can re-book the released slot cleanly.
    cs_new = await create_call_session(phone="9833344556")
    rebooked = await booking_svc.book_appointment(
        BookAppointmentCommand(
            caller_phone="9833344556",
            doctor_id=doc.id,
            slot_id=slot.id,
            call_session_id=cs_new.id,
            idempotency_key="rebook-released-slot",
        )
    )
    assert rebooked.status == "BOOKED"
    assert rebooked.appointment.id != appt_id


async def test_cancellation_multiple_appointments_does_not_guess(
    session_factory: async_sessionmaker[AsyncSession],
    db_settings: Settings,
    create_doctor_with_slots,
    create_call_session,
) -> None:
    booking_svc = BookingService(session_factory, db_settings)
    cancel_svc = CancellationService(session_factory, db_settings)

    doc1, slots1 = await create_doctor_with_slots(full_name="Dr. A", slot_offsets_hours=(24,))
    doc2, slots2 = await create_doctor_with_slots(full_name="Dr. B", slot_offsets_hours=(48,))
    cs = await create_call_session(phone="9876543210")

    b1 = await booking_svc.book_appointment(
        BookAppointmentCommand(
            caller_phone="9876543210",
            doctor_id=doc1.id,
            slot_id=slots1[0].id,
            call_session_id=cs.id,
            idempotency_key="multi-b1",
        )
    )
    b2 = await booking_svc.book_appointment(
        BookAppointmentCommand(
            caller_phone="9876543210",
            doctor_id=doc2.id,
            slot_id=slots2[0].id,
            call_session_id=cs.id,
            idempotency_key="multi-b2",
        )
    )

    # Without appointment_id / confirmation_code, multiple matches must NOT guess.
    selection = await cancel_svc.cancel_appointment(
        CancelAppointmentCommand(
            caller_phone="9876543210",
            call_session_id=cs.id,
            idempotency_key="multi-cancel-ambiguous",
        )
    )
    assert selection.status == "SELECTION_REQUIRED"
    assert selection.cancelled_appointment is None
    assert {a.id for a in selection.matching_appointments} == {
        b1.appointment.id,
        b2.appointment.id,
    }

    # Cancelling by explicit confirmation_code succeeds for b2 while leaving b1 CONFIRMED.
    res = await cancel_svc.cancel_appointment(
        CancelAppointmentCommand(
            caller_phone="9876543210",
            call_session_id=cs.id,
            confirmation_code=b2.appointment.confirmation_code,
            idempotency_key="multi-cancel-b2",
        )
    )
    assert res.status == "CANCELLED"
    assert res.cancelled_appointment is not None
    assert res.cancelled_appointment.id == b2.appointment.id

    remaining = await cancel_svc.find_caller_appointments(
        caller_phone="9876543210", call_session_id=cs.id
    )
    assert [a.id for a in remaining] == [b1.appointment.id]


async def test_cannot_cancel_past_or_completed_appointment(
    session_factory: async_sessionmaker[AsyncSession],
    db_settings: Settings,
    create_doctor_with_slots,
    create_call_session,
) -> None:
    booking_svc = BookingService(session_factory, db_settings)
    cancel_svc = CancellationService(session_factory, db_settings)

    doc, slots = await create_doctor_with_slots(slot_offsets_hours=(24,))
    cs = await create_call_session(phone="9876543210")
    booked = await booking_svc.book_appointment(
        BookAppointmentCommand(
            caller_phone="9876543210",
            doctor_id=doc.id,
            slot_id=slots[0].id,
            call_session_id=cs.id,
            idempotency_key="book-future-then-past",
        )
    )

    # Advance evaluation clock past the slot start time.
    future_clock = booked.appointment.start_at_utc
    with pytest.raises(InvalidStateTransitionError):
        await cancel_svc.cancel_appointment(
            CancelAppointmentCommand(
                caller_phone="9876543210",
                call_session_id=cs.id,
                appointment_id=booked.appointment.id,
                idempotency_key="cancel-in-past",
            ),
            now_utc=future_clock,
        )
