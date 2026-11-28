"""Transaction-safe appointment lookup and cancellation service."""

from __future__ import annotations

from datetime import datetime

from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from medicall_api.config import Settings
from medicall_api.db.base import utc_now
from medicall_api.db.models import (
    Appointment,
    AppointmentStatus,
    Doctor,
    DoctorSlot,
    PhoneVerificationState,
    SlotStatus,
)
from medicall_api.db.session import run_in_write_transaction
from medicall_api.errors import (
    AppointmentAlreadyCancelledError,
    AppointmentNotFoundError,
    AppointmentOwnershipMismatchError,
    CallSessionNotFoundError,
    InvalidRequestError,
    InvalidStateTransitionError,
    PhoneConfirmationRequiredError,
)
from medicall_api.logging_utils import configure_logging
from medicall_api.repositories.appointment_repo import AppointmentRepository
from medicall_api.repositories.call_repo import CallSessionRepository
from medicall_api.repositories.idempotency_repo import IdempotencyRepository
from medicall_api.schemas import (
    AppointmentDTO,
    CancelAppointmentCommand,
    CancelAppointmentResult,
    RealtimeEventEnvelope,
    RealtimeEventType,
)
from medicall_api.services.event_hub import DomainEventPublisher
from medicall_api.services.mappers import appointment_to_dto
from medicall_api.services.phone_service import normalize_indian_phone


class CancellationService:
    """Finds verified caller appointments and performs atomic cancellations."""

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

    async def find_caller_appointments(
        self,
        *,
        caller_phone: str,
        call_session_id: str,
        include_past: bool = False,
        now_utc: datetime | None = None,
    ) -> list[AppointmentDTO]:
        """Return active confirmed appointments owned by the confirmed caller phone."""
        normalized_phone = normalize_indian_phone(caller_phone)
        now = now_utc or utc_now()

        async with self._session_factory() as session:
            call_session = await CallSessionRepository(session).get_by_id(call_session_id)
            if call_session is None:
                raise CallSessionNotFoundError(
                    "Call session does not exist.",
                    details={"call_session_id": call_session_id},
                )
            if (
                call_session.phone_verification_status != PhoneVerificationState.VERIFIED.value
                or not call_session.phone_confirmed
                or call_session.caller_phone_e164 != normalized_phone.e164
            ):
                raise PhoneConfirmationRequiredError(
                    "Caller phone number must be verified before viewing appointments."
                )

            rows = await AppointmentRepository(session).list_confirmed_by_phone_with_details(
                normalized_phone.e164,
                min_start_utc=None if include_past else now,
            )
            return [appointment_to_dto(appt, doc, slot) for appt, doc, slot in rows]

    async def cancel_appointment(
        self,
        command: CancelAppointmentCommand,
        *,
        now_utc: datetime | None = None,
    ) -> CancelAppointmentResult:
        """Verify ownership, enforce state transitions, commit, release slot, then publish."""
        normalized_phone = normalize_indian_phone(command.caller_phone)
        if not command.call_session_id:
            raise PhoneConfirmationRequiredError(
                "A verified call session is required before cancelling an appointment."
            )

        now = now_utc or utc_now()
        canonical_payload = {
            "caller_phone_e164": normalized_phone.e164,
            "call_session_id": command.call_session_id,
            "appointment_id": command.appointment_id or "",
            "confirmation_code": (command.confirmation_code or "").strip().upper(),
            "cancellation_reason": (command.cancellation_reason or "").strip(),
        }

        async def _tx(session: AsyncSession) -> CancelAppointmentResult:
            idem_repo = IdempotencyRepository(session)
            replay = await idem_repo.check_and_get(
                idempotency_key=command.idempotency_key,
                operation="cancel_appointment",
                payload=canonical_payload,
                now_utc=now,
            )
            if replay is not None:
                replayed = CancelAppointmentResult.model_validate(replay.response_body)
                return replayed.model_copy(update={"idempotent_replay": True})

            call_session = await CallSessionRepository(session).get_by_id(
                command.call_session_id or ""
            )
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
                    "Caller phone number must be repeated and explicitly confirmed "
                    "before cancelling."
                )

            appt_repo = AppointmentRepository(session)
            target = await self._locate_target_appointment(
                appt_repo=appt_repo,
                command=command,
                normalized_phone_e164=normalized_phone.e164,
                now=now,
            )

            if isinstance(target, list):
                return CancelAppointmentResult(
                    status="SELECTION_REQUIRED",
                    idempotent_replay=False,
                    cancelled_appointment=None,
                    matching_appointments=[
                        appointment_to_dto(appt, doc, slot) for appt, doc, slot in target
                    ],
                )

            appointment, _doctor, slot = target

            if appointment.caller_phone_e164 != normalized_phone.e164:
                raise AppointmentOwnershipMismatchError(
                    "Caller phone number does not match the appointment owner."
                )

            if appointment.status == AppointmentStatus.CANCELLED.value:
                raise AppointmentAlreadyCancelledError(
                    "This appointment has already been cancelled.",
                    details={"appointment_id": appointment.id},
                )

            if appointment.status != AppointmentStatus.CONFIRMED.value:
                raise InvalidStateTransitionError(
                    f"Cannot cancel an appointment in status '{appointment.status}'.",
                    details={"appointment_id": appointment.id, "status": appointment.status},
                )

            if slot.start_at_utc <= now:
                raise InvalidStateTransitionError(
                    "Cannot cancel an appointment that has already started or passed.",
                    details={"appointment_id": appointment.id},
                )

            reason = (
                command.cancellation_reason.strip()
                if command.cancellation_reason
                else "Cancelled by caller via MediCall AI"
            )
            updated = await appt_repo.cancel_appointment_atomically(
                appointment_id=appointment.id,
                expected_version=appointment.version,
                cancelled_via_call_id=call_session.id,
                cancellation_reason=reason,
                cancelled_at=now,
            )
            if not updated:
                raise InvalidStateTransitionError(
                    "Appointment status changed concurrently; please refresh and retry.",
                    details={"appointment_id": appointment.id},
                )

            await appt_repo.release_slot_atomically(slot_id=slot.id, updated_at=now)

            refreshed = await appt_repo.get_by_id_with_details(appointment.id)
            assert refreshed is not None
            cancelled_appt, refreshed_doc, refreshed_slot = refreshed

            result = CancelAppointmentResult(
                status="CANCELLED",
                idempotent_replay=False,
                cancelled_appointment=appointment_to_dto(
                    cancelled_appt, refreshed_doc, refreshed_slot
                ),
                matching_appointments=[],
            )
            await idem_repo.save_result(
                idempotency_key=command.idempotency_key,
                operation="cancel_appointment",
                payload=canonical_payload,
                status_code=200,
                response_body=result.model_dump(mode="json"),
                ttl_hours=self._settings.idempotency_ttl_hours,
                now_utc=now,
            )
            return result

        # Transaction commits before returning `result` here; events publish only post-commit.
        result = await run_in_write_transaction(
            self._session_factory,
            _tx,
            max_retries=self._settings.sqlite_lock_retries,
        )
        if result.cancelled_appointment is not None:
            appt = result.cancelled_appointment
            self._logger.info(
                "Cancelled appointment %s for %s (replay=%s)",
                appt.confirmation_code,
                normalized_phone.masked,
                result.idempotent_replay,
            )
            if (
                self._event_publisher is not None
                and result.status == "CANCELLED"
                and not result.idempotent_replay
            ):
                await self._event_publisher.publish(
                    RealtimeEventEnvelope(
                        event_type=RealtimeEventType.APPOINTMENT_CANCELLED,
                        timestamp=utc_now(),
                        call_id=appt.cancelled_via_call_id,
                        data={
                            "appointment_id": appt.id,
                            "confirmation_code": appt.confirmation_code,
                            "doctor_id": appt.doctor_id,
                            "doctor_name": appt.doctor_name,
                            "slot_id": appt.slot_id,
                            "caller_phone_masked": appt.caller_phone_masked,
                            "status": appt.status.value,
                            "cancellation_reason": appt.cancellation_reason,
                        },
                    )
                )
                await self._event_publisher.publish(
                    RealtimeEventEnvelope(
                        event_type=RealtimeEventType.DOCTOR_AVAILABILITY_UPDATED,
                        timestamp=utc_now(),
                        call_id=appt.cancelled_via_call_id,
                        data={
                            "doctor_id": appt.doctor_id,
                            "slot_id": appt.slot_id,
                            "slot_status": SlotStatus.AVAILABLE.value,
                        },
                    )
                )
        return result

    async def admin_cancel_appointment(
        self,
        appointment_id: str,
        *,
        cancellation_reason: str | None = None,
        now_utc: datetime | None = None,
    ) -> AppointmentDTO:
        """Administratively cancel an appointment and release its doctor slot."""
        now = now_utc or utc_now()

        async def _tx(session: AsyncSession) -> tuple[AppointmentDTO, str, str]:
            appt_repo = AppointmentRepository(session)
            target = await appt_repo.get_by_id_with_details(appointment_id)
            if target is None:
                raise AppointmentNotFoundError(
                    "Appointment not found.",
                    details={"appointment_id": appointment_id},
                )

            appointment, _doctor, slot = target

            if appointment.status == AppointmentStatus.CANCELLED.value:
                raise AppointmentAlreadyCancelledError(
                    "This appointment has already been cancelled.",
                    details={"appointment_id": appointment.id},
                )

            if appointment.status != AppointmentStatus.CONFIRMED.value:
                raise InvalidStateTransitionError(
                    f"Cannot cancel an appointment in status '{appointment.status}'.",
                    details={"appointment_id": appointment.id, "status": appointment.status},
                )

            reason = (
                cancellation_reason.strip()
                if cancellation_reason
                else "Cancelled by clinic staff via dashboard"
            )
            updated = await appt_repo.cancel_appointment_atomically(
                appointment_id=appointment.id,
                expected_version=appointment.version,
                cancelled_via_call_id=None,
                cancellation_reason=reason,
                cancelled_at=now,
            )
            if not updated:
                raise InvalidStateTransitionError(
                    "Appointment status changed concurrently; please refresh and retry.",
                    details={"appointment_id": appointment.id},
                )

            await appt_repo.release_slot_atomically(slot_id=slot.id, updated_at=now)

            refreshed = await appt_repo.get_by_id_with_details(appointment.id)
            assert refreshed is not None
            cancelled_appt, refreshed_doc, refreshed_slot = refreshed
            dto = appointment_to_dto(cancelled_appt, refreshed_doc, refreshed_slot)
            return dto, slot.id, slot.doctor_id

        dto, slot_id, doctor_id = await run_in_write_transaction(
            self._session_factory,
            _tx,
            max_retries=self._settings.sqlite_lock_retries,
        )

        if self._event_publisher is not None:
            await self._event_publisher.publish(
                RealtimeEventEnvelope(
                    event_type=RealtimeEventType.APPOINTMENT_CANCELLED,
                    timestamp=utc_now(),
                    call_id=None,
                    data={
                        "appointment_id": dto.id,
                        "confirmation_code": dto.confirmation_code,
                        "doctor_id": dto.doctor_id,
                        "doctor_name": dto.doctor_name,
                        "slot_id": dto.slot_id,
                        "caller_phone_masked": dto.caller_phone_masked,
                        "status": dto.status.value,
                        "cancellation_reason": dto.cancellation_reason,
                    },
                )
            )
            await self._event_publisher.publish(
                RealtimeEventEnvelope(
                    event_type=RealtimeEventType.DOCTOR_AVAILABILITY_UPDATED,
                    timestamp=utc_now(),
                    call_id=None,
                    data={
                        "doctor_id": doctor_id,
                        "slot_id": slot_id,
                        "slot_status": SlotStatus.AVAILABLE.value,
                    },
                )
            )

        return dto

    async def _locate_target_appointment(
        self,
        *,
        appt_repo: AppointmentRepository,
        command: CancelAppointmentCommand,
        normalized_phone_e164: str,
        now: datetime,
    ) -> tuple[Appointment, Doctor, DoctorSlot] | list[tuple[Appointment, Doctor, DoctorSlot]]:
        if command.appointment_id or command.confirmation_code:
            by_id = (
                await appt_repo.get_by_id_with_details(command.appointment_id)
                if command.appointment_id
                else None
            )
            by_code = (
                await appt_repo.get_by_confirmation_code_with_details(command.confirmation_code)
                if command.confirmation_code
                else None
            )
            if (
                command.appointment_id
                and command.confirmation_code
                and (by_id is None or by_code is None or by_id[0].id != by_code[0].id)
            ):
                raise InvalidRequestError(
                    "Provided appointment_id and confirmation_code do not refer "
                    "to the same appointment."
                )
            found = by_id or by_code
            if found is None:
                raise AppointmentNotFoundError("Requested appointment could not be found.")
            return found

        active = await appt_repo.list_confirmed_by_phone_with_details(
            normalized_phone_e164,
            min_start_utc=now,
        )
        if not active:
            raise AppointmentNotFoundError(
                "No upcoming confirmed appointments were found for this phone number."
            )
        if len(active) > 1:
            return active
        return active[0]
