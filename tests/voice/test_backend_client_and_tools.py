"""Unit and real-backend integration tests for config, HTTP client, phone gate, and tools."""

from __future__ import annotations

import json
from typing import Any

import httpx
import pytest

from medicall_api.api.v1.doctors import list_doctors
from medicall_api.services.query_service import QueryService
from medicall_voice.clients.backend_client import BackendApiClient
from medicall_voice.config import VoiceWorkerSettings
from medicall_voice.errors import UncertainToolOutcomeError, VoiceWorkerErrorCode
from medicall_voice.phone.coordinator import PhoneVerificationCoordinator
from medicall_voice.tools.handlers import AppointmentToolExecutor
from medicall_voice.tools.schemas import TOOL_NAMES, build_appointment_tools_schema


def test_voice_worker_config_validation_and_ice_servers() -> None:
    empty = VoiceWorkerSettings(
        _env_file=None,  # type: ignore[call-arg]
        internal_service_token="change_me_to_a_long_random_secret_in_dev_and_prod",
        elevenlabs_api_key="replace-with-elevenlabs-api-key",
        elevenlabs_voice_id="",
        gemini_api_key="",
        google_api_key="google-fallback-key",
        webrtc_stun_urls="stun:stun1.example.com:3478,stun:stun2.example.com:3478",
        webrtc_turn_url="turn:turn.example.com:3478",
        webrtc_turn_username="turn-user",
        webrtc_turn_credential="turn-pass",
    )
    assert empty.effective_gemini_api_key == "google-fallback-key"
    assert empty.is_live_pipeline_configured is False
    missing = empty.missing_required_config()
    assert "INTERNAL_SERVICE_TOKEN" in missing
    assert "ELEVENLABS_API_KEY" in missing
    assert "ELEVENLABS_VOICE_ID" in missing
    assert "GEMINI_API_KEY" not in missing

    ice = empty.ice_servers()
    assert len(ice) == 2
    assert ice[0].urls == ["stun:stun1.example.com:3478", "stun:stun2.example.com:3478"]
    assert ice[1].urls == "turn:turn.example.com:3478"
    assert "google-fallback-key" in empty.secret_values()
    assert "turn-pass" in empty.secret_values()


def test_tools_schema_registers_only_three_required_tools() -> None:
    schema = build_appointment_tools_schema()
    names = tuple(tool.name for tool in schema.standard_tools)
    assert names == TOOL_NAMES
    assert len(names) == 3


async def test_backend_client_retries_reads_only_and_checks_uncertain_bookings(
    configured_voice_settings: VoiceWorkerSettings,
) -> None:
    read_attempts = 0
    book_attempts = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal read_attempts, book_attempts
        assert request.headers.get("X-Request-ID")

        if request.url.path == "/api/v1/tools/check-doctor-availability":
            read_attempts += 1
            if read_attempts == 1:
                return httpx.Response(503, json={"detail": "busy"})
            return httpx.Response(
                200,
                json={
                    "status": "AVAILABLE",
                    "matched_doctors": [],
                    "available_slots": [],
                    "fallback_slots": [],
                },
            )

        if request.url.path == "/api/v1/tools/book-appointment":
            book_attempts += 1
            assert request.headers.get("Idempotency-Key") == "idem-book-1"
            raise httpx.ReadTimeout("socket timed out after commit", request=request)

        if request.url.path == "/api/v1/appointments/lookup":
            return httpx.Response(
                200,
                json={
                    "call_session_id": "call-1",
                    "caller_phone_masked": "+91XXXXXX3210",
                    "appointments": [
                        {
                            "id": "appt-99",
                            "confirmation_code": "MC-9999",
                            "doctor_id": "doc-1",
                            "slot_id": "slot-1",
                            "status": "CONFIRMED",
                        }
                    ],
                },
            )

        return httpx.Response(404)

    mock_http = httpx.AsyncClient(
        transport=httpx.MockTransport(handler),
        base_url="http://backend.test",
    )
    async with mock_http:
        client = BackendApiClient(configured_voice_settings, client=mock_http)
        avail = await client.check_doctor_availability(doctor_name="Sharma")
        assert avail["status"] == "AVAILABLE"
        assert read_attempts == 2

        # Recover committed booking deterministically without retrying POST /book-appointment.
        booked = await client.book_appointment(
            caller_phone="+919876543210",
            doctor_id="doc-1",
            slot_id="slot-1",
            call_session_id="call-1",
            idempotency_key="idem-book-1",
        )
        assert book_attempts == 1
        assert booked["status"] == "BOOKED"
        assert booked["recovered_after_timeout"] is True
        assert booked["appointment"]["confirmation_code"] == "MC-9999"


async def test_backend_client_uncertain_booking_without_match_raises_explicit_error(
    configured_voice_settings: VoiceWorkerSettings,
) -> None:
    book_attempts = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal book_attempts
        if request.url.path == "/api/v1/tools/book-appointment":
            book_attempts += 1
            raise httpx.ReadTimeout("timeout", request=request)
        if request.url.path == "/api/v1/appointments/lookup":
            return httpx.Response(
                200,
                json={
                    "call_session_id": "call-2",
                    "caller_phone_masked": "+91XXXXXX3210",
                    "appointments": [],
                },
            )
        return httpx.Response(404)

    mock_http = httpx.AsyncClient(
        transport=httpx.MockTransport(handler),
        base_url="http://backend.test",
    )
    async with mock_http:
        client = BackendApiClient(configured_voice_settings, client=mock_http)
        with pytest.raises(UncertainToolOutcomeError) as exc_info:
            await client.book_appointment(
                caller_phone="+919876543210",
                doctor_id="doc-1",
                slot_id="slot-1",
                call_session_id="call-2",
                idempotency_key="idem-book-2",
            )
        assert book_attempts == 1
        assert exc_info.value.code == VoiceWorkerErrorCode.UNCERTAIN_BOOKING_OUTCOME


async def test_end_to_end_phone_gate_booking_idempotency_and_cancellation_with_real_api(
    real_backend_client: BackendApiClient,
    real_api_backend: dict[str, Any],
    configured_voice_settings: VoiceWorkerSettings,
) -> None:
    call = await real_backend_client.create_call(pc_id="pc-int-1", initial_status="ACTIVE")
    phone = PhoneVerificationCoordinator(call_id=call.id, backend_client=real_backend_client)
    state_history: list[str] = []

    async def _on_state(state: str) -> None:
        state_history.append(state)

    executor = AppointmentToolExecutor(
        call_id=call.id,
        backend_client=real_backend_client,
        phone_coordinator=phone,
        on_agent_state_change=_on_state,
        secret_values=configured_voice_settings.secret_values(),
    )

    # 1. Check availability without needing phone confirmation first.
    avail = await executor.execute_check_doctor_availability(
        arguments={"specialty": "Cardiology", "limit": 3},
        tool_call_id="tc-avail-1",
    )
    assert avail["ok"] is True
    assert avail["status"] == "AVAILABLE"
    slot = avail["available_slots"][0]
    doctor_id = slot["doctor_id"]
    slot_id = slot["slot_id"]

    # 2. Booking BEFORE phone submission must fail cleanly.
    blocked_1 = await executor.execute_book_appointment(
        arguments={
            "caller_phone": "+919876543210",
            "doctor_id": doctor_id,
            "slot_id": slot_id,
        },
        tool_call_id="tc-book-blocked-1",
    )
    assert blocked_1["ok"] is False
    assert blocked_1["error_code"] == "PHONE_CONFIRMATION_REQUIRED"

    # 3. Caller speaks number -> state AWAITING_REPETITION -> booking still blocked.
    snap1 = await phone.handle_caller_utterance("My phone is nine eight seven six five 43210")
    assert snap1.verification_status == "AWAITING_REPETITION"
    assert snap1.phone_confirmed is False

    blocked_2 = await executor.execute_book_appointment(
        arguments={
            "caller_phone": "9876543210",
            "doctor_id": doctor_id,
            "slot_id": slot_id,
        },
        tool_call_id="tc-book-blocked-2",
    )
    assert blocked_2["ok"] is False
    assert blocked_2["error_code"] == "PHONE_CONFIRMATION_REQUIRED"

    # 4. Agent speaks response WITHOUT repeating digits -> stays AWAITING_REPETITION.
    snap2 = await phone.handle_agent_utterance("Thanks, let me check slots for you.")
    assert snap2.verification_status == "AWAITING_REPETITION"

    # 5. Agent repeats full digits -> transitions backend to AWAITING_CALLER_CONFIRMATION.
    snap3 = await phone.handle_agent_utterance(
        "Just to confirm, your number is 9 8 7 6 5, 4 3 2 1 0, is that correct?"
    )
    assert snap3.verification_status == "AWAITING_CALLER_CONFIRMATION"
    assert snap3.phone_confirmed is False

    # 6. Caller rejects wrong number, then provides corrected number -> repeats -> confirms!
    snap_reject = await phone.handle_caller_utterance("No, wrong number")
    assert snap_reject.verification_status == "REJECTED"

    snap_resubmit = await phone.handle_caller_utterance("It is 9811122233")
    assert snap_resubmit.verification_status == "AWAITING_REPETITION"
    assert snap_resubmit.caller_phone_masked == "+91 ••••••2233"

    snap_repeat2 = await phone.handle_agent_utterance(
        "Got it, repeating 9 8 1 1 1 2 2 2 3 3, is that right?"
    )
    assert snap_repeat2.verification_status == "AWAITING_CALLER_CONFIRMATION"

    snap_confirm = await phone.handle_caller_utterance("Yes, that's correct")
    assert snap_confirm.verification_status == "VERIFIED"
    assert snap_confirm.phone_confirmed is True

    # 7. Passing mismatched phone number must still be blocked cleanly.
    blocked_mismatch = await executor.execute_book_appointment(
        arguments={
            "caller_phone": "9876543210",
            "doctor_id": doctor_id,
            "slot_id": slot_id,
        },
        tool_call_id="tc-book-mismatch",
    )
    assert blocked_mismatch["ok"] is False
    assert blocked_mismatch["error_code"] == "PHONE_CONFIRMATION_REQUIRED"

    # 8. Booking with verified phone succeeds deterministically against SQLite DB.
    booked = await executor.execute_book_appointment(
        arguments={
            "caller_phone": "9811122233",
            "doctor_id": doctor_id,
            "slot_id": slot_id,
            "patient_name": "Rohan Verma",
            "reason_for_visit": "Routine consultation",
        },
        tool_call_id="tc-book-ok",
    )
    assert booked["ok"] is True
    assert booked["status"] == "BOOKED"
    assert booked["idempotent_replay"] is False
    appt_id = booked["appointment"]["id"]
    confirmation_code = booked["appointment"]["confirmation_code"]
    assert booked["appointment"]["caller_phone_masked"] == "+91 ••••••2233"

    # 9. Re-running same logical booking reuses cached Idempotency-Key -> replays cleanly!
    replayed = await executor.execute_book_appointment(
        arguments={
            "caller_phone": "+919811122233",
            "doctor_id": doctor_id,
            "slot_id": slot_id,
            "patient_name": "Rohan Verma",
            "reason_for_visit": "Routine consultation",
        },
        tool_call_id="tc-book-replay",
    )
    assert replayed["ok"] is True
    assert replayed["idempotent_replay"] is True
    assert replayed["appointment"]["id"] == appt_id

    # 10. Cancel using confirmation code succeeds and releases slot cleanly.
    cancelled = await executor.execute_cancel_appointment(
        arguments={
            "caller_phone": "9811122233",
            "confirmation_code": confirmation_code,
            "cancellation_reason": "Schedule changed",
        },
        tool_call_id="tc-cancel-ok",
    )
    assert cancelled["ok"] is True
    assert cancelled["status"] == "CANCELLED"
    assert cancelled["cancelled_appointment"]["id"] == appt_id

    # 11. Inspect persisted backend call detail & confirm zero raw phone leaks in telemetry.
    http_client = real_api_backend["http_client"]
    assert isinstance(http_client, httpx.AsyncClient)
    detail_resp = await http_client.get(f"/api/v1/calls/{call.id}")
    assert detail_resp.status_code == 200
    detail_json = detail_resp.json()
    raw_dump = json.dumps(detail_json)
    assert "9811122233" not in raw_dump
    assert "9876543210" not in raw_dump
    assert detail_json["phone_confirmed"] is True
    assert len(detail_json["tool_executions"]) >= 5
    assert "EXECUTING_TOOL" in state_history
    # Keep imports exercised for sanity check cleanly without unused warnings.
    assert callable(list_doctors) and QueryService is not None


async def _setup_verified_f01_context(
    real_api_backend: dict[str, Any],
    *,
    phone_raw: str = "9876543210",
    slot_index_offset: int = 0,
) -> tuple[
    Any,
    httpx.AsyncClient,
    Any,
    str,
    PhoneVerificationCoordinator,
    AppointmentToolExecutor,
    str,
    str,
    str,
]:
    from sqlalchemy import select

    from medicall_api.db.models import Doctor, DoctorSlot, SlotStatus
    from medicall_voice.clients.backend_client import BackendApiClient
    from medicall_voice.config import VoiceWorkerSettings

    http_client: httpx.AsyncClient = real_api_backend["http_client"]
    api_app = real_api_backend["api_app"]
    api_settings = real_api_backend["api_settings"]
    client = BackendApiClient(
        VoiceWorkerSettings(
            app_env="test",
            backend_api_base_url=str(http_client.base_url),
            internal_service_token=api_settings.internal_service_token,
            allow_mock_providers=True,
        ),
        client=http_client,
    )
    session_factory = api_app.state.session_factory

    async with session_factory() as db:
        doctors = (await db.execute(select(Doctor).order_by(Doctor.full_name))).scalars().all()
        assert doctors
        doctor = doctors[0]
        slots = (
            (
                await db.execute(
                    select(DoctorSlot)
                    .where(
                        DoctorSlot.doctor_id == doctor.id, DoctorSlot.status == SlotStatus.AVAILABLE
                    )
                    .order_by(DoctorSlot.start_at_utc)
                )
            )
            .scalars()
            .all()
        )
        assert len(slots) >= slot_index_offset + 2
        slot_1 = slots[slot_index_offset]
        slot_2 = slots[slot_index_offset + 1]

    call = await client.create_call()
    phone = PhoneVerificationCoordinator(call_id=call.id, backend_client=client)
    await phone.handle_caller_utterance(f"My phone number is {phone_raw}")
    await phone.handle_agent_utterance(f"Let me repeat that: +91 {phone_raw}. Is that right?")
    await phone.handle_caller_utterance("Yes, that is correct")
    assert phone.is_confirmed

    executor = AppointmentToolExecutor(
        call_id=call.id,
        backend_client=client,
        phone_coordinator=phone,
    )
    return (
        client,
        http_client,
        session_factory,
        call.id,
        phone,
        executor,
        doctor.id,
        slot_1.id,
        slot_2.id,
    )


async def test_f01_book_cancel_rebook_same_slot_and_second_auto_cancel(
    real_api_backend: dict[str, Any],
) -> None:
    from sqlalchemy import select

    from medicall_api.db.models import Appointment, AppointmentStatus, DoctorSlot, SlotStatus

    (
        _,
        _,
        session_factory,
        _,
        _,
        executor,
        doctor_id,
        slot_id,
        _,
    ) = await _setup_verified_f01_context(real_api_backend)

    booked_1 = await executor.execute_book_appointment(
        arguments={
            "caller_phone": "+919876543210",
            "doctor_id": doctor_id,
            "slot_id": slot_id,
            "patient_name": "Aarav Sharma",
            "reason_for_visit": "Follow up",
        },
        tool_call_id="f01-book-1",
    )
    assert booked_1["ok"] is True
    assert booked_1["status"] == "BOOKED"
    assert booked_1["idempotent_replay"] is False
    appt_1_id = booked_1["appointment"]["id"]

    cancelled_1 = await executor.execute_cancel_appointment(
        arguments={"caller_phone": "+919876543210", "appointment_id": appt_1_id},
        tool_call_id="f01-cancel-1",
    )
    assert cancelled_1["ok"] is True
    assert cancelled_1["status"] == "CANCELLED"

    # Rebooking the exact same slot and arguments in the same call must create a fresh row.
    booked_2 = await executor.execute_book_appointment(
        arguments={
            "caller_phone": "+919876543210",
            "doctor_id": doctor_id,
            "slot_id": slot_id,
            "patient_name": "Aarav Sharma",
            "reason_for_visit": "Follow up",
        },
        tool_call_id="f01-book-2",
    )
    assert booked_2["ok"] is True
    assert booked_2["status"] == "BOOKED"
    assert booked_2["idempotent_replay"] is False
    appt_2_id = booked_2["appointment"]["id"]
    assert appt_2_id != appt_1_id
    assert (
        booked_2["appointment"]["confirmation_code"] != booked_1["appointment"]["confirmation_code"]
    )
    assert booked_2["appointment"]["status"] == "CONFIRMED"

    async with session_factory() as db:
        slot_row = await db.get(DoctorSlot, slot_id)
        assert slot_row is not None and slot_row.status == SlotStatus.BOOKED
        rows = (
            (
                await db.execute(
                    select(Appointment)
                    .where(Appointment.slot_id == slot_id)
                    .order_by(Appointment.created_at)
                )
            )
            .scalars()
            .all()
        )
        assert [(r.id, r.status) for r in rows] == [
            (appt_1_id, AppointmentStatus.CANCELLED.value),
            (appt_2_id, AppointmentStatus.CONFIRMED.value),
        ]

    # Empty-selector cancellation after rebooking must target the new appointment cleanly.
    cancelled_2 = await executor.execute_cancel_appointment(
        arguments={"caller_phone": "+919876543210"},
        tool_call_id="f01-cancel-2",
    )
    assert cancelled_2["ok"] is True
    assert cancelled_2["status"] == "CANCELLED"
    assert cancelled_2["cancelled_appointment"]["id"] == appt_2_id

    async with session_factory() as db:
        slot_row = await db.get(DoctorSlot, slot_id)
        assert slot_row is not None and slot_row.status == SlotStatus.AVAILABLE


async def test_f01_duplicate_retry_and_uncertain_timeout_recovery_preserve_idempotency(
    real_api_backend: dict[str, Any],
) -> None:
    from sqlalchemy import select

    from medicall_api.db.models import Appointment, Doctor, DoctorSlot, SlotStatus

    (
        client,
        _,
        session_factory,
        _,
        _,
        executor,
        doctor_id,
        slot_1_id,
        _,
    ) = await _setup_verified_f01_context(real_api_backend)

    async with session_factory() as db:
        doctors = (await db.execute(select(Doctor).order_by(Doctor.full_name))).scalars().all()
        assert len(doctors) >= 2
        doctor_2_id = doctors[1].id
        slot_2 = (
            (
                await db.execute(
                    select(DoctorSlot)
                    .where(
                        DoctorSlot.doctor_id == doctor_2_id,
                        DoctorSlot.status == SlotStatus.AVAILABLE,
                    )
                    .order_by(DoctorSlot.start_at_utc)
                )
            )
            .scalars()
            .first()
        )
        assert slot_2 is not None
        slot_2_id = slot_2.id

    first = await executor.execute_book_appointment(
        arguments={
            "caller_phone": "+919876543210",
            "doctor_id": doctor_id,
            "slot_id": slot_1_id,
            "patient_name": "Meera Iyer",
            "reason_for_visit": "Routine check",
        },
        tool_call_id="f01-retry-1",
    )
    assert first["ok"] is True and first["idempotent_replay"] is False

    retry = await executor.execute_book_appointment(
        arguments={
            "caller_phone": "+919876543210",
            "doctor_id": doctor_id,
            "slot_id": slot_1_id,
            "patient_name": "Meera Iyer",
            "reason_for_visit": "Routine check",
        },
        tool_call_id="f01-retry-2",
    )
    assert retry["ok"] is True
    assert retry["status"] == "BOOKED"
    assert retry["idempotent_replay"] is True
    assert retry["appointment"]["id"] == first["appointment"]["id"]

    # Uncertain timeout followed by retry recovers the committed booking cleanly.
    original_book = client.book_appointment
    injected_once = False

    async def timeout_after_commit(**kwargs: Any) -> dict[str, Any]:
        nonlocal injected_once
        await original_book(**kwargs)
        if not injected_once:
            injected_once = True
            raise TimeoutError("simulated timeout after server commit")
        return await original_book(**kwargs)

    client.book_appointment = timeout_after_commit  # type: ignore[method-assign]
    try:
        uncertain = await executor.execute_book_appointment(
            arguments={
                "caller_phone": "+919876543210",
                "doctor_id": doctor_2_id,
                "slot_id": slot_2_id,
                "patient_name": "Rohan Verma",
                "reason_for_visit": "Timeout recovery",
            },
            tool_call_id="f01-timeout-1",
        )
        assert uncertain["ok"] is False
        assert uncertain["error_code"] == "UNCERTAIN_BOOKING_OUTCOME"
    finally:
        client.book_appointment = original_book  # type: ignore[method-assign]

    recovered = await executor.execute_book_appointment(
        arguments={
            "caller_phone": "+919876543210",
            "doctor_id": doctor_2_id,
            "slot_id": slot_2_id,
            "patient_name": "Rohan Verma",
            "reason_for_visit": "Timeout recovery",
        },
        tool_call_id="f01-timeout-2",
    )
    assert recovered["ok"] is True
    assert recovered["status"] == "BOOKED"
    assert recovered["idempotent_replay"] is True

    async with session_factory() as db:
        rows = (
            (await db.execute(select(Appointment).where(Appointment.slot_id == slot_2_id)))
            .scalars()
            .all()
        )
        assert len(rows) == 1
        assert rows[0].id == recovered["appointment"]["id"]


async def test_f01_external_cancel_forces_fresh_rebooking_instead_of_stale_replay(
    real_api_backend: dict[str, Any],
) -> None:
    from sqlalchemy import select

    from medicall_api.db.models import Appointment, AppointmentStatus, DoctorSlot, SlotStatus

    (
        _,
        http_client,
        session_factory,
        call_id,
        _,
        executor,
        doctor_id,
        slot_id,
        _,
    ) = await _setup_verified_f01_context(real_api_backend)

    booked_1 = await executor.execute_book_appointment(
        arguments={
            "caller_phone": "+919876543210",
            "doctor_id": doctor_id,
            "slot_id": slot_id,
            "patient_name": "Kiran Rao",
            "reason_for_visit": "Skin rash",
        },
        tool_call_id="f01-ext-1",
    )
    assert booked_1["ok"] is True
    appt_1_id = booked_1["appointment"]["id"]

    # Cancel externally through the backend API, bypassing AppointmentToolExecutor.
    ext_resp = await http_client.post(
        "/api/v1/tools/cancel-appointment",
        headers={"Idempotency-Key": f"external-cancel-{appt_1_id}"},
        json={
            "caller_phone": "+919876543210",
            "call_session_id": call_id,
            "appointment_id": appt_1_id,
            "cancellation_reason": "Cancelled outside voice worker",
        },
    )
    assert ext_resp.status_code == 200

    rebooked = await executor.execute_book_appointment(
        arguments={
            "caller_phone": "+919876543210",
            "doctor_id": doctor_id,
            "slot_id": slot_id,
            "patient_name": "Kiran Rao",
            "reason_for_visit": "Skin rash",
        },
        tool_call_id="f01-ext-2",
    )
    assert rebooked["ok"] is True
    assert rebooked["status"] == "BOOKED"
    assert rebooked["idempotent_replay"] is False
    assert rebooked["appointment"]["id"] != appt_1_id
    assert rebooked["appointment"]["status"] == "CONFIRMED"

    async with session_factory() as db:
        slot_row = await db.get(DoctorSlot, slot_id)
        assert slot_row is not None and slot_row.status == SlotStatus.BOOKED
        rows = (
            (
                await db.execute(
                    select(Appointment)
                    .where(Appointment.slot_id == slot_id)
                    .order_by(Appointment.created_at)
                )
            )
            .scalars()
            .all()
        )
        assert [(r.id, r.status) for r in rows] == [
            (appt_1_id, AppointmentStatus.CANCELLED.value),
            (rebooked["appointment"]["id"], AppointmentStatus.CONFIRMED.value),
        ]


async def test_f01_distinct_payloads_and_distinct_slots_never_collide(
    real_api_backend: dict[str, Any],
) -> None:
    from sqlalchemy import select

    from medicall_api.db.models import Doctor, DoctorSlot, SlotStatus

    (
        _,
        _,
        session_factory,
        _,
        _,
        executor,
        doctor_id,
        slot_1_id,
        _,
    ) = await _setup_verified_f01_context(real_api_backend)

    async with session_factory() as db:
        doctors = (await db.execute(select(Doctor).order_by(Doctor.full_name))).scalars().all()
        assert len(doctors) >= 2
        doctor_2_id = doctors[1].id
        slot_2 = (
            (
                await db.execute(
                    select(DoctorSlot)
                    .where(
                        DoctorSlot.doctor_id == doctor_2_id,
                        DoctorSlot.status == SlotStatus.AVAILABLE,
                    )
                    .order_by(DoctorSlot.start_at_utc)
                )
            )
            .scalars()
            .first()
        )
        assert slot_2 is not None
        slot_2_id = slot_2.id

    booked_a = await executor.execute_book_appointment(
        arguments={
            "caller_phone": "+919876543210",
            "doctor_id": doctor_id,
            "slot_id": slot_1_id,
            "patient_name": "Aarav Sharma",
            "reason_for_visit": "Initial checkup",
        },
        tool_call_id="f01-payload-a",
    )
    assert booked_a["ok"] is True

    cancelled_a = await executor.execute_cancel_appointment(
        arguments={
            "caller_phone": "+919876543210",
            "appointment_id": booked_a["appointment"]["id"],
        },
        tool_call_id="f01-payload-cancel",
    )
    assert cancelled_a["ok"] is True

    # Different patient_name and reason_for_visit on the same slot must never raise 409 conflict.
    booked_b = await executor.execute_book_appointment(
        arguments={
            "caller_phone": "+919876543210",
            "doctor_id": doctor_id,
            "slot_id": slot_1_id,
            "patient_name": "Priya Nair",
            "reason_for_visit": "Pediatric allergy",
        },
        tool_call_id="f01-payload-b",
    )
    assert booked_b["ok"] is True
    assert booked_b["appointment"]["patient_name"] == "Priya Nair"

    # Booking a second distinct doctor/slot creates an independent confirmed appointment.
    booked_slot_2 = await executor.execute_book_appointment(
        arguments={
            "caller_phone": "+919876543210",
            "doctor_id": doctor_2_id,
            "slot_id": slot_2_id,
            "patient_name": "Aarav Sharma",
            "reason_for_visit": "Follow up",
        },
        tool_call_id="f01-slot-2",
    )
    assert booked_slot_2["ok"] is True
    assert booked_slot_2["appointment"]["slot_id"] == slot_2_id
    assert booked_slot_2["appointment"]["id"] != booked_b["appointment"]["id"]


async def test_f01_concurrent_same_slot_booking_attempts_enforce_single_winner(
    real_api_backend: dict[str, Any],
) -> None:
    import asyncio

    from sqlalchemy import select

    from medicall_api.db.models import (
        Appointment,
        AppointmentStatus,
        Doctor,
        DoctorSlot,
        SlotStatus,
    )

    (
        client,
        _,
        session_factory,
        _,
        _,
        executor_1,
        doctor_id,
        slot_1_id,
        _,
    ) = await _setup_verified_f01_context(real_api_backend, phone_raw="9876543210")

    async with session_factory() as db:
        doctors = (await db.execute(select(Doctor).order_by(Doctor.full_name))).scalars().all()
        assert len(doctors) >= 2
        doctor_2_id = doctors[1].id
        slot_2 = (
            (
                await db.execute(
                    select(DoctorSlot)
                    .where(
                        DoctorSlot.doctor_id == doctor_2_id,
                        DoctorSlot.status == SlotStatus.AVAILABLE,
                    )
                    .order_by(DoctorSlot.start_at_utc)
                )
            )
            .scalars()
            .first()
        )
        assert slot_2 is not None
        slot_2_id = slot_2.id

    call_2 = await client.create_call()
    phone_2 = PhoneVerificationCoordinator(call_id=call_2.id, backend_client=client)
    await phone_2.handle_caller_utterance("My phone number is 9811122233")
    await phone_2.handle_agent_utterance("Repeating +91 9811122233, confirm?")
    await phone_2.handle_caller_utterance("Yes confirmed")
    executor_2 = AppointmentToolExecutor(
        call_id=call_2.id,
        backend_client=client,
        phone_coordinator=phone_2,
    )

    res_a, res_b = await asyncio.gather(
        executor_1.execute_book_appointment(
            arguments={
                "caller_phone": "+919876543210",
                "doctor_id": doctor_id,
                "slot_id": slot_1_id,
                "patient_name": "Caller One",
                "reason_for_visit": "Consult",
            },
            tool_call_id="f01-race-a",
        ),
        executor_2.execute_book_appointment(
            arguments={
                "caller_phone": "+919811122233",
                "doctor_id": doctor_id,
                "slot_id": slot_1_id,
                "patient_name": "Caller Two",
                "reason_for_visit": "Consult",
            },
            tool_call_id="f01-race-b",
        ),
    )
    successes = [r for r in (res_a, res_b) if r["ok"]]
    failures = [r for r in (res_a, res_b) if not r["ok"]]
    assert len(successes) == 1
    assert len(failures) == 1
    assert failures[0]["error_code"] == "SLOT_ALREADY_BOOKED"

    # Overlapping identical retry within one executor converges cleanly on one confirmed row.
    idem_a, idem_b = await asyncio.gather(
        executor_1.execute_book_appointment(
            arguments={
                "caller_phone": "+919876543210",
                "doctor_id": doctor_2_id,
                "slot_id": slot_2_id,
                "patient_name": "Same Retry",
                "reason_for_visit": "Consult",
            },
            tool_call_id="f01-dup-a",
        ),
        executor_1.execute_book_appointment(
            arguments={
                "caller_phone": "+919876543210",
                "doctor_id": doctor_2_id,
                "slot_id": slot_2_id,
                "patient_name": "Same Retry",
                "reason_for_visit": "Consult",
            },
            tool_call_id="f01-dup-b",
        ),
    )
    assert idem_a["ok"] is True and idem_b["ok"] is True
    assert idem_a["appointment"]["id"] == idem_b["appointment"]["id"]

    async with session_factory() as db:
        for slot_check in (slot_1_id, slot_2_id):
            slot_row = await db.get(DoctorSlot, slot_check)
            assert slot_row is not None and slot_row.status == SlotStatus.BOOKED
            rows = (
                (
                    await db.execute(
                        select(Appointment).where(
                            Appointment.slot_id == slot_check,
                            Appointment.status == AppointmentStatus.CONFIRMED.value,
                        )
                    )
                )
                .scalars()
                .all()
            )
            assert len(rows) == 1
