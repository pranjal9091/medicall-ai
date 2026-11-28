"""Typed asynchronous HTTP client for MediCall AI services/api control plane."""

from __future__ import annotations

import asyncio
import logging
from datetime import datetime
from typing import Any
from uuid import uuid4

import httpx
from pydantic import BaseModel

from medicall_voice.config import VoiceWorkerSettings
from medicall_voice.errors import (
    BackendAuthError,
    BackendClientError,
    BackendConflictError,
    BackendTimeoutError,
    BackendValidationError,
    UncertainToolOutcomeError,
    VoiceWorkerErrorCode,
)
from medicall_voice.logging_utils import sanitize_dict, sanitize_text


class CallSessionSummary(BaseModel):
    """Subset of M2 CallSummaryDTO needed by voice worker lifecycle management."""

    id: str
    pc_id: str | None = None
    status: str
    agent_state: str = "IDLE"
    caller_phone_masked: str | None = None
    phone_verification_status: str = "NOT_PROVIDED"
    phone_confirmed: bool = False
    started_at: datetime | None = None


class PhoneVerificationResult(BaseModel):
    """Response model for PATCH /api/v1/internal/calls/{call_id}/phone-verification."""

    call_id: str
    verification_status: str
    phone_confirmed: bool
    caller_phone_masked: str | None = None
    ambiguous: bool = False
    message: str = ""


class BackendApiClient:
    """HTTP boundary client communicating exclusively with services/api."""

    _RETRYABLE_STATUS_CODES = frozenset({502, 503, 504})

    def __init__(
        self,
        settings: VoiceWorkerSettings,
        *,
        client: httpx.AsyncClient | None = None,
        logger: logging.Logger | None = None,
    ) -> None:
        self._settings = settings
        self._logger = logger or logging.getLogger("medicall_voice")
        self._secret_values = settings.secret_values()
        if client is not None:
            self._client = client
            self._owns_client = False
        else:
            timeout = httpx.Timeout(
                connect=settings.backend_connect_timeout_secs,
                read=settings.backend_request_timeout_secs,
                write=settings.backend_request_timeout_secs,
                pool=settings.backend_connect_timeout_secs,
            )
            self._client = httpx.AsyncClient(
                base_url=settings.normalized_backend_url,
                timeout=timeout,
                limits=httpx.Limits(max_connections=32, max_keepalive_connections=16),
            )
            self._owns_client = True

    async def aclose(self) -> None:
        """Close the underlying HTTP connection pool when owned by this client."""
        if self._owns_client:
            await self._client.aclose()

    def _build_headers(
        self,
        *,
        internal: bool = False,
        idempotency_key: str | None = None,
        request_id: str | None = None,
    ) -> dict[str, str]:
        headers: dict[str, str] = {
            "X-Request-ID": request_id or uuid4().hex[:16],
        }
        if internal:
            token = self._settings.internal_service_token
            if not token:
                raise BackendAuthError(
                    "INTERNAL_SERVICE_TOKEN is not configured for internal API calls.",
                    status_code=503,
                )
            headers["X-Internal-Token"] = token
        if idempotency_key:
            headers["Idempotency-Key"] = idempotency_key
        return headers

    async def check_health(self) -> dict[str, Any]:
        """Query services/api /api/v1/health to verify backend reachability."""
        return await self._request_json("GET", "/api/v1/health", retry_safe=True)

    async def check_readiness(self) -> dict[str, Any]:
        """Query services/api /api/v1/system/readiness to verify database readiness."""
        return await self._request_json("GET", "/api/v1/system/readiness", retry_safe=True)

    async def create_call(
        self,
        *,
        pc_id: str | None = None,
        initial_status: str = "INITIALIZING",
    ) -> CallSessionSummary:
        """Create a persisted call session before attaching audio pipelines."""
        body: dict[str, Any] = {"initial_status": initial_status}
        if pc_id is not None:
            body["pc_id"] = pc_id
        data = await self._request_json(
            "POST",
            "/api/v1/calls",
            json_body=body,
            internal=bool(self._settings.internal_service_token),
            retry_safe=False,
        )
        return CallSessionSummary.model_validate(data)

    async def get_call(self, call_id: str) -> CallSessionSummary:
        """Fetch the authoritative call session summary from services/api."""
        data = await self._request_json("GET", f"/api/v1/calls/{call_id}", retry_safe=True)
        return CallSessionSummary.model_validate(data)

    async def update_call_status(
        self,
        call_id: str,
        *,
        status: str,
        disconnect_reason: str | None = None,
        summary_text: str | None = None,
    ) -> CallSessionSummary:
        """Transition an existing call session's lifecycle state."""
        body: dict[str, Any] = {"status": status}
        if disconnect_reason is not None:
            body["disconnect_reason"] = sanitize_text(disconnect_reason, self._secret_values)[:160]
        if summary_text is not None:
            body["summary_text"] = sanitize_text(summary_text, self._secret_values)[:2000]
        data = await self._request_json(
            "PATCH",
            f"/api/v1/calls/{call_id}/status",
            json_body=body,
            internal=bool(self._settings.internal_service_token),
            retry_safe=False,
        )
        return CallSessionSummary.model_validate(data)

    async def post_internal_event(
        self,
        call_id: str,
        *,
        event_type: str,
        payload: dict[str, Any],
        event_id: str | None = None,
        timestamp_utc: datetime | None = None,
    ) -> dict[str, Any]:
        """Forward a sanitized worker event to /api/v1/internal/calls/{call_id}/events."""
        body: dict[str, Any] = {
            "event_type": event_type,
            "payload": sanitize_dict(payload, secret_values=self._secret_values),
        }
        if event_id is not None:
            body["event_id"] = event_id
        if timestamp_utc is not None:
            body["timestamp_utc"] = timestamp_utc.isoformat()
        return await self._request_json(
            "POST",
            f"/api/v1/internal/calls/{call_id}/events",
            json_body=body,
            internal=True,
            retry_safe=bool(event_id),
        )

    async def post_transcript_turn(
        self,
        call_id: str,
        *,
        turn_index: int,
        speaker: str,
        text: str,
        is_final: bool = True,
        was_interrupted: bool = False,
        timestamp_utc: datetime | None = None,
        stt_latency_ms: float | None = None,
        llm_ttfb_ms: float | None = None,
        tts_ttfb_ms: float | None = None,
    ) -> dict[str, Any]:
        """Persist and broadcast a PII-sanitized transcript turn."""
        safe_text = sanitize_text(text.strip(), self._secret_values)[:4000]
        if not safe_text:
            return {"deduplicated": True, "skipped": True}
        body: dict[str, Any] = {
            "turn_index": turn_index,
            "speaker": speaker,
            "text": safe_text,
            "is_final": is_final,
            "was_interrupted": was_interrupted,
        }
        if timestamp_utc is not None:
            body["timestamp_utc"] = timestamp_utc.isoformat()
        if stt_latency_ms is not None:
            body["stt_latency_ms"] = round(max(0.0, stt_latency_ms), 2)
        if llm_ttfb_ms is not None:
            body["llm_ttfb_ms"] = round(max(0.0, llm_ttfb_ms), 2)
        if tts_ttfb_ms is not None:
            body["tts_ttfb_ms"] = round(max(0.0, tts_ttfb_ms), 2)
        return await self._request_json(
            "POST",
            f"/api/v1/internal/calls/{call_id}/transcript",
            json_body=body,
            internal=True,
            retry_safe=is_final,
        )

    async def post_tool_execution(
        self,
        call_id: str,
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
    ) -> dict[str, Any]:
        """Record sanitized tool lifecycle metadata for observability."""
        body: dict[str, Any] = {
            "tool_call_id": tool_call_id,
            "tool_name": tool_name,
            "status": status,
            "input_summary": sanitize_dict(input_summary or {}, secret_values=self._secret_values),
            "result_summary": sanitize_dict(
                result_summary or {}, secret_values=self._secret_values
            ),
        }
        if idempotency_key is not None:
            body["idempotency_key"] = idempotency_key
        if error_code is not None:
            body["error_code"] = error_code
        if started_at_utc is not None:
            body["started_at_utc"] = started_at_utc.isoformat()
        if completed_at_utc is not None:
            body["completed_at_utc"] = completed_at_utc.isoformat()
        if duration_ms is not None:
            body["duration_ms"] = round(max(0.0, duration_ms), 2)
        return await self._request_json(
            "POST",
            f"/api/v1/internal/calls/{call_id}/tool-executions",
            json_body=body,
            internal=True,
            retry_safe=False,
        )

    async def update_phone_verification(
        self,
        call_id: str,
        *,
        action: str,
        raw_phone: str | None = None,
        agent_spoken_text: str | None = None,
        caller_utterance: str | None = None,
    ) -> PhoneVerificationResult:
        """Advance CallSession phone verification strictly via M2 state machine endpoint."""
        body: dict[str, Any] = {"action": action}
        if raw_phone is not None:
            body["raw_phone"] = raw_phone
        if agent_spoken_text is not None:
            body["agent_spoken_text"] = agent_spoken_text[:2000]
        if caller_utterance is not None:
            body["caller_utterance"] = caller_utterance[:1000]
        data = await self._request_json(
            "PATCH",
            f"/api/v1/internal/calls/{call_id}/phone-verification",
            json_body=body,
            internal=True,
            retry_safe=False,
        )
        return PhoneVerificationResult.model_validate(data)

    async def check_doctor_availability(
        self,
        *,
        call_session_id: str | None = None,
        doctor_id: str | None = None,
        doctor_name: str | None = None,
        specialty: str | None = None,
        preferred_date: str | None = None,
        time_of_day: str = "any",
        limit: int = 5,
    ) -> dict[str, Any]:
        """Invoke POST /api/v1/tools/check-doctor-availability (read-only query)."""
        body: dict[str, Any] = {
            "time_of_day": time_of_day,
            "limit": limit,
        }
        if call_session_id is not None:
            body["call_session_id"] = call_session_id
        if doctor_id is not None:
            body["doctor_id"] = doctor_id
        if doctor_name is not None:
            body["doctor_name"] = doctor_name
        if specialty is not None:
            body["specialty"] = specialty
        if preferred_date is not None:
            body["preferred_date"] = preferred_date
        return await self._request_json(
            "POST",
            "/api/v1/tools/check-doctor-availability",
            json_body=body,
            retry_safe=True,
        )

    async def lookup_appointments(
        self,
        *,
        caller_phone: str,
        call_session_id: str,
        include_past: bool = False,
    ) -> dict[str, Any]:
        """Lookup existing appointments for a confirmed caller phone and call session."""
        return await self._request_json(
            "GET",
            "/api/v1/appointments/lookup",
            params={
                "caller_phone": caller_phone,
                "call_session_id": call_session_id,
                "include_past": str(include_past).lower(),
            },
            retry_safe=True,
        )

    async def get_appointment(self, appointment_id: str) -> dict[str, Any]:
        """Fetch full appointment record including status directly by ID."""
        return await self._request_json(
            "GET",
            f"/api/v1/appointments/{appointment_id}",
            retry_safe=True,
        )

    async def book_appointment(
        self,
        *,
        caller_phone: str,
        doctor_id: str,
        slot_id: str,
        call_session_id: str,
        idempotency_key: str,
        patient_name: str | None = None,
        reason_for_visit: str | None = None,
    ) -> dict[str, Any]:
        """Invoke POST /api/v1/tools/book-appointment with deterministic uncertain-outcome check."""
        body: dict[str, Any] = {
            "caller_phone": caller_phone,
            "doctor_id": doctor_id,
            "slot_id": slot_id,
            "call_session_id": call_session_id,
            "idempotency_key": idempotency_key,
        }
        if patient_name is not None:
            body["patient_name"] = patient_name
        if reason_for_visit is not None:
            body["reason_for_visit"] = reason_for_visit

        try:
            return await self._request_json(
                "POST",
                "/api/v1/tools/book-appointment",
                json_body=body,
                internal=bool(self._settings.internal_service_token),
                idempotency_key=idempotency_key,
                retry_safe=False,
            )
        except BackendClientError as exc:
            if not exc.retryable:
                raise
            # Timeout or 502/503/504: inspect backend truth before reporting outcome.
            recovered = await self._resolve_uncertain_booking(
                caller_phone=caller_phone,
                call_session_id=call_session_id,
                doctor_id=doctor_id,
                slot_id=slot_id,
                idempotency_key=idempotency_key,
                original_error=exc,
            )
            return recovered

    async def cancel_appointment(
        self,
        *,
        caller_phone: str,
        call_session_id: str,
        idempotency_key: str,
        appointment_id: str | None = None,
        confirmation_code: str | None = None,
        cancellation_reason: str | None = None,
    ) -> dict[str, Any]:
        """Invoke POST /api/v1/tools/cancel-appointment without blind retry on uncertain failure."""
        body: dict[str, Any] = {
            "caller_phone": caller_phone,
            "call_session_id": call_session_id,
            "idempotency_key": idempotency_key,
        }
        if appointment_id is not None:
            body["appointment_id"] = appointment_id
        if confirmation_code is not None:
            body["confirmation_code"] = confirmation_code
        if cancellation_reason is not None:
            body["cancellation_reason"] = cancellation_reason

        try:
            return await self._request_json(
                "POST",
                "/api/v1/tools/cancel-appointment",
                json_body=body,
                internal=bool(self._settings.internal_service_token),
                idempotency_key=idempotency_key,
                retry_safe=False,
            )
        except BackendClientError as exc:
            if not exc.retryable:
                raise
            recovered = await self._resolve_uncertain_cancellation(
                caller_phone=caller_phone,
                call_session_id=call_session_id,
                appointment_id=appointment_id,
                confirmation_code=confirmation_code,
                idempotency_key=idempotency_key,
                original_error=exc,
            )
            return recovered

    async def resolve_uncertain_booking_with_budget(
        self,
        *,
        caller_phone: str,
        call_session_id: str,
        doctor_id: str,
        slot_id: str,
        idempotency_key: str,
        budget_secs: float = 5.0,
    ) -> dict[str, Any] | None:
        """Inspect persisted state with an independent reserved timeout budget."""
        try:
            return await asyncio.wait_for(
                self._resolve_uncertain_booking(
                    caller_phone=caller_phone,
                    call_session_id=call_session_id,
                    doctor_id=doctor_id,
                    slot_id=slot_id,
                    idempotency_key=idempotency_key,
                    original_error=BackendTimeoutError(
                        "Booking mutation timed out before receiving response."
                    ),
                ),
                timeout=budget_secs,
            )
        except Exception:
            return None

    async def resolve_uncertain_cancellation_with_budget(
        self,
        *,
        caller_phone: str,
        call_session_id: str,
        appointment_id: str | None,
        confirmation_code: str | None,
        idempotency_key: str,
        budget_secs: float = 5.0,
    ) -> dict[str, Any] | None:
        """Inspect persisted state with an independent reserved timeout budget for cancellation."""
        try:
            return await asyncio.wait_for(
                self._resolve_uncertain_cancellation(
                    caller_phone=caller_phone,
                    call_session_id=call_session_id,
                    appointment_id=appointment_id,
                    confirmation_code=confirmation_code,
                    idempotency_key=idempotency_key,
                    original_error=BackendTimeoutError(
                        "Cancellation mutation timed out before receiving response."
                    ),
                ),
                timeout=budget_secs,
            )
        except Exception:
            return None

    async def _resolve_uncertain_cancellation(
        self,
        *,
        caller_phone: str,
        call_session_id: str,
        appointment_id: str | None,
        confirmation_code: str | None,
        idempotency_key: str,
        original_error: BackendClientError,
    ) -> dict[str, Any]:
        """Verify persisted appointment cancellation state after an uncertain cancel write."""
        matched: dict[str, Any] | None = None
        if appointment_id:
            try:
                matched = await self.get_appointment(appointment_id)
            except Exception:
                matched = None

        if matched is None:
            try:
                lookup = await self.lookup_appointments(
                    caller_phone=caller_phone,
                    call_session_id=call_session_id,
                    include_past=True,
                )
                appointments = lookup.get("appointments", [])
                for appt in appointments:
                    if not isinstance(appt, dict):
                        continue
                    if appointment_id and appt.get("id") == appointment_id:
                        matched = appt
                        break
                    if confirmation_code and appt.get("confirmation_code") == confirmation_code:
                        matched = appt
                        break
            except Exception as lookup_exc:
                if matched is None:
                    err_msg = (
                        f"Cancellation outcome uncertain and lookup also failed: "
                        f"{original_error.message}"
                    )
                    raise UncertainToolOutcomeError(
                        err_msg,
                        idempotency_key=idempotency_key,
                    ) from lookup_exc

        if matched is not None:
            if matched.get("status") == "CANCELLED":
                # Cancellation successfully committed in the database before the network dropped!
                return {
                    "ok": True,
                    "status": "CANCELLED",
                    "idempotent_replay": True,
                    "recovered_after_timeout": True,
                    "matching_appointments": [matched],
                }
            elif matched.get("status") == "CONFIRMED":
                # Cancellation definitely did not commit; appointment is still confirmed!
                raise UncertainToolOutcomeError(
                    f"Cancellation did not commit before timeout: appointment "
                    f"{matched.get('confirmation_code')} remains confirmed.",
                    idempotency_key=idempotency_key,
                    caller_message=(
                        "I was unable to cancel the appointment because the system timed out. "
                        "The appointment is still confirmed. Would you like me to try cancelling "
                        "again?"
                    ),
                )

        raise UncertainToolOutcomeError(
            f"Cancellation outcome could not be verified: {original_error.message}",
            idempotency_key=idempotency_key,
        )

    async def _resolve_uncertain_booking(
        self,
        *,
        caller_phone: str,
        call_session_id: str,
        doctor_id: str,
        slot_id: str,
        idempotency_key: str,
        original_error: BackendClientError,
    ) -> dict[str, Any]:
        """Verify persisted appointments via GET /appointments/lookup after an uncertain write."""
        try:
            lookup = await self.lookup_appointments(
                caller_phone=caller_phone,
                call_session_id=call_session_id,
                include_past=False,
            )
        except Exception as lookup_exc:
            raise UncertainToolOutcomeError(
                f"Booking request failed cleanly check also failed: {original_error.message}",
                idempotency_key=idempotency_key,
            ) from lookup_exc

        for appt in lookup.get("appointments", []):
            if (
                isinstance(appt, dict)
                and appt.get("doctor_id") == doctor_id
                and appt.get("slot_id") == slot_id
                and appt.get("status") == "CONFIRMED"
            ):
                return {
                    "status": "BOOKED",
                    "idempotent_replay": True,
                    "recovered_after_timeout": True,
                    "appointment": appt,
                }

        raise UncertainToolOutcomeError(
            f"Booking outcome could not be confirmed after failure: {original_error.message}",
            idempotency_key=idempotency_key,
        )

    async def _request_json(
        self,
        method: str,
        path: str,
        *,
        params: dict[str, Any] | None = None,
        json_body: dict[str, Any] | None = None,
        internal: bool = False,
        idempotency_key: str | None = None,
        retry_safe: bool = False,
    ) -> dict[str, Any]:
        attempts = 1 + (self._settings.backend_max_read_retries if retry_safe else 0)
        last_exc: Exception | None = None

        for attempt in range(attempts):
            headers = self._build_headers(internal=internal, idempotency_key=idempotency_key)
            try:
                response = await self._client.request(
                    method=method,
                    url=path,
                    params=params,
                    json=json_body,
                    headers=headers,
                )
            except httpx.TimeoutException as exc:
                last_exc = exc
                if attempt + 1 < attempts:
                    await asyncio.sleep(self._settings.backend_retry_backoff_secs * (2**attempt))
                    continue
                raise BackendTimeoutError(f"Backend timeout during {method} {path}") from exc
            except httpx.RequestError as exc:
                last_exc = exc
                if attempt + 1 < attempts:
                    await asyncio.sleep(self._settings.backend_retry_backoff_secs * (2**attempt))
                    continue
                raise BackendClientError(
                    f"Backend transport error during {method} {path}: {exc.__class__.__name__}",
                    code=VoiceWorkerErrorCode.BACKEND_UNAVAILABLE,
                    caller_message="The clinic scheduling system is temporarily unreachable.",
                    retryable=True,
                ) from exc

            if response.status_code in self._RETRYABLE_STATUS_CODES and attempt + 1 < attempts:
                await asyncio.sleep(self._settings.backend_retry_backoff_secs * (2**attempt))
                continue

            return self._parse_response(method, path, response)

        raise BackendClientError(
            f"Exhausted retries for {method} {path}: {last_exc}",
            code=VoiceWorkerErrorCode.BACKEND_UNAVAILABLE,
            retryable=True,
        )

    def _parse_response(self, method: str, path: str, response: httpx.Response) -> dict[str, Any]:
        payload: dict[str, Any] = {}
        try:
            decoded = response.json()
            if isinstance(decoded, dict):
                payload = decoded
        except Exception:
            payload = {}

        if 200 <= response.status_code < 300:
            return payload

        raw_error = payload.get("error")
        error_block: dict[str, Any] = raw_error if isinstance(raw_error, dict) else {}
        backend_code = error_block.get("code")
        backend_msg = error_block.get("message") or payload.get("detail") or response.reason_phrase
        raw_details = error_block.get("details")
        details_dict: dict[str, Any] = raw_details if isinstance(raw_details, dict) else {}
        safe_msg = sanitize_text(str(backend_msg), self._secret_values)

        if response.status_code in {401, 403}:
            raise BackendAuthError(
                f"{method} {path} unauthorized ({response.status_code}): {safe_msg}",
                status_code=response.status_code,
            )
        if response.status_code == 409:
            raise BackendConflictError(
                safe_msg,
                status_code=response.status_code,
                backend_error_code=str(backend_code) if backend_code else None,
                caller_message=safe_msg,
                details=details_dict,
            )
        if response.status_code in {400, 404, 422}:
            raise BackendValidationError(
                safe_msg,
                status_code=response.status_code,
                backend_error_code=str(backend_code) if backend_code else None,
                caller_message=safe_msg,
                details=details_dict,
            )
        if response.status_code in self._RETRYABLE_STATUS_CODES:
            raise BackendClientError(
                f"{method} {path} returned transient {response.status_code}: {safe_msg}",
                code=VoiceWorkerErrorCode.BACKEND_UNAVAILABLE,
                caller_message=(
                    "The clinic scheduling service is temporarily busy. Please try again."
                ),
                retryable=True,
                status_code=response.status_code,
                backend_error_code=str(backend_code) if backend_code else None,
            )
        raise BackendClientError(
            f"{method} {path} failed with HTTP {response.status_code}: {safe_msg}",
            code=VoiceWorkerErrorCode.TOOL_EXECUTION_ERROR,
            caller_message="Our scheduling system encountered an internal error.",
            retryable=False,
            status_code=response.status_code,
            backend_error_code=str(backend_code) if backend_code else None,
        )
