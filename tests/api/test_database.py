"""Database reliability, Alembic migration, constraint, and seed idempotency tests."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest
from sqlalchemy import func, inspect, select, text
from sqlalchemy.exc import IntegrityError, StatementError
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, async_sessionmaker

from medicall_api.db.base import new_uuid, utc_now
from medicall_api.db.models import (
    Appointment,
    AppointmentStatus,
    Doctor,
    DoctorSlot,
    SlotStatus,
)
from medicall_api.db.seed import SEED_DOCTORS, seed_database
from medicall_api.db.session import immediate_write_session


async def test_alembic_creates_all_seven_tables(db_engine: AsyncEngine) -> None:
    expected_tables = {
        "doctors",
        "doctor_slots",
        "appointments",
        "call_sessions",
        "call_transcript_turns",
        "tool_execution_logs",
        "idempotency_records",
    }

    async with db_engine.connect() as conn:
        table_names = await conn.run_sync(
            lambda sync_conn: set(inspect(sync_conn).get_table_names())
        )
        wal_mode = (await conn.execute(text("PRAGMA journal_mode;"))).scalar_one()
        fk_enabled = (await conn.execute(text("PRAGMA foreign_keys;"))).scalar_one()

    assert expected_tables.issubset(table_names)
    assert str(wal_mode).lower() == "wal"
    assert fk_enabled == 1


async def test_foreign_key_enforcement_and_utc_roundtrip(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    now = utc_now()
    with pytest.raises(IntegrityError):
        async with immediate_write_session(session_factory) as session:
            session.add(
                DoctorSlot(
                    id=new_uuid(),
                    doctor_id="missing-doctor-id",
                    start_at_utc=now + timedelta(hours=2),
                    end_at_utc=now + timedelta(hours=2, minutes=30),
                    status=SlotStatus.AVAILABLE.value,
                )
            )

    # Naive datetimes must be rejected loudly at the persistence boundary.
    naive_dt = datetime(2026, 12, 1, 10, 0)
    with pytest.raises(StatementError, match="Timezone-aware datetime"):
        async with immediate_write_session(session_factory) as session:
            session.add(
                Doctor(
                    id=new_uuid(),
                    slug="naive-test",
                    full_name="Dr. Test",
                    specialty="ENT",
                    clinic_room="E-1",
                    created_at=naive_dt,
                    updated_at=naive_dt,
                )
            )


async def test_partial_unique_index_allows_rebook_after_cancel_only(
    session_factory: async_sessionmaker[AsyncSession],
    create_doctor_with_slots,
) -> None:
    doc, slots = await create_doctor_with_slots(slot_offsets_hours=(24,))
    slot = slots[0]
    now = utc_now()

    async with immediate_write_session(session_factory) as session:
        session.add(
            Appointment(
                id=new_uuid(),
                confirmation_code="MC-PART01",
                doctor_id=doc.id,
                slot_id=slot.id,
                caller_phone_e164="+919876543210",
                caller_phone_masked="+91 ••••••3210",
                status=AppointmentStatus.CONFIRMED.value,
                created_at=now,
                updated_at=now,
            )
        )

    # Second CONFIRMED appointment for same slot_id must fail at DB index level.
    with pytest.raises(IntegrityError):
        async with immediate_write_session(session_factory) as session:
            session.add(
                Appointment(
                    id=new_uuid(),
                    confirmation_code="MC-PART02",
                    doctor_id=doc.id,
                    slot_id=slot.id,
                    caller_phone_e164="+919876543211",
                    caller_phone_masked="+91 ••••••3211",
                    status=AppointmentStatus.CONFIRMED.value,
                    created_at=now,
                    updated_at=now,
                )
            )

    # Cancel first appointment; a new CONFIRMED appointment for the same slot_id is now allowed.
    async with immediate_write_session(session_factory) as session:
        appt = (
            await session.execute(
                select(Appointment).where(Appointment.confirmation_code == "MC-PART01")
            )
        ).scalar_one()
        appt.status = AppointmentStatus.CANCELLED.value
        appt.cancelled_at = now

    async with immediate_write_session(session_factory) as session:
        session.add(
            Appointment(
                id=new_uuid(),
                confirmation_code="MC-PART03",
                doctor_id=doc.id,
                slot_id=slot.id,
                caller_phone_e164="+919876543212",
                caller_phone_masked="+91 ••••••3212",
                status=AppointmentStatus.CONFIRMED.value,
                created_at=now,
                updated_at=now,
            )
        )

    async with session_factory() as session:
        loaded = (
            (await session.execute(select(Appointment).where(Appointment.slot_id == slot.id)))
            .scalars()
            .all()
        )
        assert len(loaded) == 2
        assert loaded[0].created_at.tzinfo == UTC


async def test_transaction_rollback_leaves_no_partial_state(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    doc_id = new_uuid()
    with pytest.raises(RuntimeError, match="forced failure"):
        async with immediate_write_session(session_factory) as session:
            session.add(
                Doctor(
                    id=doc_id,
                    slug="rollback-doc",
                    full_name="Dr. Rollback",
                    specialty="Neurology",
                    clinic_room="N-1",
                )
            )
            await session.flush()
            raise RuntimeError("forced failure")

    async with session_factory() as session:
        doc = (
            await session.execute(select(Doctor).where(Doctor.id == doc_id))
        ).scalar_one_or_none()
        assert doc is None


async def test_seed_database_is_idempotent(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    anchor = utc_now().date() + timedelta(days=2)
    first = await seed_database(session_factory, anchor_date_local=anchor, days_ahead=5)
    second = await seed_database(session_factory, anchor_date_local=anchor, days_ahead=5)
    third = await seed_database(session_factory, anchor_date_local=anchor, days_ahead=5)

    assert first.doctors_inserted == len(SEED_DOCTORS)
    assert first.slots_inserted == len(SEED_DOCTORS) * 5 * 6
    assert first.appointments_inserted == 5

    assert second.doctors_inserted == 0
    assert second.slots_inserted == 0
    assert second.appointments_inserted == 0
    assert third == second

    async with session_factory() as session:
        doc_count = (await session.execute(select(func.count(Doctor.id)))).scalar_one()
        slot_count = (await session.execute(select(func.count(DoctorSlot.id)))).scalar_one()
        confirmed_count = (
            await session.execute(
                select(func.count(Appointment.id)).where(
                    Appointment.status == AppointmentStatus.CONFIRMED.value
                )
            )
        ).scalar_one()
        cancelled_count = (
            await session.execute(
                select(func.count(Appointment.id)).where(
                    Appointment.status == AppointmentStatus.CANCELLED.value
                )
            )
        ).scalar_one()

    assert doc_count == 8
    assert slot_count == 240
    assert confirmed_count == 3
    assert cancelled_count == 2
