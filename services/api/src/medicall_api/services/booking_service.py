"""Transaction-safe, concurrent-safe appointment booking service."""

from __future__ import annotations

import secrets
from datetime import datetime, timedelta

from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from medicall_api.config import Settings
from medicall_api.db.base import new_uuid, utc_now
from medicall_api.db.models import (
    Appointment,
    AppointmentStatus,
    PhoneVerificationState,
    SlotStatus,
)
from medicall_api.db.session import run_in_write_transaction
from medicall_api.errors import (
    CallSessionNotFoundError,
    DoctorNotFoundError,
    DuplicateBookingError,
    PhoneConfirmationRequiredError,
    SlotAlreadyBookedError,
    SlotDoctorMismatchError,
    SlotInPastError,
    SlotNotFoundError,
    SlotUnavailableError,
)
from medicall_api.logging_utils import configure_logging
from medicall_api.repositories.appointment_repo import AppointmentRepository
from medicall_api.repositories.call_repo import CallSessionRepository
from medicall_api.repositories.doctor_repo import DoctorRepository
from medicall_api.repositories.idempotency_repo import IdempotencyRepository
from medicall_api.schemas import (
    BookAppointmentCommand,
    BookAppointmentResult,
    RealtimeEventEnvelope,
    RealtimeEventType,
)
from medicall_api.services.event_hub import DomainEventPublisher
from medicall_api.services.mappers import (
    appointment_to_dto,
    local_day_bounds_utc,
    resolve_zoneinfo,
    slot_to_dto,
)
from medicall_api.services.phone_service import normalize_indian_phone

_CONF_CODE_ALPHABET = "23456789ABCDEFGHJKLMNPQRSTUVWXYZ"


def _generate_confirmation_code() -> str:
    suffix = "".join(secrets.choice(_CONF_CODE_ALPHABET) for _ in range(6))
    return f"MC-{suffix}"


class BookingService:
    """Executes deterministic, transaction-safe appointment bookings."""

    def __init__(
        self,
        session_factory: async_sessionmaker[AsyncSession],
        settings: Settings,
        *,
        event_publisher: DomainEventPublisher | None = None,
    ) -> None:
        self._session_factory = session_factory
        self._settings = settings
        self._event_publisher = event_publisher
        self._logger = configure_logging(settings.log_level)

    async def book_appointment(
        self,
        command: BookAppointmentCommand,
        *,
        now_utc: datetime | None = None,
    ) -> BookAppointmentResult:
        """Validate phone confirmation, lock slot atomically, commit, then publish events."""
        normalized_phone = normalize_indian_phone(command.caller_phone)
        if not command.call_session_id:
            raise PhoneConfirmationRequiredError(
                "A verified call session is required before booking an appointment."
            )

        now = now_utc or utc_now()
        canonical_payload = {
            "caller_phone_e164": normalized_phone.e164,
            "doctor_id": command.doctor_id,
            "slot_id": command.slot_id,
            "call_session_id": command.call_session_id,
            "patient_name": (command.patient_name or "").strip(),
            "reason_for_visit": (command.reason_for_visit or "").strip(),
        }

        async def _tx(session: AsyncSession) -> BookAppointmentResult:
            idem_repo = IdempotencyRepository(session)
            replay = await idem_repo.check_and_get(
                idempotency_key=command.idempotency_key,
                operation="book_appointment",
                payload=canonical_payload,
                now_utc=now,
            )
            if replay is not None:
                replayed = BookAppointmentResult.model_validate(replay.response_body)
                return replayed.model_copy(update={"idempotent_replay": True})

            call_repo = CallSessionRepository(session)
            call_session = await call_repo.get_by_id(command.call_session_id or "")
            if call_session is None:
                raise CallSessionNotFoundError(
                    "Call session does not exist.",
                    details={"call_session_id": command.call_session_id},
                )
            if (
                call_session.phone_verification_status != PhoneVerificationState.VERIFIED.value
                or not call_session.phone_confirmed
                or call_session.caller_phone_e164 != normalized_phone.e164
            ):
                raise PhoneConfirmationRequiredError(
                    "Caller phone number must be repeated and explicitly confirmed before booking."
                )

            doctor_repo = DoctorRepository(session)
            doctor = await doctor_repo.get_active_by_id(command.doctor_id)
            if doctor is None:
                raise DoctorNotFoundError(
                    "Requested doctor was not found or is inactive.",
                    details={"doctor_id": command.doctor_id},
                )

            slot = await doctor_repo.get_slot_by_id(command.slot_id)
            if slot is None:
                raise SlotNotFoundError(
                    "Requested appointment slot does not exist.",
                    details={"slot_id": command.slot_id},
                )
            if slot.doctor_id != doctor.id:
                raise SlotDoctorMismatchError(
                    "The selected slot does not belong to the requested doctor.",
                    details={"doctor_id": doctor.id, "slot_id": slot.id},
                )

            min_start = now + timedelta(minutes=self._settings.min_booking_lead_minutes)
            if slot.start_at_utc < min_start:
                raise SlotInPastError(
                    "The selected appointment slot is in the past or inside "
                    "the minimum booking lead time.",
                    details={"slot_id": slot.id},
                )

            appt_repo = AppointmentRepository(session)
            local_date = slot.start_at_utc.astimezone(resolve_zoneinfo(doctor.timezone)).date()
            day_start_utc, day_end_utc = local_day_bounds_utc(local_date, doctor.timezone)

            duplicate = await appt_repo.find_conflicting_confirmed_appointment(
                caller_phone_e164=normalized_phone.e164,
                slot_start_utc=slot.start_at_utc,
                slot_end_utc=slot.end_at_utc,
                doctor_id=doctor.id,
                same_day_start_utc=day_start_utc,
                same_day_end_utc=day_end_utc,
            )
            if duplicate is not None:
                raise DuplicateBookingError(
                    "Caller already has an overlapping or same-day confirmed "
                    "appointment with this doctor.",
                    details={
                        "existing_appointment_id": duplicate.id,
                        "existing_confirmation_code": duplicate.confirmation_code,
                    },
                )

            if slot.status != SlotStatus.AVAILABLE.value:
                alternatives = await self._fetch_alternatives(doctor_repo, doctor.id, min_start)
                if slot.status == SlotStatus.BOOKED.value:
                    raise SlotAlreadyBookedError(
                        "This slot was just booked by another caller.",
                        details={"slot_id": slot.id, "alternative_slots": alternatives},
                    )
                raise SlotUnavailableError(
                    "This slot is currently unavailable for booking.",
                    details={"slot_id": slot.id, "alternative_slots": alternatives},
                )

            claimed = await appt_repo.claim_slot_atomically(
                slot_id=slot.id,
                doctor_id=doctor.id,
                expected_version=slot.version,
                updated_at=now,
            )
            if not claimed:
                alternatives = await self._fetch_alternatives(doctor_repo, doctor.id, min_start)
                raise SlotAlreadyBookedError(
                    "Slot could not be claimed because another transaction modified it.",
                    details={"slot_id": slot.id, "alternative_slots": alternatives},
                )

            appointment = Appointment(
                id=new_uuid(),
                confirmation_code=_generate_confirmation_code(),
                doctor_id=doctor.id,
                slot_id=slot.id,
                caller_phone_e164=normalized_phone.e164,
                caller_phone_masked=normalized_phone.masked,
                patient_name=command.patient_name.strip() if command.patient_name else None,
                reason_for_visit=(
                    command.reason_for_visit.strip() if command.reason_for_visit else None
                ),
                status=AppointmentStatus.CONFIRMED.value,
                booked_via_call_id=call_session.id,
                version=1,
                created_at=now,
                updated_at=now,
            )
            session.add(appointment)

            try:
                await session.flush()
            except IntegrityError as exc:
                alternatives = await self._fetch_alternatives(doctor_repo, doctor.id, min_start)
                raise SlotAlreadyBookedError(
                    "Slot is already reserved by an active confirmed appointment.",
                    details={"slot_id": slot.id, "alternative_slots": alternatives},
                ) from exc

            dto = appointment_to_dto(appointment, doctor, slot)
            result = BookAppointmentResult(
                status="BOOKED",
                idempotent_replay=False,
                appointment=dto,
            )
            await idem_repo.save_result(
                idempotency_key=command.idempotency_key,
                operation="book_appointment",
                payload=canonical_payload,
                status_code=201,
                response_body=result.model_dump(mode="json"),
                ttl_hours=self._settings.idempotency_ttl_hours,
                now_utc=now,
            )
            return result

        # Transaction commits before returning `result` here; events only publish post-commit.
        result = await run_in_write_transaction(
            self._session_factory,
            _tx,
            max_retries=self._settings.sqlite_lock_retries,
        )
        self._logger.info(
            "Booked appointment %s for %s with doctor %s (replay=%s)",
            result.appointment.confirmation_code,
            normalized_phone.masked,
            result.appointment.doctor_id,
            result.idempotent_replay,
        )
        if self._event_publisher is not None and not result.idempotent_replay:
            appt = result.appointment
            await self._event_publisher.publish(
                RealtimeEventEnvelope(
                    event_type=RealtimeEventType.APPOINTMENT_BOOKED,
                    timestamp=utc_now(),
                    call_id=appt.booked_via_call_id,
                    data={
                        "appointment_id": appt.id,
                        "confirmation_code": appt.confirmation_code,
                        "doctor_id": appt.doctor_id,
                        "doctor_name": appt.doctor_name,
                        "specialty": appt.specialty,
                        "slot_id": appt.slot_id,
                        "start_at_utc": appt.start_at_utc.isoformat(),
                        "caller_phone_masked": appt.caller_phone_masked,
                        "status": appt.status.value,
                    },
                )
            )
            await self._event_publisher.publish(
                RealtimeEventEnvelope(
                    event_type=RealtimeEventType.DOCTOR_AVAILABILITY_UPDATED,
                    timestamp=utc_now(),
                    call_id=appt.booked_via_call_id,
                    data={
                        "doctor_id": appt.doctor_id,
                        "slot_id": appt.slot_id,
                        "slot_status": SlotStatus.BOOKED.value,
                    },
                )
            )
        return result

    async def _fetch_alternatives(
        self,
        doctor_repo: DoctorRepository,
        doctor_id: str,
        min_start_utc: datetime,
    ) -> list[dict[str, object]]:
        rows = await doctor_repo.list_available_slots(
            doctor_ids=[doctor_id],
            min_start_utc=min_start_utc,
            limit=3,
        )
        return [slot_to_dto(slot, doc).model_dump(mode="json") for slot, doc in rows]
