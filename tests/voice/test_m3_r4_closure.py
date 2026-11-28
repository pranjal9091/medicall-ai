"""Milestone 3 Remediation Round 4 comprehensive regression test suite.

Covers:
- F-06: Real WebRTC loopback with in-process aiortc, ICE, DTLS, bidirectional audio, lifecycle.
- F-07: Interruption accounting (polite turns vs barge-in) and phone repetition state.
- F-09: WebRTC route validation (malformed SDP/ICE, unsupported restart) & disconnect watchdog.
- F-10: Cancellation uncertain recovery, non-commit controlled failure, and utterance queue.
- F-11: Internal session authentication (/sessions 503/401/200) and alternative slots propagation.
"""

from __future__ import annotations

import asyncio
import time
from typing import Any

import av
import httpx
import numpy as np
import pytest
from aiortc import RTCPeerConnection, RTCSessionDescription
from aiortc.mediastreams import AudioStreamTrack
from pipecat.frames.frames import (
    BotStartedSpeakingFrame,
    BotStoppedSpeakingFrame,
    InterruptionFrame,
    TTSSpeakFrame,
    TTSStartedFrame,
)
from pipecat.observers.base_observer import FramePushed
from pipecat.processors.frame_processor import FrameDirection, FrameProcessor
from sqlalchemy import select

from medicall_api.db.models import Appointment, AppointmentStatus, Doctor, DoctorSlot, SlotStatus
from medicall_voice.clients.backend_client import BackendApiClient
from medicall_voice.config import VoiceWorkerSettings
from medicall_voice.errors import BackendTimeoutError, UncertainToolOutcomeError
from medicall_voice.main import create_voice_app
from medicall_voice.phone.coordinator import PhoneVerificationCoordinator
from medicall_voice.pipeline import builder as pipeline_builder
from medicall_voice.pipeline.observers import AgentStateObserver
from medicall_voice.pipeline.session_manager import CallSessionRunner
from medicall_voice.tools.handlers import AppointmentToolExecutor


class _PassThroughProcessor(FrameProcessor):
    async def process_frame(self, frame: Any, direction: Any) -> None:
        await self.push_frame(frame, direction)


async def _push(obs: AgentStateObserver, frame: Any) -> Any:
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


class SineAudioTrack(AudioStreamTrack):
    """Produces genuine 48kHz audio PCM frames for in-process WebRTC loopback."""

    def __init__(self, sample_rate: int = 48000, frequency: float = 440.0) -> None:
        super().__init__()
        self.sample_rate = sample_rate
        self.frequency = frequency
        self.pts = 0

    async def recv(self) -> av.AudioFrame:
        samples = int(self.sample_rate * 0.02)  # 20ms packet
        t = np.linspace(
            self.pts / self.sample_rate,
            (self.pts + samples) / self.sample_rate,
            samples,
            endpoint=False,
        )
        data = (np.sin(2 * np.pi * self.frequency * t) * 32767).astype(np.int16)
        frame = av.AudioFrame.from_ndarray(data.reshape(1, -1), format="s16", layout="mono")
        frame.sample_rate = self.sample_rate
        frame.pts = self.pts
        self.pts += samples
        return frame


# ==============================================================================
# F-06: Real WebRTC Media Loopback & Lifecycle Verification
# ==============================================================================


@pytest.mark.asyncio
async def test_f06_real_webrtc_media_loopback_bidirectional_audio_and_lifecycle(
    configured_voice_settings: VoiceWorkerSettings,
    real_backend_client: BackendApiClient,
    real_api_backend: dict[str, Any],
    monkeypatch: Any,
) -> None:
    """Verify real aiortc offer/answer, ICE completion, DTLS, audio exchange, and teardown."""
    original_build = pipeline_builder.build_voice_pipeline

    def _local_webrtc_build(**kwargs: Any) -> Any:
        kwargs.setdefault("stt_override", _PassThroughProcessor())
        kwargs.setdefault("llm_override", _PassThroughProcessor())
        kwargs.setdefault("tts_override", _PassThroughProcessor())
        return original_build(**kwargs)

    monkeypatch.setattr(
        "medicall_voice.pipeline.session_manager.build_voice_pipeline",
        _local_webrtc_build,
    )

    app = create_voice_app(
        configured_voice_settings,
        backend_client=real_backend_client,
    )

    client_pc = RTCPeerConnection()
    client_audio_track = SineAudioTrack()
    client_pc.addTrack(client_audio_track)

    client_received_frames: list[av.AudioFrame] = []
    client_track_received = asyncio.Event()
    drain_tasks: list[asyncio.Task[None]] = []

    @client_pc.on("track")
    def on_track(remote_track: Any) -> None:
        if remote_track.kind == "audio":
            client_track_received.set()

            async def _drain_remote() -> None:
                for _ in range(5):
                    try:
                        frame = await remote_track.recv()
                        client_received_frames.append(frame)
                    except Exception:
                        break

            t = asyncio.create_task(_drain_remote())
            drain_tasks.append(t)

    offer = await client_pc.createOffer()
    await client_pc.setLocalDescription(offer)

    if client_pc.iceGatheringState != "complete":
        gathering_complete = asyncio.Event()

        @client_pc.on("icegatheringstatechange")
        def on_gathering_change() -> None:
            if client_pc.iceGatheringState == "complete":
                gathering_complete.set()

        if client_pc.iceGatheringState == "complete":
            gathering_complete.set()
        else:
            await asyncio.wait_for(gathering_complete.wait(), timeout=5.0)

    try:
        async with (
            app.router.lifespan_context(app),
            httpx.AsyncClient(
                transport=httpx.ASGITransport(app=app),
                base_url="http://voice.test",
            ) as http_client,
        ):
            resp = await http_client.post(
                "/webrtc/offer",
                json={
                    "sdp": client_pc.localDescription.sdp,
                    "type": client_pc.localDescription.type,
                },
            )
            assert resp.status_code == 200
            answer = resp.json()
            pc_id = answer["pc_id"]
            assert pc_id

            # Set remote description on client side to start ICE and DTLS handshake!
            await client_pc.setRemoteDescription(
                RTCSessionDescription(sdp=answer["sdp"], type=answer["type"])
            )

            # Wait for connection to establish and remote track to arrive
            connected = False
            for _ in range(80):
                if client_pc.connectionState == "connected" and client_pc.iceConnectionState in {
                    "connected",
                    "completed",
                }:
                    connected = True
                    break
                await asyncio.sleep(0.05)

            assert connected is True, (
                f"Client WebRTC failed to connect: pc_state={client_pc.connectionState} "
                f"ice_state={client_pc.iceConnectionState}"
            )

            # Wait for bidirectional media exchange
            for _ in range(60):
                if len(client_received_frames) >= 1:
                    break
                await asyncio.sleep(0.05)

            assert client_track_received.is_set() is True
            assert len(client_received_frames) >= 1
            sample_frame = client_received_frames[0]
            assert isinstance(sample_frame, av.AudioFrame)
            assert sample_frame.sample_rate > 0

            # Verify session is listed and backend call transitioned to ACTIVE!
            token = configured_voice_settings.internal_service_token or ""
            sessions_resp = await http_client.get(
                "/sessions",
                headers={"X-Internal-Token": token},
            )
            assert sessions_resp.status_code == 200
            sessions_data = sessions_resp.json()
            assert sessions_data["active_sessions"] == 1
            call_id = sessions_data["items"][0]["call_id"]

            api_client = real_api_backend["http_client"]
            assert isinstance(api_client, httpx.AsyncClient)

            # Allow status transition to persist
            call_active = False
            for _ in range(30):
                call_info = (await api_client.get(f"/api/v1/calls/{call_id}")).json()
                if call_info["status"] == "ACTIVE":
                    call_active = True
                    break
                await asyncio.sleep(0.05)
            assert call_active is True

            # Normal client-initiated teardown
            await client_pc.close()

            # Verify session cleans up and transitions to DISCONNECTED
            session_closed = False
            for _ in range(50):
                s_resp = await http_client.get(
                    "/sessions",
                    headers={"X-Internal-Token": token},
                )
                if s_resp.json()["active_sessions"] == 0:
                    session_closed = True
                    break
                await asyncio.sleep(0.05)

            assert session_closed is True

            call_final = (await api_client.get(f"/api/v1/calls/{call_id}")).json()
            assert call_final["status"] in {"DISCONNECTED", "COMPLETED"}
    finally:
        await client_pc.close()


@pytest.mark.asyncio
async def test_f06_webrtc_watchdog_recovers_transient_and_terminates_on_timeout(
    configured_voice_settings: VoiceWorkerSettings,
    real_backend_client: BackendApiClient,
    real_api_backend: dict[str, Any],
) -> None:
    """Verify watchdog allows transient reconnect and terminates on timeout expiration."""
    call = await real_backend_client.create_call()

    class _DummyObserver:
        agent_state = "LISTENING"
        interruption_count = 0
        latencies = type(
            "Latencies",
            (),
            {"avg_stt_ttfb_ms": None, "avg_llm_ttfb_ms": None, "avg_tts_ttfb_ms": None},
        )()

        def start(self) -> None:
            pass

        async def stop_and_drain(self, timeout_secs: float = 2.5) -> None:
            pass

    class _DummyPhone:
        is_confirmed = False

        async def close(self) -> None:
            pass

    class _DummyTask:
        def add_event_handler(self, name: str, handler: Any) -> None:
            pass

        async def cancel(self) -> None:
            pass

    bundle = type(
        "Bundle",
        (),
        {
            "transport": type("Transport", (), {"add_event_handler": lambda *a: None})(),
            "task": _DummyTask(),
            "user_aggregator": type("Agg", (), {"add_event_handler": lambda *a: None})(),
            "observer": _DummyObserver(),
            "phone_coordinator": _DummyPhone(),
        },
    )()

    runner = CallSessionRunner(
        call_id=call.id,
        pc_id="test-pc-watchdog",
        bundle=bundle,  # type: ignore[arg-type]
        settings=configured_voice_settings,
        backend_client=real_backend_client,
        on_finished=lambda _id: None,
    )
    runner._disconnect_watchdog_timeout_secs = 0.2

    # 1. Start watchdog -> transient reconnect before timeout cancels it cleanly
    runner._start_disconnect_watchdog()
    assert runner._disconnect_watchdog_task is not None
    assert not runner._disconnect_watchdog_task.done()

    # Reconnect cancels watchdog
    runner._cancel_disconnect_watchdog()
    assert runner._disconnect_watchdog_task is None

    # 2. Watchdog timeout expiration triggers clean shutdown
    runner._start_disconnect_watchdog(timeout_secs=0.05)
    await asyncio.sleep(0.1)
    assert runner._terminal_status == "DISCONNECTED"
    assert "watchdog" in str(runner._disconnect_reason)


# ==============================================================================
# F-07: Interruption Accounting & State Consistency
# ==============================================================================


@pytest.mark.asyncio
async def test_f07_polite_turn_does_not_inflate_interruption_count(
    real_backend_client: BackendApiClient,
) -> None:
    """Verify polite caller turn while bot is silent does not increment interruption_count."""
    phone = PhoneVerificationCoordinator(call_id="call-f07-1", backend_client=real_backend_client)
    obs = AgentStateObserver(
        call_id="call-f07-1", backend_client=real_backend_client, phone_coordinator=phone
    )

    # 1. Caller speaks in a polite turn when bot is NOT speaking
    assert obs._agent_currently_speaking is False
    assert obs.interruption_count == 0

    await _push(obs, InterruptionFrame())
    # Must NOT increment!
    assert obs.interruption_count == 0

    # 2. Bot starts speaking
    await _push(obs, TTSStartedFrame())
    assert obs._agent_currently_speaking is True

    # 3. Caller genuinely interrupts active bot speech
    await _push(obs, InterruptionFrame())
    assert obs.interruption_count == 1
    assert obs._agent_currently_speaking is False

    # 4. Another polite turn while bot is silent
    await _push(obs, InterruptionFrame())
    assert obs.interruption_count == 1


@pytest.mark.asyncio
async def test_f07_interrupted_phone_repetition_preserves_repetition_and_confirmation(
    real_backend_client: BackendApiClient,
) -> None:
    """Verify interrupted phone repetition schedules partial text and advances coordinator."""
    call = await real_backend_client.create_call()
    phone = PhoneVerificationCoordinator(call_id=call.id, backend_client=real_backend_client)
    obs = AgentStateObserver(
        call_id=call.id, backend_client=real_backend_client, phone_coordinator=phone
    )

    # Caller provides number
    await phone.handle_caller_utterance("My number is 9876543210")
    assert phone.snapshot.verification_status == "AWAITING_REPETITION"

    # LLM streams full number repeat text into chunks
    obs._assistant_chunks.append(
        "Just to confirm, your phone number is 9 8 7 6 5 4 3 2 1 0, is that..."
    )
    await _push(obs, BotStartedSpeakingFrame())

    # Caller interrupts with "Yes" before LLMFullResponseEndFrame
    await _push(obs, InterruptionFrame())
    await phone.wait_until_synced()

    # Coordinator should now be in AWAITING_CALLER_CONFIRMATION because partial text was scheduled!
    assert phone.snapshot.verification_status == "AWAITING_CALLER_CONFIRMATION"

    # Caller confirms
    snap = await phone.handle_caller_utterance("Yes that is right")
    assert snap.verification_status == "VERIFIED"
    assert snap.phone_confirmed is True
    assert phone.verified_phone_e164 == "+919876543210"
    await phone.close()


# ==============================================================================
# F-09: WebRTC Route Validation & Session Desynchronization
# ==============================================================================


@pytest.mark.asyncio
async def test_f09_webrtc_route_validation_and_unsupported_restart(
    configured_voice_settings: VoiceWorkerSettings,
    real_backend_client: BackendApiClient,
) -> None:
    """Verify malformed SDP/ICE, restart_pc, and unknown pc_id return 422/404, not 500."""
    app = create_voice_app(
        configured_voice_settings,
        backend_client=real_backend_client,
    )

    async with (
        app.router.lifespan_context(app),
        httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app),
            base_url="http://voice.test",
        ) as client,
    ):
        # 1. Malformed SDP string returns 422 INVALID_WEBRTC_OFFER
        bad_sdp_resp = await client.post(
            "/webrtc/offer",
            json={"sdp": "GARBAGE_SDP_TEXT_NOT_VALID", "type": "offer"},
        )
        assert bad_sdp_resp.status_code == 422
        assert bad_sdp_resp.json()["error"]["code"] in {
            "INVALID_WEBRTC_OFFER",
            "WEBRTC_SETUP_ERROR",
        }

        # 2. Unsupported restart_pc=True returns 422 UNSUPPORTED_RESTART_PC
        peer = RTCPeerConnection()
        peer.addTransceiver("audio", direction="sendrecv")
        offer = await peer.createOffer()
        await peer.setLocalDescription(offer)
        try:
            restart_resp = await client.post(
                "/webrtc/offer",
                json={
                    "sdp": peer.localDescription.sdp,
                    "type": peer.localDescription.type,
                    "restart_pc": True,
                },
            )
            assert restart_resp.status_code == 422
            assert restart_resp.json()["error"]["code"] == "UNSUPPORTED_RESTART_PC"
        finally:
            await peer.close()

        # 3. Malformed ICE candidate returns 422 INVALID_ICE_CANDIDATE
        bad_ice_resp = await client.patch(
            "/webrtc/offer",
            json={
                "pc_id": "any-pc-id",
                "candidates": [
                    {"candidate": "INVALID_ICE_SYNTAX", "sdpMid": "0", "sdpMLineIndex": 0}
                ],
            },
        )
        assert bad_ice_resp.status_code == 422
        assert bad_ice_resp.json()["error"]["code"] == "INVALID_ICE_CANDIDATE"

        # 4. Unknown pc_id on valid ICE patch returns 404 PEER_CONNECTION_NOT_FOUND
        unknown_ice_resp = await client.patch(
            "/webrtc/offer",
            json={
                "pc_id": "nonexistent-pc-id-12345",
                "candidates": [{"candidate": "", "sdpMid": "0", "sdpMLineIndex": 0}],
            },
        )
        assert unknown_ice_resp.status_code == 404
        assert unknown_ice_resp.json()["error"]["code"] == "PEER_CONNECTION_NOT_FOUND"


# ==============================================================================
# F-10: Tool Timeout and Uncertain Mutation Recovery
# ==============================================================================


@pytest.mark.asyncio
async def test_f10_cancellation_uncertain_outcome_reconciles_committed_and_fails_uncommitted(
    real_api_backend: dict[str, Any],
    real_backend_client: BackendApiClient,
) -> None:
    """Verify cancellation recovery reconciles committed cancel and fails closed on uncommitted."""
    session_factory = real_api_backend["session_factory"]

    # Seed an active appointment
    async with session_factory() as db:
        slot = (
            (
                await db.execute(
                    select(DoctorSlot)
                    .where(DoctorSlot.status == SlotStatus.AVAILABLE)
                    .order_by(DoctorSlot.start_at_utc)
                )
            )
            .scalars()
            .first()
        )
        assert slot is not None
        doctor_id = slot.doctor_id
        slot_id = slot.id

    call = await real_backend_client.create_call()
    await _confirm_phone(real_backend_client, call.id, "9876543210")
    book_res = await real_backend_client.book_appointment(
        caller_phone="+919876543210",
        doctor_id=doctor_id,
        slot_id=slot_id,
        call_session_id=call.id,
        idempotency_key="f10-cancel-idem-1",
        patient_name="Test Patient",
        reason_for_visit="Checkup",
    )
    appt = book_res["appointment"]
    appt_id = appt["id"]

    # 1. Simulate cancellation committed in DB, but client experienced transient timeout
    async with session_factory() as db:
        appt_row = await db.get(Appointment, appt_id)
        assert appt_row is not None
        appt_row.status = AppointmentStatus.CANCELLED.value
        await db.commit()

    # Recovery lookup reconciles that the cancellation succeeded!
    recovered = await real_backend_client._resolve_uncertain_cancellation(
        caller_phone="+919876543210",
        call_session_id=call.id,
        appointment_id=appt_id,
        confirmation_code=None,
        idempotency_key="f10-cancel-idem-1",
        original_error=BackendTimeoutError("Network dropped"),
    )
    assert recovered["ok"] is True
    assert recovered["status"] == "CANCELLED"
    assert recovered["recovered_after_timeout"] is True

    # 2. Simulate cancellation did NOT commit in DB (appointment is still confirmed)
    async with session_factory() as db:
        appt_row = await db.get(Appointment, appt_id)
        assert appt_row is not None
        appt_row.status = AppointmentStatus.CONFIRMED.value
        await db.commit()

    with pytest.raises(UncertainToolOutcomeError) as exc_info:
        await real_backend_client._resolve_uncertain_cancellation(
            caller_phone="+919876543210",
            call_session_id=call.id,
            appointment_id=appt_id,
            confirmation_code=None,
            idempotency_key="f10-cancel-idem-1",
            original_error=BackendTimeoutError("Network dropped"),
        )
    assert "remains confirmed" in str(exc_info.value)


@pytest.mark.asyncio
async def test_f10_c_pending_agent_turns_queue_preserves_order_and_bounds(
    real_backend_client: BackendApiClient,
) -> None:
    """Verify rapid agent utterances queue sequentially without overwrite and bounded maxlen."""
    call = await real_backend_client.create_call()
    phone = PhoneVerificationCoordinator(call_id=call.id, backend_client=real_backend_client)
    obs = AgentStateObserver(
        call_id=call.id, backend_client=real_backend_client, phone_coordinator=phone
    )

    # Push 3 distinct agent utterances
    await _push(obs, TTSSpeakFrame("First turn greeting."))
    await _push(obs, TTSSpeakFrame("Second turn detail."))
    await _push(obs, TTSSpeakFrame("Third turn prompt."))

    assert len(obs._pending_agent_texts) == 3
    assert list(obs._pending_agent_texts) == [
        "First turn greeting.",
        "Second turn detail.",
        "Third turn prompt.",
    ]

    # When bot stops speaking, all queued turns are finalized in order
    await _push(obs, BotStartedSpeakingFrame())
    await _push(obs, BotStoppedSpeakingFrame())

    assert len(obs._pending_agent_texts) == 0

    # Test maxlen bound
    for i in range(40):
        obs._pending_agent_texts.append(f"Turn {i}")
    assert len(obs._pending_agent_texts) == 32
    assert obs._pending_agent_texts[-1] == "Turn 39"


# ==============================================================================
# F-11: Session Security & Alternative Slots Propagation
# ==============================================================================


@pytest.mark.asyncio
async def test_f11_internal_sessions_authentication_security(
    configured_voice_settings: VoiceWorkerSettings,
    real_backend_client: BackendApiClient,
) -> None:
    """Verify /sessions endpoint requires valid X-Internal-Token and returns 503 if unconfigured."""
    # 1. Unconfigured token returns 503
    unconfigured_settings = configured_voice_settings.model_copy(
        update={"internal_service_token": None}
    )
    app_unauth = create_voice_app(unconfigured_settings, backend_client=real_backend_client)

    async with (
        app_unauth.router.lifespan_context(app_unauth),
        httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app_unauth), base_url="http://voice.test"
        ) as client,
    ):
        res_503 = await client.get("/sessions")
        assert res_503.status_code == 503
        assert res_503.json()["error"]["code"] == "INTERNAL_AUTH_NOT_CONFIGURED"

    # 2. Configured token: missing header returns 401
    app_auth = create_voice_app(configured_voice_settings, backend_client=real_backend_client)
    async with (
        app_auth.router.lifespan_context(app_auth),
        httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app_auth), base_url="http://voice.test"
        ) as client,
    ):
        res_401_missing = await client.get("/sessions")
        assert res_401_missing.status_code == 401
        assert res_401_missing.json()["error"]["code"] == "UNAUTHORIZED_INTERNAL_CALL"

        # 3. Invalid token returns 401
        res_401_bad = await client.get("/sessions", headers={"X-Internal-Token": "wrong-token"})
        assert res_401_bad.status_code == 401
        assert res_401_bad.json()["error"]["code"] == "UNAUTHORIZED_INTERNAL_CALL"

        # 4. Valid token returns 200
        token = configured_voice_settings.internal_service_token or ""
        res_200 = await client.get("/sessions", headers={"X-Internal-Token": token})
        assert res_200.status_code == 200
        assert "active_sessions" in res_200.json()


@pytest.mark.asyncio
async def test_f11_alternative_slots_propagated_through_tool_result_on_conflict(
    real_api_backend: dict[str, Any],
    real_backend_client: BackendApiClient,
    configured_voice_settings: VoiceWorkerSettings,
) -> None:
    """Verify alternative slots are preserved and returned in tool error on booking conflict."""
    session_factory = real_api_backend["session_factory"]

    # Select doctor with multiple available slots
    async with session_factory() as db:
        doctors = (await db.execute(select(Doctor))).scalars().all()
        target_doc = None
        target_slots: list[DoctorSlot] = []
        for doc in doctors:
            slots = (
                (
                    await db.execute(
                        select(DoctorSlot)
                        .where(
                            DoctorSlot.doctor_id == doc.id,
                            DoctorSlot.status == SlotStatus.AVAILABLE,
                        )
                        .order_by(DoctorSlot.start_at_utc)
                    )
                )
                .scalars()
                .all()
            )
            if len(slots) >= 3:
                target_doc = doc
                target_slots = list(slots)
                break

        assert target_doc is not None
        doctor_id = target_doc.id
        slot_1_id = target_slots[0].id

    # Caller 1 books slot_1
    call_1 = await real_backend_client.create_call()
    await _confirm_phone(real_backend_client, call_1.id, "9876543210")
    book_1 = await real_backend_client.book_appointment(
        caller_phone="+919876543210",
        doctor_id=doctor_id,
        slot_id=slot_1_id,
        call_session_id=call_1.id,
        idempotency_key="f11-slot-book-1",
        patient_name="Caller One",
        reason_for_visit="First booking",
    )
    assert book_1["status"] == "BOOKED"

    # Caller 2 attempts to book the same slot via AppointmentToolExecutor
    call_2 = await real_backend_client.create_call()
    phone_2 = PhoneVerificationCoordinator(call_id=call_2.id, backend_client=real_backend_client)
    await phone_2.handle_caller_utterance("My number is 9811122233")
    await phone_2.handle_agent_utterance("Repeating 9 8 1 1 1 2 2 2 3 3, is that right?")
    await phone_2.handle_caller_utterance("Yes")
    assert phone_2.is_confirmed

    executor_2 = AppointmentToolExecutor(
        call_id=call_2.id,
        backend_client=real_backend_client,
        phone_coordinator=phone_2,
        secret_values=configured_voice_settings.secret_values(),
    )

    conflict_res = await executor_2.execute_book_appointment(
        arguments={
            "caller_phone": "+919811122233",
            "doctor_id": doctor_id,
            "slot_id": slot_1_id,
            "patient_name": "Caller Two",
            "reason_for_visit": "Conflict booking",
        },
        tool_call_id="f11-tc-conflict",
    )

    assert conflict_res["ok"] is False
    assert conflict_res["error_code"] == "SLOT_ALREADY_BOOKED"
    # Verify alternative_slots is present and populated with real alternatives!
    assert "alternative_slots" in conflict_res
    alternatives = conflict_res["alternative_slots"]
    assert isinstance(alternatives, list)
    assert len(alternatives) >= 1
    alt_slot = alternatives[0]
    assert "slot_id" in alt_slot
    assert "start_at_utc" in alt_slot
    assert alt_slot["slot_id"] != slot_1_id
