"""Milestone 4: Comprehensive Voice Assistant Conversation Acceptance Test Suite.

Automated acceptance tests covering Scenarios A through J, the WebRTC browser client endpoint,
and latency/telemetry observability:
- Scenario A: Doctor availability inquiry (check_doctor_availability)
- Scenario B: Doctor-specific available slots retrieval
- Scenario C: Spoken phone extraction, repetition in full, and explicit spoken confirmation
- Scenario D: Unclear/incomplete phone input requesting clarification without deadlock
- Scenario E: Appointment booking committed in DB only after full verification
- Scenario F: Appointment cancellation releasing slot back to AVAILABLE
- Scenario G: Interruption barge-in during bot speech preserving context and state
- Scenario H: Disconnect/timeout session cleanup without hanging or leaks
- Scenario I: Booking rejection (403 PHONE_CONFIRMATION_REQUIRED) without phone confirmation
- Scenario J: Slot conflict rejection (409 SLOT_ALREADY_BOOKED) propagating alternative_slots
- Web Client: GET /client serves browser WebRTC client interface
- Observability: Monotonic latency tracking (STT, LLM, TTS, E2E, Tool duration)
"""

from __future__ import annotations

import time
from typing import Any

import httpx
import pytest
from pipecat.frames.frames import (
    BotStartedSpeakingFrame,
    InterruptionFrame,
)
from pipecat.observers.base_observer import FramePushed
from pipecat.processors.frame_processor import FrameDirection, FrameProcessor
from sqlalchemy import select
from sqlalchemy.ext.asyncio import async_sessionmaker

from medicall_api.db.models import (
    Appointment,
    AppointmentStatus,
    DoctorSlot,
    SlotStatus,
)
from medicall_voice.clients.backend_client import BackendApiClient
from medicall_voice.config import VoiceWorkerSettings
from medicall_voice.main import create_voice_app
from medicall_voice.phone.coordinator import PhoneVerificationCoordinator
from medicall_voice.pipeline.observers import AgentStateObserver, LatencySummary
from medicall_voice.pipeline.session_manager import CallSessionRunner
from medicall_voice.tools.handlers import AppointmentToolExecutor


class _PassThroughProcessor(FrameProcessor):
    async def process_frame(self, frame: Any, direction: Any) -> None:
        await self.push_frame(frame, direction)


async def _push_frame(obs: AgentStateObserver, frame: Any) -> Any:
    return await obs.on_push_frame(
        FramePushed(
            frame=frame,
            source=None,
            destination=None,
            direction=FrameDirection.DOWNSTREAM,
            timestamp=time.monotonic(),
        )
    )


async def _confirm_phone(
    backend_client: BackendApiClient,
    call_id: str,
    number: str = "9876543210",
) -> PhoneVerificationCoordinator:
    phone = PhoneVerificationCoordinator(call_id=call_id, backend_client=backend_client)
    await phone.handle_caller_utterance(f"My phone is {number}")
    spaced = " ".join(list(number[-10:]))
    await phone.handle_agent_utterance(f"Repeating {spaced}, is that correct?")
    await phone.handle_caller_utterance("Yes that is correct")
    assert phone.is_confirmed
    return phone


# ==============================================================================
# Scenario A: Doctor availability inquiry
# ==============================================================================


@pytest.mark.asyncio
async def test_scenario_a_doctor_availability_inquiry(
    configured_voice_settings: VoiceWorkerSettings,
    real_backend_client: BackendApiClient,
    real_api_backend: dict[str, Any],
) -> None:
    """Scenario A: Inquire specialty availability; returns matched doctors & slots."""
    call = await real_backend_client.create_call()
    phone = PhoneVerificationCoordinator(call_id=call.id, backend_client=real_backend_client)
    executor = AppointmentToolExecutor(
        call_id=call.id,
        backend_client=real_backend_client,
        phone_coordinator=phone,
        tool_timeout_secs=5.0,
    )

    result = await executor.execute_check_doctor_availability(
        arguments={"specialty": "Cardiology"},
        tool_call_id="call-scen-a-1",
    )

    assert result["ok"] is True
    assert result["status"] in {"AVAILABLE", "NO_SLOTS"}
    assert len(result["matched_doctors"]) >= 1
    doc_names = [d["full_name"] for d in result["matched_doctors"]]
    assert "Dr. Aarav Sharma" in doc_names
    assert len(result["available_slots"]) >= 1


# ==============================================================================
# Scenario B: Doctor-specific available slots retrieval
# ==============================================================================


@pytest.mark.asyncio
async def test_scenario_b_doctor_specific_available_slots(
    configured_voice_settings: VoiceWorkerSettings,
    real_backend_client: BackendApiClient,
    real_api_backend: dict[str, Any],
) -> None:
    """Scenario B: Inquire slots for a specific doctor; tool returns exact slot IDs & UTC times."""
    call = await real_backend_client.create_call()
    phone = PhoneVerificationCoordinator(call_id=call.id, backend_client=real_backend_client)
    executor = AppointmentToolExecutor(
        call_id=call.id,
        backend_client=real_backend_client,
        phone_coordinator=phone,
        tool_timeout_secs=5.0,
    )

    result = await executor.execute_check_doctor_availability(
        arguments={"doctor_name": "Dr. Aarav Sharma"},
        tool_call_id="call-scen-b-1",
    )

    assert result["ok"] is True
    assert len(result["available_slots"]) >= 1
    first_slot = result["available_slots"][0]
    assert "slot_id" in first_slot
    assert "start_at_utc" in first_slot
    assert first_slot["doctor_name"] == "Dr. Aarav Sharma"


# ==============================================================================
# Scenario C: Spoken phone extraction, repetition back, and explicit confirmation
# ==============================================================================


@pytest.mark.asyncio
async def test_scenario_c_spoken_phone_extraction_repetition_confirmation(
    configured_voice_settings: VoiceWorkerSettings,
    real_backend_client: BackendApiClient,
    real_api_backend: dict[str, Any],
) -> None:
    """Scenario C: Spoken phone number extracted, repeated with digit spacing, and confirmed."""
    call = await real_backend_client.create_call()
    phone = PhoneVerificationCoordinator(call_id=call.id, backend_client=real_backend_client)

    # 1. Caller speaks 10-digit number
    snap1 = await phone.handle_caller_utterance(
        "my mobile number is nine eight seven six five four three two one zero"
    )
    assert snap1.verification_status == "AWAITING_REPETITION"
    assert phone.caller_phone_masked == "+91 ••••••3210"
    assert not phone.is_confirmed

    # 2. Assistant repeats back the exact number with spacing
    snap2 = await phone.handle_agent_utterance("I have 9 8 7 6 5 4 3 2 1 0. Is that correct?")
    assert snap2.verification_status == "AWAITING_CALLER_CONFIRMATION"

    # 3. Caller provides explicit confirmation
    snap3 = await phone.handle_caller_utterance("Yes, that is correct!")
    assert snap3.verification_status == "VERIFIED"
    assert phone.is_confirmed
    assert phone.verified_phone_e164 == "+919876543210"

    # Backend session reflects confirmed status
    api_client = real_api_backend["http_client"]
    assert isinstance(api_client, httpx.AsyncClient)
    call_info = (await api_client.get(f"/api/v1/calls/{call.id}")).json()
    assert call_info["phone_verification_status"] == "VERIFIED"
    assert call_info["phone_confirmed"] is True


# ==============================================================================
# Scenario D: Unclear/incomplete phone input requesting clarification without deadlock
# ==============================================================================


@pytest.mark.asyncio
async def test_scenario_d_unclear_incomplete_phone_clarification_no_deadlock(
    configured_voice_settings: VoiceWorkerSettings,
    real_backend_client: BackendApiClient,
    real_api_backend: dict[str, Any],
) -> None:
    """Scenario D: Incomplete digits do not cause deadlock or state corruption."""
    call = await real_backend_client.create_call()
    phone = PhoneVerificationCoordinator(call_id=call.id, backend_client=real_backend_client)

    # Incomplete phone number (only 4 digits)
    snap1 = await phone.handle_caller_utterance("my phone number is 9 8 7 6")
    assert not phone.is_confirmed
    assert snap1.verification_status in {"NOT_PROVIDED", "REJECTED"}

    # Irrelevant/unclear utterance
    await phone.handle_caller_utterance("uh what was the question again?")
    assert not phone.is_confirmed

    # Now caller provides full number
    snap3 = await phone.handle_caller_utterance("sorry, it is 9876543210")
    assert snap3.verification_status == "AWAITING_REPETITION"

    # Repeat & confirm
    await phone.handle_agent_utterance("Repeating 9 8 7 6 5 4 3 2 1 0, is that right?")
    await phone.handle_caller_utterance("Yes")
    assert phone.is_confirmed
    assert phone.verified_phone_e164 == "+919876543210"


# ==============================================================================
# Scenario E: Appointment booking committed in DB only after full verification
# ==============================================================================


@pytest.mark.asyncio
async def test_scenario_e_booking_committed_in_db_after_verification(
    configured_voice_settings: VoiceWorkerSettings,
    real_backend_client: BackendApiClient,
    real_api_backend: dict[str, Any],
) -> None:
    """Scenario E: Confirmed phone gate unlocks DB mutation; appointment & slot committed."""
    call = await real_backend_client.create_call()
    phone = await _confirm_phone(real_backend_client, call.id, "9876543210")

    executor = AppointmentToolExecutor(
        call_id=call.id,
        backend_client=real_backend_client,
        phone_coordinator=phone,
        tool_timeout_secs=5.0,
    )

    avail = await executor.execute_check_doctor_availability(
        arguments={"doctor_name": "Dr. Aarav Sharma"},
        tool_call_id="call-scen-e-avail",
    )
    assert len(avail["available_slots"]) >= 1
    slot = avail["available_slots"][0]
    doctor_id = slot["doctor_id"]
    slot_id = slot["slot_id"]

    book_res = await executor.execute_book_appointment(
        arguments={
            "doctor_id": doctor_id,
            "slot_id": slot_id,
            "caller_phone": "+919876543210",
            "patient_name": "Ananya Verma",
            "reason_for_visit": "Preventive heart checkup",
        },
        tool_call_id="call-scen-e-book",
    )

    assert book_res["ok"] is True
    assert book_res["status"] == "BOOKED"
    assert "confirmation_code" in book_res["appointment"]
    appt_id = book_res["appointment"]["id"]

    # Direct database verification
    session_factory = real_api_backend["session_factory"]
    assert isinstance(session_factory, async_sessionmaker)
    async with session_factory() as session:
        appt_db = await session.get(Appointment, appt_id)
        assert appt_db is not None
        assert appt_db.status == AppointmentStatus.CONFIRMED
        assert appt_db.patient_name == "Ananya Verma"
        assert appt_db.caller_phone_e164 == "+919876543210"

        slot_db = await session.get(DoctorSlot, slot_id)
        assert slot_db is not None
        assert slot_db.status == SlotStatus.BOOKED


# ==============================================================================
# Scenario F: Appointment cancellation releasing slot back to AVAILABLE
# ==============================================================================


@pytest.mark.asyncio
async def test_scenario_f_cancellation_releases_slot_to_available(
    configured_voice_settings: VoiceWorkerSettings,
    real_backend_client: BackendApiClient,
    real_api_backend: dict[str, Any],
) -> None:
    """Scenario F: Cancel appointment transitions appt to CANCELLED and frees slot to AVAILABLE."""
    call = await real_backend_client.create_call()
    phone = await _confirm_phone(real_backend_client, call.id, "9876543210")

    executor = AppointmentToolExecutor(
        call_id=call.id,
        backend_client=real_backend_client,
        phone_coordinator=phone,
        tool_timeout_secs=5.0,
    )

    avail = await executor.execute_check_doctor_availability(
        arguments={"doctor_name": "Dr. Priya Nair"},
        tool_call_id="call-scen-f-avail",
    )
    slot = avail["available_slots"][0]
    doctor_id = slot["doctor_id"]
    slot_id = slot["slot_id"]

    # 1. Book appointment
    book_res = await executor.execute_book_appointment(
        arguments={
            "doctor_id": doctor_id,
            "slot_id": slot_id,
            "caller_phone": "+919876543210",
            "patient_name": "Kabir Mehta",
            "reason_for_visit": "Skin rash consult",
        },
        tool_call_id="call-scen-f-book",
    )
    assert book_res["ok"] is True
    appt_id = book_res["appointment"]["id"]

    # 2. Cancel appointment
    cancel_res = await executor.execute_cancel_appointment(
        arguments={
            "appointment_id": appt_id,
            "caller_phone": "+919876543210",
            "cancellation_reason": "Travel conflict",
        },
        tool_call_id="call-scen-f-cancel",
    )
    assert cancel_res["ok"] is True
    assert cancel_res["status"] == "CANCELLED"

    # 3. Verify in DB: Appointment is CANCELLED and DoctorSlot is back to AVAILABLE
    session_factory = real_api_backend["session_factory"]
    assert isinstance(session_factory, async_sessionmaker)
    async with session_factory() as session:
        appt_db = await session.get(Appointment, appt_id)
        assert appt_db is not None
        assert appt_db.status == AppointmentStatus.CANCELLED

        slot_db = await session.get(DoctorSlot, slot_id)
        assert slot_db is not None
        assert slot_db.status == SlotStatus.AVAILABLE


# ==============================================================================
# Scenario G: Interruption barge-in during bot speech
# ==============================================================================


@pytest.mark.asyncio
async def test_scenario_g_interruption_barge_in_during_bot_speech(
    configured_voice_settings: VoiceWorkerSettings,
    real_backend_client: BackendApiClient,
    real_api_backend: dict[str, Any],
) -> None:
    """Scenario G: Interruption marks state LISTENING and preserves verified state."""
    call = await real_backend_client.create_call()
    phone = await _confirm_phone(real_backend_client, call.id, "9876543210")

    obs = AgentStateObserver(
        call_id=call.id,
        backend_client=real_backend_client,
        phone_coordinator=phone,
    )

    # Bot begins speaking
    await _push_frame(obs, BotStartedSpeakingFrame())
    assert obs.agent_state == "SPEAKING"
    assert obs._agent_currently_speaking is True

    # User barges in (interruption frame pushed)
    await _push_frame(obs, InterruptionFrame())
    assert obs.agent_state == "LISTENING"
    assert obs._agent_currently_speaking is False

    # Interruption does NOT invalidate verified phone status
    assert phone.is_confirmed is True
    assert phone.verified_phone_e164 == "+919876543210"


# ==============================================================================
# Scenario H: Disconnect/timeout session cleanup without hanging
# ==============================================================================


@pytest.mark.asyncio
async def test_scenario_h_disconnect_session_cleanup_without_hanging(
    configured_voice_settings: VoiceWorkerSettings,
    real_backend_client: BackendApiClient,
    real_api_backend: dict[str, Any],
) -> None:
    """Scenario H: Session runner shutdown cleanly terminates pipeline worker without hanging."""
    call = await real_backend_client.create_call()
    phone = PhoneVerificationCoordinator(call_id=call.id, backend_client=real_backend_client)
    obs = AgentStateObserver(
        call_id=call.id,
        backend_client=real_backend_client,
        phone_coordinator=phone,
    )

    class _DummyTask:
        def __init__(self) -> None:
            self.cancelled = False

        def add_event_handler(self, name: str, handler: Any) -> None:
            pass

        async def cancel(self) -> None:
            self.cancelled = True

    finished_called = False

    def on_finished(_id: str) -> None:
        nonlocal finished_called
        finished_called = True

    dummy_task = _DummyTask()
    bundle = type(
        "Bundle",
        (),
        {
            "transport": type("Transport", (), {"add_event_handler": lambda *a: None})(),
            "task": dummy_task,
            "user_aggregator": type("Agg", (), {"add_event_handler": lambda *a: None})(),
            "observer": obs,
            "phone_coordinator": phone,
        },
    )()

    runner = CallSessionRunner(
        call_id=call.id,
        pc_id="test-pc-cleanup",
        bundle=bundle,  # type: ignore[arg-type]
        settings=configured_voice_settings,
        backend_client=real_backend_client,
        on_finished=on_finished,
    )

    start_time = time.monotonic()
    await runner.shutdown(terminal_status="DISCONNECTED", reason="caller_hangup")
    elapsed = time.monotonic() - start_time

    assert elapsed < 2.0
    assert dummy_task.cancelled is True
    assert finished_called is True
    assert runner._terminal_status == "DISCONNECTED"


# ==============================================================================
# Scenario I: Booking rejection (403 PHONE_CONFIRMATION_REQUIRED)
# ==============================================================================


@pytest.mark.asyncio
async def test_scenario_i_unconfirmed_booking_rejected(
    configured_voice_settings: VoiceWorkerSettings,
    real_backend_client: BackendApiClient,
    real_api_backend: dict[str, Any],
) -> None:
    """Scenario I: Booking rejected when phone has not been confirmed; no DB mutation."""
    call = await real_backend_client.create_call()
    # Phone coordinator is unconfirmed
    phone = PhoneVerificationCoordinator(call_id=call.id, backend_client=real_backend_client)
    assert not phone.is_confirmed

    executor = AppointmentToolExecutor(
        call_id=call.id,
        backend_client=real_backend_client,
        phone_coordinator=phone,
        tool_timeout_secs=5.0,
    )

    avail = await executor.execute_check_doctor_availability(
        arguments={"doctor_name": "Dr. Rohan Deshmukh"},
        tool_call_id="call-scen-i-avail",
    )
    slot = avail["available_slots"][0]

    # Attempt to book without confirming phone
    result = await executor.execute_book_appointment(
        arguments={
            "doctor_id": slot["doctor_id"],
            "slot_id": slot["slot_id"],
            "caller_phone": "+919876543210",
            "patient_name": "Unconfirmed Patient",
        },
        tool_call_id="call-scen-i-book",
    )

    assert result["ok"] is False
    assert result["error_code"] == "PHONE_CONFIRMATION_REQUIRED"

    # Direct DB verification: no appointment created and slot remains AVAILABLE
    session_factory = real_api_backend["session_factory"]
    assert isinstance(session_factory, async_sessionmaker)
    async with session_factory() as session:
        slot_db = await session.get(DoctorSlot, slot["slot_id"])
        assert slot_db is not None
        assert slot_db.status == SlotStatus.AVAILABLE

        stmt = select(Appointment).where(Appointment.slot_id == slot["slot_id"])
        appts = (await session.execute(stmt)).scalars().all()
        assert len(appts) == 0


# ==============================================================================
# Scenario J: Slot conflict rejection (409 SLOT_ALREADY_BOOKED)
# ==============================================================================


@pytest.mark.asyncio
async def test_scenario_j_slot_conflict_rejection_propagating_alternatives(
    configured_voice_settings: VoiceWorkerSettings,
    real_backend_client: BackendApiClient,
    real_api_backend: dict[str, Any],
) -> None:
    """Scenario J: Second booking on same slot returns 409 and propagates alternative_slots."""
    call_a = await real_backend_client.create_call()
    phone_a = await _confirm_phone(real_backend_client, call_a.id, "9876543210")
    executor_a = AppointmentToolExecutor(
        call_id=call_a.id,
        backend_client=real_backend_client,
        phone_coordinator=phone_a,
        tool_timeout_secs=5.0,
    )

    avail = await executor_a.execute_check_doctor_availability(
        arguments={"doctor_name": "Dr. Meera Iyer"},
        tool_call_id="call-scen-j-avail",
    )
    assert len(avail["available_slots"]) >= 2
    target_slot = avail["available_slots"][0]
    doctor_id = target_slot["doctor_id"]
    slot_id = target_slot["slot_id"]

    # 1. Caller A books target_slot
    book_a = await executor_a.execute_book_appointment(
        arguments={
            "doctor_id": doctor_id,
            "slot_id": slot_id,
            "caller_phone": "+919876543210",
            "patient_name": "Caller A Child",
        },
        tool_call_id="call-scen-j-book-a",
    )
    assert book_a["ok"] is True

    # 2. Caller B attempts to book the same target_slot
    call_b = await real_backend_client.create_call()
    phone_b = await _confirm_phone(real_backend_client, call_b.id, "9123456789")
    executor_b = AppointmentToolExecutor(
        call_id=call_b.id,
        backend_client=real_backend_client,
        phone_coordinator=phone_b,
        tool_timeout_secs=5.0,
    )

    book_b = await executor_b.execute_book_appointment(
        arguments={
            "doctor_id": doctor_id,
            "slot_id": slot_id,
            "caller_phone": "+919123456789",
            "patient_name": "Caller B Child",
        },
        tool_call_id="call-scen-j-book-b",
    )

    assert book_b["ok"] is False
    assert book_b["error_code"] == "SLOT_ALREADY_BOOKED"
    assert "alternative_slots" in book_b
    assert len(book_b["alternative_slots"]) >= 1


# ==============================================================================
# Web Client Endpoint & Observability
# ==============================================================================


@pytest.mark.asyncio
async def test_web_client_served_at_client_endpoint(
    configured_voice_settings: VoiceWorkerSettings,
    real_backend_client: BackendApiClient,
) -> None:
    """Verify GET /client serves the browser WebRTC test client with 200 OK."""
    app = create_voice_app(configured_voice_settings, backend_client=real_backend_client)
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app),
        base_url="http://voice.test",
    ) as client:
        resp = await client.get("/client")
        assert resp.status_code == 200
        assert "text/html" in resp.headers.get("content-type", "")
        body = resp.text
        assert "MediCall AI — Browser Voice Assistant" in body
        assert 'id="remoteAudio"' in body
        assert 'id="visualizer"' in body
        assert 'id="btnStart"' in body
        assert 'id="btnEnd"' in body
        assert "/webrtc/offer" in body


def test_observability_latency_summary_and_metrics() -> None:
    """Verify LatencySummary computes proper averages and handles empty lists cleanly."""
    empty_summary = LatencySummary()
    assert empty_summary.avg_stt_ttfb_ms is None
    assert empty_summary.avg_llm_ttfb_ms is None
    assert empty_summary.avg_tts_ttfb_ms is None
    assert empty_summary.avg_e2e_turn_ms is None

    populated = LatencySummary(
        stt_final_samples_ms=[120.0, 140.0],
        llm_ttfb_samples_ms=[250.0, 350.0],
        tts_ttfb_samples_ms=[80.0, 100.0],
        e2e_turn_samples_ms=[450.0, 590.0],
    )
    assert populated.avg_stt_ttfb_ms == 130.0
    assert populated.avg_llm_ttfb_ms == 300.0
    assert populated.avg_tts_ttfb_ms == 90.0
    assert populated.avg_e2e_turn_ms == 520.0
