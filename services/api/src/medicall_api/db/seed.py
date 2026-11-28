"""Idempotent deterministic clinic seed data for MediCall AI."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import UTC, date, datetime, time, timedelta
from uuid import UUID, uuid5
from zoneinfo import ZoneInfo

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from medicall_api.db.models import (
    Appointment,
    AppointmentStatus,
    CallSession,
    CallSessionStatus,
    Doctor,
    DoctorSlot,
    PhoneVerificationState,
    SlotStatus,
)
from medicall_api.db.session import run_in_write_transaction
from medicall_api.services.phone_service import normalize_indian_phone

SEED_NAMESPACE = UUID("6b92f46a-0c8e-4d5e-b5d4-37f60e8c9101")
CLINIC_TZ = ZoneInfo("Asia/Kolkata")

_SLOT_LOCAL_HOURS: tuple[tuple[int, int], ...] = (
    (9, 30),
    (10, 30),
    (14, 0),
    (15, 0),
    (17, 30),
    (18, 30),
)


@dataclass(frozen=True)
class SeedDoctorSpec:
    slug: str
    full_name: str
    specialty: str
    clinic_room: str
    bio: str


SEED_DOCTORS: tuple[SeedDoctorSpec, ...] = (
    SeedDoctorSpec(
        slug="dr-aarav-sharma",
        full_name="Dr. Aarav Sharma",
        specialty="Cardiology",
        clinic_room="Heart Wing C-101",
        bio="Senior interventional cardiologist specializing in preventive heart care.",
    ),
    SeedDoctorSpec(
        slug="dr-priya-nair",
        full_name="Dr. Priya Nair",
        specialty="Dermatology",
        clinic_room="Suite D-204",
        bio="Consultant dermatologist for clinical skin disorders and allergies.",
    ),
    SeedDoctorSpec(
        slug="dr-rohan-deshmukh",
        full_name="Dr. Rohan Deshmukh",
        specialty="General Medicine",
        clinic_room="OPD G-102",
        bio="Internal medicine physician managing acute illness and chronic care.",
    ),
    SeedDoctorSpec(
        slug="dr-meera-iyer",
        full_name="Dr. Meera Iyer",
        specialty="Pediatrics",
        clinic_room="Care Wing P-301",
        bio="Pediatrician focused on child wellness, immunizations, and nutrition.",
    ),
    SeedDoctorSpec(
        slug="dr-vikram-malhotra",
        full_name="Dr. Vikram Malhotra",
        specialty="Orthopedics",
        clinic_room="Ortho Suite O-202",
        bio="Orthopedic specialist treating sports injuries and joint mobility.",
    ),
    SeedDoctorSpec(
        slug="dr-ananya-chatterjee",
        full_name="Dr. Ananya Chatterjee",
        specialty="Gynecology",
        clinic_room="Women's Center W-305",
        bio="Obstetrician and gynecologist providing comprehensive women's healthcare.",
    ),
    SeedDoctorSpec(
        slug="dr-karthik-subramanian",
        full_name="Dr. Karthik Subramanian",
        specialty="Neurology",
        clinic_room="Neuro Wing N-401",
        bio="Neurologist specializing in migraine, epilepsy, and movement care.",
    ),
    SeedDoctorSpec(
        slug="dr-sneha-kulkarni",
        full_name="Dr. Sneha Kulkarni",
        specialty="ENT",
        clinic_room="ENT Clinic E-105",
        bio="Otolaryngologist treating sinus, hearing, and voice disorders.",
    ),
)


def _seed_uuid(key: str) -> str:
    return str(uuid5(SEED_NAMESPACE, key))


@dataclass(frozen=True)
class SeedSummary:
    doctors_inserted: int
    slots_inserted: int
    appointments_inserted: int


async def seed_database(
    session_factory: async_sessionmaker[AsyncSession],
    *,
    anchor_date_local: date | None = None,
    days_ahead: int = 5,
) -> SeedSummary:
    """Idempotently populate doctors, future UTC slots, occupied bookings, and cancelled history."""
    now_utc = datetime.now(UTC)
    base_date = anchor_date_local or (now_utc.astimezone(CLINIC_TZ).date() + timedelta(days=1))

    async def _tx(session: AsyncSession) -> SeedSummary:
        doctors_inserted = 0
        slots_inserted = 0
        appointments_inserted = 0

        existing_doctors = {
            row.slug: row for row in (await session.execute(select(Doctor))).scalars().all()
        }

        doctor_by_slug: dict[str, Doctor] = dict(existing_doctors)
        for spec in SEED_DOCTORS:
            if spec.slug in doctor_by_slug:
                continue
            doc = Doctor(
                id=_seed_uuid(f"doctor:{spec.slug}"),
                slug=spec.slug,
                full_name=spec.full_name,
                specialty=spec.specialty,
                clinic_room=spec.clinic_room,
                bio=spec.bio,
                timezone="Asia/Kolkata",
                slot_duration_minutes=30,
                is_active=True,
                created_at=now_utc,
                updated_at=now_utc,
            )
            session.add(doc)
            doctor_by_slug[spec.slug] = doc
            doctors_inserted += 1

        await session.flush()

        existing_slot_keys = {
            (row.doctor_id, row.start_at_utc)
            for row in (await session.execute(select(DoctorSlot))).scalars().all()
        }

        slots_by_key: dict[tuple[str, int, int], DoctorSlot] = {}
        for spec in SEED_DOCTORS:
            doc = doctor_by_slug[spec.slug]
            for day_offset in range(days_ahead):
                slot_day = base_date + timedelta(days=day_offset)
                for hour, minute in _SLOT_LOCAL_HOURS:
                    local_start = datetime.combine(slot_day, time(hour, minute), tzinfo=CLINIC_TZ)
                    start_utc = local_start.astimezone(UTC)
                    end_utc = start_utc + timedelta(minutes=doc.slot_duration_minutes)
                    if (doc.id, start_utc) in existing_slot_keys:
                        continue
                    slot_id = _seed_uuid(f"slot:{spec.slug}:{start_utc.isoformat()}")
                    slot = DoctorSlot(
                        id=slot_id,
                        doctor_id=doc.id,
                        start_at_utc=start_utc,
                        end_at_utc=end_utc,
                        status=SlotStatus.AVAILABLE.value,
                        version=1,
                        created_at=now_utc,
                        updated_at=now_utc,
                    )
                    session.add(slot)
                    slots_by_key[(spec.slug, day_offset, hour * 100 + minute)] = slot
                    slots_inserted += 1

        await session.flush()

        # Always include existing slots in range so partial re-seeds can attach history cleanly.
        all_slots = (await session.execute(select(DoctorSlot))).scalars().all()
        slug_by_doc_id = {doc.id: slug for slug, doc in doctor_by_slug.items()}
        for slot in all_slots:
            slug = slug_by_doc_id.get(slot.doctor_id)
            if slug is None:
                continue
            local_dt = slot.start_at_utc.astimezone(CLINIC_TZ)
            day_offset = (local_dt.date() - base_date).days
            if 0 <= day_offset < days_ahead:
                slots_by_key.setdefault(
                    (slug, day_offset, local_dt.hour * 100 + local_dt.minute), slot
                )

        seed_call_id = _seed_uuid("call_session:seed-history")
        existing_call = (
            await session.execute(select(CallSession).where(CallSession.id == seed_call_id))
        ).scalar_one_or_none()
        seed_phone = normalize_indian_phone("+91 98765 43210")
        if existing_call is None:
            session.add(
                CallSession(
                    id=seed_call_id,
                    pc_id=None,
                    status=CallSessionStatus.COMPLETED.value,
                    caller_phone_e164=seed_phone.e164,
                    caller_phone_masked=seed_phone.masked,
                    phone_verification_status=PhoneVerificationState.VERIFIED.value,
                    phone_confirmed=True,
                    phone_confirmed_at=now_utc - timedelta(hours=2),
                    started_at=now_utc - timedelta(hours=2, minutes=5),
                    ended_at=now_utc - timedelta(hours=2),
                    duration_seconds=300.0,
                    created_at=now_utc,
                    updated_at=now_utc,
                )
            )
            await session.flush()

        existing_codes = set(
            (await session.execute(select(Appointment.confirmation_code))).scalars().all()
        )

        confirmed_fixtures = [
            (
                "MC-SEED01",
                "dr-aarav-sharma",
                0,
                930,
                "+91 98111 22334",
                "Aditi Verma",
                "Routine ECG follow-up",
            ),
            (
                "MC-SEED02",
                "dr-priya-nair",
                0,
                1400,
                "+91 98222 33445",
                "Karan Kapoor",
                "Skin rash consultation",
            ),
            (
                "MC-SEED03",
                "dr-meera-iyer",
                1,
                1030,
                "+91 98333 44556",
                "Riya Patel",
                "Pediatric checkup",
            ),
        ]
        for code, slug, day_off, hhmm, raw_phone, patient, reason in confirmed_fixtures:
            if code in existing_codes:
                continue
            target_slot = slots_by_key.get((slug, day_off, hhmm))
            if target_slot is None or target_slot.status != SlotStatus.AVAILABLE.value:
                continue
            phone = normalize_indian_phone(raw_phone)
            target_slot.status = SlotStatus.BOOKED.value
            target_slot.version += 1
            session.add(
                Appointment(
                    id=_seed_uuid(f"appt:{code}"),
                    confirmation_code=code,
                    doctor_id=target_slot.doctor_id,
                    slot_id=target_slot.id,
                    caller_phone_e164=phone.e164,
                    caller_phone_masked=phone.masked,
                    patient_name=patient,
                    reason_for_visit=reason,
                    status=AppointmentStatus.CONFIRMED.value,
                    booked_via_call_id=seed_call_id,
                    version=1,
                    created_at=now_utc,
                    updated_at=now_utc,
                )
            )
            appointments_inserted += 1

        cancelled_fixtures = [
            (
                "MC-CANC01",
                "dr-rohan-deshmukh",
                1,
                1730,
                "+91 98765 43210",
                "Suresh Menon",
                "Rescheduled travel",
            ),
            (
                "MC-CANC02",
                "dr-vikram-malhotra",
                2,
                1500,
                "+91 97654 32109",
                "Neha Joshi",
                "Pain subsided",
            ),
        ]
        for code, slug, day_off, hhmm, raw_phone, patient, cancel_reason in cancelled_fixtures:
            if code in existing_codes:
                continue
            target_slot = slots_by_key.get((slug, day_off, hhmm))
            if target_slot is None:
                continue
            phone = normalize_indian_phone(raw_phone)
            session.add(
                Appointment(
                    id=_seed_uuid(f"appt:{code}"),
                    confirmation_code=code,
                    doctor_id=target_slot.doctor_id,
                    slot_id=target_slot.id,
                    caller_phone_e164=phone.e164,
                    caller_phone_masked=phone.masked,
                    patient_name=patient,
                    reason_for_visit="Consultation",
                    status=AppointmentStatus.CANCELLED.value,
                    booked_via_call_id=seed_call_id,
                    cancelled_via_call_id=seed_call_id,
                    cancellation_reason=cancel_reason,
                    cancelled_at=now_utc - timedelta(hours=1),
                    version=2,
                    created_at=now_utc - timedelta(hours=2),
                    updated_at=now_utc - timedelta(hours=1),
                )
            )
            appointments_inserted += 1

        return SeedSummary(
            doctors_inserted=doctors_inserted,
            slots_inserted=slots_inserted,
            appointments_inserted=appointments_inserted,
        )

    return await run_in_write_transaction(session_factory, _tx)


async def _cli_main() -> None:
    from medicall_api.config import get_settings
    from medicall_api.db.session import create_db_engine, create_session_factory

    settings = get_settings()
    engine = create_db_engine(settings)
    try:
        summary = await seed_database(create_session_factory(engine))
        print(
            f"Seed complete: doctors={summary.doctors_inserted}, "
            f"slots={summary.slots_inserted}, appointments={summary.appointments_inserted}"
        )
    finally:
        await engine.dispose()


if __name__ == "__main__":
    import asyncio

    asyncio.run(_cli_main())
