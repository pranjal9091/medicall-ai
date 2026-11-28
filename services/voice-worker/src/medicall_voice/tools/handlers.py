"""Deterministic appointment tool execution, validation, idempotency, and telemetry."""

from __future__ import annotations

import asyncio
import logging
import time
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime
from typing import Any
from uuid import uuid4

from pipecat.services.llm_service import FunctionCallParams
from pydantic import ValidationError

from medicall_voice.clients.backend_client import BackendApiClient
from medicall_voice.errors import (
    PhoneVerificationRequiredError,
    PhoneVerificationSyncError,
    UncertainToolOutcomeError,
    VoiceWorkerError,
    VoiceWorkerErrorCode,
    map_error_to_tool_result,
)
from medicall_voice.logging_utils import mask_phone_display, sanitize_dict
from medicall_voice.phone.coordinator import PhoneVerificationCoordinator
from medicall_voice.phone.extractor import normalize_indian_phone_number
from medicall_voice.tools.schemas import (
    BookAppointmentInput,
    CancelAppointmentInput,
    CheckDoctorAvailabilityInput,
)

AgentStateHook = Callable[[str], Awaitable[None]]


class AppointmentToolExecutor:
    """Executes Gemini function calls strictly through services/api contracts."""

    def __init__(
        self,
        *,
        call_id: str,
        backend_client: BackendApiClient,
        phone_coordinator: PhoneVerificationCoordinator,
        tool_timeout_secs: float = 15.0,
        on_agent_state_change: AgentStateHook | None = None,
        secret_values: tuple[str, ...] = (),
        logger: logging.Logger | None = None,
    ) -> None:
        self._call_id = call_id
        self._backend = backend_client
        self._phone = phone_coordinator
        self._tool_timeout_secs = tool_timeout_secs
        self._on_agent_state_change = on_agent_state_change
        self._secret_values = secret_values
        self._logger = logger or logging.getLogger("medicall_voice")

        # Maps logical write operation signature -> collision-resistant Idempotency-Key.
        self._active_idempotency_keys: dict[tuple[str, ...], str] = {}
        self._booking_key_meta: dict[str, dict[str, Any]] = {}
        self._mutation_epoch: int = 0
        self._idempotency_lock = asyncio.Lock()

    async def handle_check_doctor_availability(self, params: FunctionCallParams) -> None:
        """Handle Gemini `check_doctor_availability` tool calls."""
        result = await self.execute_check_doctor_availability(
            arguments=dict(params.arguments or {}),
            tool_call_id=params.tool_call_id,
        )
        await params.result_callback(result)

    async def handle_book_appointment(self, params: FunctionCallParams) -> None:
        """Handle Gemini `book_appointment` tool calls."""
        result = await self.execute_book_appointment(
            arguments=dict(params.arguments or {}),
            tool_call_id=params.tool_call_id,
        )
        await params.result_callback(result)

    async def handle_cancel_appointment(self, params: FunctionCallParams) -> None:
        """Handle Gemini `cancel_appointment` tool calls."""
        result = await self.execute_cancel_appointment(
            arguments=dict(params.arguments or {}),
            tool_call_id=params.tool_call_id,
        )
        await params.result_callback(result)

    async def execute_check_doctor_availability(
        self,
        *,
        arguments: dict[str, Any],
        tool_call_id: str,
    ) -> dict[str, Any]:
        """Validate availability query, call backend tool endpoint, and record telemetry."""
        started_monotonic = time.monotonic()
        started_at = datetime.now(UTC)
        safe_args = sanitize_dict(arguments, secret_values=self._secret_values)
        await self._emit_state("EXECUTING_TOOL")
        await self._safe_post_tool_execution(
            tool_call_id=tool_call_id,
            tool_name="check_doctor_availability",
            status="STARTED",
            input_summary=safe_args,
            started_at_utc=started_at,
        )

        try:
            parsed = CheckDoctorAvailabilityInput.model_validate(arguments)
        except ValidationError as exc:
            err_msg = exc.errors()[0].get("msg", "invalid input")
            err_code = VoiceWorkerErrorCode.BACKEND_VALIDATION_ERROR.value
            err_payload: dict[str, Any] = {
                "ok": False,
                "error_code": err_code,
                "message": f"Invalid availability query parameters: {err_msg}",
                "retryable": False,
            }
            await self._finish_tool(
                tool_call_id=tool_call_id,
                tool_name="check_doctor_availability",
                status="REJECTED",
                error_code=err_code,
                input_summary=safe_args,
                result_summary=err_payload,
                started_at=started_at,
                started_monotonic=started_monotonic,
            )
            return err_payload

        try:
            response = await asyncio.wait_for(
                self._backend.check_doctor_availability(
                    call_session_id=self._call_id,
                    doctor_id=parsed.doctor_id,
                    doctor_name=parsed.doctor_name,
                    specialty=parsed.specialty,
                    preferred_date=parsed.preferred_date.isoformat()
                    if parsed.preferred_date
                    else None,
                    time_of_day=parsed.time_of_day,
                    limit=parsed.limit,
                ),
                timeout=self._tool_timeout_secs,
            )
            result = {
                "ok": True,
                "status": response.get("status", "NO_SLOTS"),
                "matched_doctors": response.get("matched_doctors", []),
                "available_slots": response.get("available_slots", []),
                "fallback_slots": response.get("fallback_slots", []),
            }
            await self._finish_tool(
                tool_call_id=tool_call_id,
                tool_name="check_doctor_availability",
                status="SUCCEEDED",
                input_summary=safe_args,
                result_summary={
                    "status": result["status"],
                    "doctor_count": len(result["matched_doctors"]),
                    "available_count": len(result["available_slots"]),
                    "fallback_count": len(result["fallback_slots"]),
                },
                started_at=started_at,
                started_monotonic=started_monotonic,
            )
            return result
        except TimeoutError:
            timeout_code = VoiceWorkerErrorCode.TOOL_TIMEOUT.value
            timeout_payload: dict[str, Any] = {
                "ok": False,
                "error_code": timeout_code,
                "message": (
                    "Checking doctor availability timed out. Please ask the caller to wait "
                    "a moment."
                ),
                "retryable": True,
            }
            await self._finish_tool(
                tool_call_id=tool_call_id,
                tool_name="check_doctor_availability",
                status="FAILED",
                error_code=timeout_code,
                input_summary=safe_args,
                result_summary=timeout_payload,
                started_at=started_at,
                started_monotonic=started_monotonic,
            )
            return timeout_payload
        except Exception as exc:
            err_payload = map_error_to_tool_result(exc)
            telemetry_status = (
                "REJECTED"
                if isinstance(exc, VoiceWorkerError)
                and exc.code == VoiceWorkerErrorCode.BACKEND_VALIDATION_ERROR
                else "FAILED"
            )
            await self._finish_tool(
                tool_call_id=tool_call_id,
                tool_name="check_doctor_availability",
                status=telemetry_status,
                error_code=str(err_payload["error_code"]),
                input_summary=safe_args,
                result_summary=err_payload,
                started_at=started_at,
                started_monotonic=started_monotonic,
            )
            return err_payload

    async def execute_book_appointment(
        self,
        *,
        arguments: dict[str, Any],
        tool_call_id: str,
    ) -> dict[str, Any]:
        """Validate confirmed phone gate + book atomically with idempotency key."""
        started_monotonic = time.monotonic()
        started_at = datetime.now(UTC)
        safe_args = sanitize_dict(arguments, secret_values=self._secret_values)
        await self._emit_state("EXECUTING_TOOL")
        await self._safe_post_tool_execution(
            tool_call_id=tool_call_id,
            tool_name="book_appointment",
            status="STARTED",
            input_summary=safe_args,
            started_at_utc=started_at,
        )

        # Ensure any concurrent transcript/phone verification sync completes before checking gate.
        sync_error = await self._await_phone_sync_or_error(
            tool_call_id=tool_call_id,
            tool_name="book_appointment",
            safe_args=safe_args,
            started_at=started_at,
            started_monotonic=started_monotonic,
        )
        if sync_error is not None:
            return sync_error

        try:
            parsed = BookAppointmentInput.model_validate(arguments)
        except ValidationError as exc:
            err_msg = exc.errors()[0].get("msg", "invalid input")
            err_code = VoiceWorkerErrorCode.BACKEND_VALIDATION_ERROR.value
            err_payload: dict[str, Any] = {
                "ok": False,
                "error_code": err_code,
                "message": f"Missing or invalid booking arguments: {err_msg}",
                "retryable": False,
            }
            await self._finish_tool(
                tool_call_id=tool_call_id,
                tool_name="book_appointment",
                status="REJECTED",
                error_code=err_code,
                input_summary=safe_args,
                result_summary=err_payload,
                started_at=started_at,
                started_monotonic=started_monotonic,
            )
            return err_payload

        gate_error = self._validate_confirmed_phone_match(parsed.caller_phone)
        if gate_error is not None:
            await self._finish_tool(
                tool_call_id=tool_call_id,
                tool_name="book_appointment",
                status="REJECTED",
                error_code=gate_error["error_code"],
                input_summary=safe_args,
                result_summary=gate_error,
                started_at=started_at,
                started_monotonic=started_monotonic,
            )
            return gate_error

        verified_e164 = self._phone.verified_phone_e164
        assert verified_e164 is not None
        patient_norm = (parsed.patient_name or "").strip()
        reason_norm = (parsed.reason_for_visit or "").strip()
        logical_sig = (
            "book",
            parsed.doctor_id,
            parsed.slot_id,
            verified_e164,
            patient_norm,
            reason_norm,
        )
        idempotency_key, epoch = await self._get_or_create_idempotency_key(
            "book",
            logical_sig,
            doctor_id=parsed.doctor_id,
            slot_id=parsed.slot_id,
            verified_e164=verified_e164,
        )

        try:
            response = await asyncio.wait_for(
                self._backend.book_appointment(
                    caller_phone=verified_e164,
                    doctor_id=parsed.doctor_id,
                    slot_id=parsed.slot_id,
                    call_session_id=self._call_id,
                    idempotency_key=idempotency_key,
                    patient_name=parsed.patient_name,
                    reason_for_visit=parsed.reason_for_visit,
                ),
                timeout=self._tool_timeout_secs,
            )
            if await self._should_rebook_after_stale_replay(
                response=response,
                verified_e164=verified_e164,
            ):
                await self._clear_idempotency_key(logical_sig, key=idempotency_key)
                idempotency_key, epoch = await self._get_or_create_idempotency_key(
                    "book",
                    logical_sig,
                    doctor_id=parsed.doctor_id,
                    slot_id=parsed.slot_id,
                    verified_e164=verified_e164,
                )
                response = await asyncio.wait_for(
                    self._backend.book_appointment(
                        caller_phone=verified_e164,
                        doctor_id=parsed.doctor_id,
                        slot_id=parsed.slot_id,
                        call_session_id=self._call_id,
                        idempotency_key=idempotency_key,
                        patient_name=parsed.patient_name,
                        reason_for_visit=parsed.reason_for_visit,
                    ),
                    timeout=self._tool_timeout_secs,
                )

            booked_status = str(response.get("status", "BOOKED"))
            sanitized_appt = sanitize_dict(
                response.get("appointment") or {}, secret_values=self._secret_values
            )
            await self._record_booking_outcome(
                logical_sig,
                idempotency_key,
                epoch,
                appointment_id=str(sanitized_appt.get("id") or "") or None,
                status=booked_status,
            )
            result: dict[str, Any] = {
                "ok": True,
                "status": booked_status,
                "idempotent_replay": bool(response.get("idempotent_replay", False)),
                "recovered_after_timeout": bool(response.get("recovered_after_timeout", False)),
                "appointment": sanitized_appt,
            }
            await self._finish_tool(
                tool_call_id=tool_call_id,
                tool_name="book_appointment",
                status="SUCCEEDED",
                idempotency_key=idempotency_key,
                input_summary=safe_args,
                result_summary={
                    "status": result["status"],
                    "confirmation_code": sanitized_appt.get("confirmation_code"),
                    "idempotent_replay": result["idempotent_replay"],
                },
                started_at=started_at,
                started_monotonic=started_monotonic,
            )
            return result
        except TimeoutError:
            uncertain = UncertainToolOutcomeError(
                "Outer tool timeout exceeded while waiting for booking confirmation.",
                idempotency_key=idempotency_key,
            )
            err_payload = map_error_to_tool_result(uncertain)
            await self._finish_tool(
                tool_call_id=tool_call_id,
                tool_name="book_appointment",
                status="FAILED",
                idempotency_key=idempotency_key,
                error_code=str(err_payload["error_code"]),
                input_summary=safe_args,
                result_summary=err_payload,
                started_at=started_at,
                started_monotonic=started_monotonic,
            )
            return err_payload
        except Exception as exc:
            err_payload = map_error_to_tool_result(exc)
            # Clear cached key on deterministic domain rejection (e.g. slot already taken)
            # so a different attempt stays clean, while keeping key on uncertain timeouts.
            if not isinstance(exc, UncertainToolOutcomeError):
                await self._clear_idempotency_key(logical_sig, key=idempotency_key)
            telemetry_status = (
                "REJECTED"
                if isinstance(exc, VoiceWorkerError)
                and exc.code
                in {
                    VoiceWorkerErrorCode.BACKEND_CONFLICT,
                    VoiceWorkerErrorCode.BACKEND_VALIDATION_ERROR,
                    VoiceWorkerErrorCode.PHONE_VERIFICATION_REQUIRED,
                }
                else "FAILED"
            )
            await self._finish_tool(
                tool_call_id=tool_call_id,
                tool_name="book_appointment",
                status=telemetry_status,
                idempotency_key=idempotency_key,
                error_code=str(err_payload["error_code"]),
                input_summary=safe_args,
                result_summary=err_payload,
                started_at=started_at,
                started_monotonic=started_monotonic,
            )
            return err_payload

    async def execute_cancel_appointment(
        self,
        *,
        arguments: dict[str, Any],
        tool_call_id: str,
    ) -> dict[str, Any]:
        """Validate confirmed phone gate + cancel or list matching appointments safely."""
        started_monotonic = time.monotonic()
        started_at = datetime.now(UTC)
        safe_args = sanitize_dict(arguments, secret_values=self._secret_values)
        await self._emit_state("EXECUTING_TOOL")
        await self._safe_post_tool_execution(
            tool_call_id=tool_call_id,
            tool_name="cancel_appointment",
            status="STARTED",
            input_summary=safe_args,
            started_at_utc=started_at,
        )

        sync_error = await self._await_phone_sync_or_error(
            tool_call_id=tool_call_id,
            tool_name="cancel_appointment",
            safe_args=safe_args,
            started_at=started_at,
            started_monotonic=started_monotonic,
        )
        if sync_error is not None:
            return sync_error

        try:
            parsed = CancelAppointmentInput.model_validate(arguments)
        except ValidationError as exc:
            err_msg = exc.errors()[0].get("msg", "invalid input")
            err_code = VoiceWorkerErrorCode.BACKEND_VALIDATION_ERROR.value
            err_payload: dict[str, Any] = {
                "ok": False,
                "error_code": err_code,
                "message": f"Invalid cancellation arguments: {err_msg}",
                "retryable": False,
            }
            await self._finish_tool(
                tool_call_id=tool_call_id,
                tool_name="cancel_appointment",
                status="REJECTED",
                error_code=err_code,
                input_summary=safe_args,
                result_summary=err_payload,
                started_at=started_at,
                started_monotonic=started_monotonic,
            )
            return err_payload

        gate_error = self._validate_confirmed_phone_match(parsed.caller_phone)
        if gate_error is not None:
            await self._finish_tool(
                tool_call_id=tool_call_id,
                tool_name="cancel_appointment",
                status="REJECTED",
                error_code=gate_error["error_code"],
                input_summary=safe_args,
                result_summary=gate_error,
                started_at=started_at,
                started_monotonic=started_monotonic,
            )
            return gate_error

        verified_e164 = self._phone.verified_phone_e164
        assert verified_e164 is not None

        # When neither appointment_id nor confirmation_code is specified yet,
        # inspect confirmed appointments first via lookup if >1 exist; otherwise let
        # backend cancel_appointment resolve cleanly (single cancel vs SELECTION_REQUIRED).
        logical_sig = (
            "cancel",
            verified_e164,
            parsed.appointment_id or "",
            (parsed.confirmation_code or "").upper(),
        )
        idempotency_key, _ = await self._get_or_create_idempotency_key("cancel", logical_sig)

        try:
            response = await asyncio.wait_for(
                self._backend.cancel_appointment(
                    caller_phone=verified_e164,
                    call_session_id=self._call_id,
                    idempotency_key=idempotency_key,
                    appointment_id=parsed.appointment_id,
                    confirmation_code=parsed.confirmation_code,
                    cancellation_reason=parsed.cancellation_reason,
                ),
                timeout=self._tool_timeout_secs,
            )
            status_val = response.get("status", "CANCELLED")
            if status_val == "SELECTION_REQUIRED":
                # Do not reuse discovery key once caller selects a specific appointment.
                await self._clear_idempotency_key(logical_sig, key=idempotency_key)
            elif status_val == "CANCELLED":
                # Invalidate completed booking key(s) so rebooking creates a fresh record.
                await self._invalidate_booking_keys_after_cancel(
                    verified_e164=verified_e164,
                    cancelled_appointment=response.get("cancelled_appointment"),
                )
                if not parsed.appointment_id and not parsed.confirmation_code:
                    # Empty-selector auto-cancel keys cannot safely distinguish future bookings.
                    await self._clear_idempotency_key(logical_sig, key=idempotency_key)

            result = {
                "ok": True,
                "status": status_val,
                "idempotent_replay": bool(response.get("idempotent_replay", False)),
                "cancelled_appointment": (
                    sanitize_dict(
                        response["cancelled_appointment"], secret_values=self._secret_values
                    )
                    if response.get("cancelled_appointment")
                    else None
                ),
                "matching_appointments": [
                    sanitize_dict(item, secret_values=self._secret_values)
                    for item in response.get("matching_appointments", [])
                    if isinstance(item, dict)
                ],
            }
            await self._finish_tool(
                tool_call_id=tool_call_id,
                tool_name="cancel_appointment",
                status="SUCCEEDED",
                idempotency_key=idempotency_key,
                input_summary=safe_args,
                result_summary={
                    "status": result["status"],
                    "matching_count": len(result["matching_appointments"]),
                    "idempotent_replay": result["idempotent_replay"],
                },
                started_at=started_at,
                started_monotonic=started_monotonic,
            )
            return result
        except TimeoutError:
            uncertain = UncertainToolOutcomeError(
                "Outer tool timeout exceeded while waiting for cancellation confirmation.",
                idempotency_key=idempotency_key,
                caller_message=(
                    "I did not receive final cancellation confirmation yet. Let me verify your "
                    "appointments before retrying."
                ),
            )
            err_payload = map_error_to_tool_result(uncertain)
            await self._finish_tool(
                tool_call_id=tool_call_id,
                tool_name="cancel_appointment",
                status="FAILED",
                idempotency_key=idempotency_key,
                error_code=str(err_payload["error_code"]),
                input_summary=safe_args,
                result_summary=err_payload,
                started_at=started_at,
                started_monotonic=started_monotonic,
            )
            return err_payload
        except Exception as exc:
            err_payload = map_error_to_tool_result(exc)
            if not isinstance(exc, UncertainToolOutcomeError):
                await self._clear_idempotency_key(logical_sig)
            telemetry_status = (
                "REJECTED"
                if isinstance(exc, VoiceWorkerError)
                and exc.code
                in {
                    VoiceWorkerErrorCode.BACKEND_CONFLICT,
                    VoiceWorkerErrorCode.BACKEND_VALIDATION_ERROR,
                    VoiceWorkerErrorCode.PHONE_VERIFICATION_REQUIRED,
                }
                else "FAILED"
            )
            await self._finish_tool(
                tool_call_id=tool_call_id,
                tool_name="cancel_appointment",
                status=telemetry_status,
                idempotency_key=idempotency_key,
                error_code=str(err_payload["error_code"]),
                input_summary=safe_args,
                result_summary=err_payload,
                started_at=started_at,
                started_monotonic=started_monotonic,
            )
            return err_payload

    def _validate_confirmed_phone_match(self, submitted_phone: str) -> dict[str, Any] | None:
        snap = self._phone.snapshot
        if not snap.phone_confirmed or not snap.verified_phone_e164:
            guidance_by_state = {
                "NOT_PROVIDED": (
                    "Phone number is not verified yet. Ask the caller for their 10-digit Indian "
                    "mobile number, repeat all 10 digits back clearly, and wait for confirmation."
                ),
                "AWAITING_REPETITION": (
                    "You have not repeated the full candidate number "
                    f"({snap.caller_phone_masked or 'provided number'}) back to the caller yet. "
                    "Repeat the complete 10-digit number cleanly and wait for confirmation."
                ),
                "AWAITING_CALLER_CONFIRMATION": (
                    "The caller has not explicitly confirmed the repeated mobile number yet. "
                    "Ask them to confirm with a clear 'yes' or correct any digits first."
                ),
                "REJECTED": (
                    "The previous phone number was rejected by the caller. Ask for their correct "
                    "10-digit mobile number, repeat all 10 digits back, and wait for confirmation."
                ),
            }
            err = PhoneVerificationRequiredError(
                guidance_by_state.get(
                    snap.verification_status,
                    PhoneVerificationRequiredError().caller_message,
                )
            )
            return {
                "ok": False,
                "error_code": "PHONE_CONFIRMATION_REQUIRED",
                "verification_status": snap.verification_status,
                "message": err.message,
                "retryable": False,
            }

        normalized_arg = normalize_indian_phone_number(submitted_phone)
        if normalized_arg is None or normalized_arg.e164 != snap.verified_phone_e164:
            masked_sub = mask_phone_display(submitted_phone)
            self._logger.warning(
                "Blocked mutating tool call with unconfirmed phone call_id=%s submitted=%s",
                self._call_id,
                masked_sub,
            )
            return {
                "ok": False,
                "error_code": "PHONE_CONFIRMATION_REQUIRED",
                "verification_status": snap.verification_status,
                "message": (
                    "The phone number passed does not match the caller's confirmed phone number "
                    f"({snap.caller_phone_masked}). Repeat and confirm the caller's new number "
                    "first before booking or cancelling."
                ),
                "retryable": False,
            }
        return None

    async def _await_phone_sync_or_error(
        self,
        *,
        tool_call_id: str,
        tool_name: str,
        safe_args: dict[str, Any],
        started_at: datetime,
        started_monotonic: float,
    ) -> dict[str, Any] | None:
        sync_exc: PhoneVerificationSyncError | None = None
        try:
            await self._phone.wait_until_synced()
        except PhoneVerificationSyncError as exc:
            sync_exc = exc
        if sync_exc is None and self._phone.has_sync_failure:
            sync_exc = PhoneVerificationSyncError()
        if sync_exc is None:
            return None
        err_payload = map_error_to_tool_result(sync_exc)
        await self._finish_tool(
            tool_call_id=tool_call_id,
            tool_name=tool_name,
            status="FAILED",
            error_code=str(err_payload["error_code"]),
            input_summary=safe_args,
            result_summary=err_payload,
            started_at=started_at,
            started_monotonic=started_monotonic,
        )
        return err_payload

    async def _should_rebook_after_stale_replay(
        self,
        *,
        response: dict[str, Any],
        verified_e164: str,
    ) -> bool:
        appt = response.get("appointment") or {}
        appt_status = str(appt.get("status") or "").upper()
        if appt_status == "CANCELLED":
            return True
        if not bool(response.get("idempotent_replay", False)):
            return False
        if bool(response.get("recovered_after_timeout", False)):
            return False
        appt_id = str(appt.get("id") or "")
        if not appt_id:
            return False
        try:
            lookup = await asyncio.wait_for(
                self._backend.lookup_appointments(
                    caller_phone=verified_e164,
                    call_session_id=self._call_id,
                    include_past=True,
                ),
                timeout=self._tool_timeout_secs,
            )
        except Exception as exc:
            self._logger.warning(
                "Unable to cross-check replayed booking status call_id=%s err=%s",
                self._call_id,
                exc,
            )
            return False
        active_ids = {
            str(item.get("id") or "")
            for item in lookup.get("appointments", [])
            if str(item.get("status") or "").upper() == "CONFIRMED"
        }
        return appt_id not in active_ids

    async def _get_or_create_idempotency_key(
        self,
        op: str,
        sig: tuple[str, ...],
        *,
        doctor_id: str | None = None,
        slot_id: str | None = None,
        verified_e164: str | None = None,
    ) -> tuple[str, int]:
        async with self._idempotency_lock:
            existing = self._active_idempotency_keys.get(sig)
            if existing is not None:
                meta = self._booking_key_meta.get(existing)
                epoch = int(meta["epoch"]) if meta is not None else self._mutation_epoch
                return existing, epoch
            created = f"voice:{self._call_id}:{op}:{uuid4().hex[:16]}"
            self._active_idempotency_keys[sig] = created
            epoch = self._mutation_epoch
            if op == "book":
                self._booking_key_meta[created] = {
                    "sig": sig,
                    "doctor_id": doctor_id or "",
                    "slot_id": slot_id or "",
                    "verified_e164": verified_e164 or "",
                    "appointment_id": None,
                    "status": "IN_FLIGHT",
                    "epoch": epoch,
                }
            return created, epoch

    async def _clear_idempotency_key(self, sig: tuple[str, ...], *, key: str | None = None) -> None:
        async with self._idempotency_lock:
            current = self._active_idempotency_keys.get(sig)
            if current is None:
                return
            if key is not None and current != key:
                return
            self._active_idempotency_keys.pop(sig, None)
            self._booking_key_meta.pop(current, None)

    async def _record_booking_outcome(
        self,
        sig: tuple[str, ...],
        key: str,
        epoch: int,
        *,
        appointment_id: str | None,
        status: str,
    ) -> None:
        async with self._idempotency_lock:
            if self._active_idempotency_keys.get(sig) != key:
                return
            meta = self._booking_key_meta.get(key)
            if meta is None or int(meta.get("epoch", -1)) != epoch:
                return
            meta["appointment_id"] = appointment_id
            meta["status"] = status
            if status == "BOOKED":
                # A newly booked appointment supersedes any earlier generic cancel lookup key.
                verified_e164 = str(meta.get("verified_e164") or "")
                if verified_e164:
                    self._active_idempotency_keys.pop(("cancel", verified_e164, "", ""), None)

    async def _invalidate_booking_keys_after_cancel(
        self,
        *,
        verified_e164: str,
        cancelled_appointment: dict[str, Any] | None,
    ) -> None:
        cancelled_id = str((cancelled_appointment or {}).get("id") or "")
        cancelled_doctor = str((cancelled_appointment or {}).get("doctor_id") or "")
        cancelled_slot = str((cancelled_appointment or {}).get("slot_id") or "")
        async with self._idempotency_lock:
            self._mutation_epoch += 1
            matching_sigs: list[tuple[str, ...]] = []
            for sig, key in self._active_idempotency_keys.items():
                if not sig or sig[0] != "book":
                    continue
                meta = self._booking_key_meta.get(key) or {}
                sig_doctor = sig[1] if len(sig) > 1 else ""
                sig_slot = sig[2] if len(sig) > 2 else ""
                sig_phone = sig[3] if len(sig) > 3 else ""
                same_appt = bool(cancelled_id and meta.get("appointment_id") == cancelled_id)
                same_slot = bool(
                    cancelled_slot
                    and sig_slot == cancelled_slot
                    and (not cancelled_doctor or sig_doctor == cancelled_doctor)
                    and sig_phone == verified_e164
                )
                fallback_phone_only = (
                    not cancelled_id and not cancelled_slot and sig_phone == verified_e164
                )
                if same_appt or same_slot or fallback_phone_only:
                    matching_sigs.append(sig)
            for sig in matching_sigs:
                removed_key = self._active_idempotency_keys.pop(sig, None)
                if removed_key is not None:
                    self._booking_key_meta.pop(removed_key, None)

    async def _emit_state(self, agent_state: str) -> None:
        if self._on_agent_state_change is None:
            return
        try:
            await self._on_agent_state_change(agent_state)
        except Exception as exc:
            self._logger.warning(
                "Agent state update callback failed call_id=%s state=%s err=%s",
                self._call_id,
                agent_state,
                exc,
            )

    async def _safe_post_tool_execution(
        self,
        *,
        tool_call_id: str,
        tool_name: str,
        status: str,
        idempotency_key: str | None = None,
        input_summary: dict[str, Any] | None = None,
        result_summary: dict[str, Any] | None = None,
        error_code: str | None = None,
        started_at_utc: datetime | None = None,
        completed_at_utc: datetime | None = None,
        duration_ms: float | None = None,
    ) -> None:
        try:
            await self._backend.post_tool_execution(
                self._call_id,
                tool_call_id=tool_call_id,
                tool_name=tool_name,
                status=status,
                idempotency_key=idempotency_key,
                input_summary=input_summary,
                result_summary=result_summary,
                error_code=error_code,
                started_at_utc=started_at_utc,
                completed_at_utc=completed_at_utc,
                duration_ms=duration_ms,
            )
        except Exception as exc:
            self._logger.warning(
                "Non-fatal tool telemetry failure call_id=%s tool=%s status=%s err=%s",
                self._call_id,
                tool_name,
                status,
                exc,
            )

    async def _finish_tool(
        self,
        *,
        tool_call_id: str,
        tool_name: str,
        status: str,
        idempotency_key: str | None = None,
        input_summary: dict[str, Any] | None = None,
        result_summary: dict[str, Any] | None = None,
        error_code: str | None = None,
        started_at: datetime,
        started_monotonic: float,
    ) -> None:
        completed_at = datetime.now(UTC)
        duration_ms = round(max(0.0, (time.monotonic() - started_monotonic) * 1000.0), 2)
        await self._safe_post_tool_execution(
            tool_call_id=tool_call_id,
            tool_name=tool_name,
            status=status,
            idempotency_key=idempotency_key,
            input_summary=input_summary,
            result_summary=result_summary,
            error_code=error_code,
            started_at_utc=started_at,
            completed_at_utc=completed_at,
            duration_ms=duration_ms,
        )
        await self._emit_state("PROCESSING")
