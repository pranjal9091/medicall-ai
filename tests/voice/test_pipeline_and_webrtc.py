"""Pipecat pipeline behavior, observer latency/dedupe, and WebRTC signaling tests."""

from __future__ import annotations

import asyncio
import json
from typing import Any

import httpx
from aiortc import RTCPeerConnection
from pipecat.frames.frames import (
    BotStartedSpeakingFrame,
    BotStoppedSpeakingFrame,
    EndFrame,
    ErrorFrame,
    Frame,
    InterimTranscriptionFrame,
    InterruptionFrame,
    LLMContextFrame,
    LLMFullResponseEndFrame,
    LLMFullResponseStartFrame,
    LLMTextFrame,
    MetricsFrame,
    TranscriptionFrame,
    TTSAudioRawFrame,
    TTSStartedFrame,
    TTSStoppedFrame,
    UserStartedSpeakingFrame,
    UserStoppedSpeakingFrame,
    VADUserStartedSpeakingFrame,
    VADUserStoppedSpeakingFrame,
)
from pipecat.metrics.metrics import TTFBMetricsData
from pipecat.processors.frame_processor import FrameDirection, FrameProcessor
from pipecat.transports.base_transport import BaseTransport
from pipecat.transports.smallwebrtc.connection import SmallWebRTCConnection
from pipecat.workers.runner import WorkerRunner

from medicall_voice.clients.backend_client import BackendApiClient
from medicall_voice.config import VoiceWorkerSettings
from medicall_voice.main import create_voice_app
from medicall_voice.phone.coordinator import PhoneVerificationCoordinator
from medicall_voice.pipeline import builder as pipeline_builder
from medicall_voice.pipeline.builder import (
    ResilientElevenLabsRealtimeSTTService,
    build_voice_pipeline,
)
from medicall_voice.pipeline.observers import AgentStateObserver
from medicall_voice.pipeline.session_manager import CallSessionRunner, VoiceSessionManager


class _PassThroughProcessor(FrameProcessor):
    """Minimal Pipecat FrameProcessor forwarding frames cleanly without external I/O."""

    async def process_frame(self, frame: Frame, direction: FrameDirection) -> None:
        await super().process_frame(frame, direction)
        await self.push_frame(frame, direction)


class _ScriptedLLMProcessor(FrameProcessor):
    """Intercepts LLMContextFrame and emits deterministic scripted assistant frames."""

    def __init__(self, responses: list[str]) -> None:
        super().__init__()
        self._responses = list(responses)

    async def process_frame(self, frame: Frame, direction: FrameDirection) -> None:
        await super().process_frame(frame, direction)
        if isinstance(frame, LLMContextFrame) and self._responses:
            reply = self._responses.pop(0)
            await self.push_frame(LLMFullResponseStartFrame())
            await self.push_frame(LLMTextFrame(text=reply))
            await self.push_frame(LLMFullResponseEndFrame())
            await self.push_frame(
                MetricsFrame(data=[TTFBMetricsData(processor="GoogleLLMService", value=0.12)])
            )
            return
        await self.push_frame(frame, direction)


class _ScriptedTTSProcessor(FrameProcessor):
    """Emits realistic TTSStarted/Audio/Stopped frames for assistant text chunks."""

    def __init__(self) -> None:
        super().__init__()
        self._speaking = False

    async def process_frame(self, frame: Frame, direction: FrameDirection) -> None:
        await super().process_frame(frame, direction)
        if isinstance(frame, LLMFullResponseStartFrame):
            self._speaking = False
            await self.push_frame(frame, direction)
            return
        if isinstance(frame, LLMTextFrame):
            if not self._speaking:
                self._speaking = True
                await self.push_frame(TTSStartedFrame())
                await self.push_frame(BotStartedSpeakingFrame())
                await self.push_frame(
                    MetricsFrame(
                        data=[TTFBMetricsData(processor="ElevenLabsTTSService", value=0.09)]
                    )
                )
            await self.push_frame(
                TTSAudioRawFrame(audio=b"\x00\x00" * 320, sample_rate=24000, num_channels=1)
            )
            await self.push_frame(frame, direction)
            return
        if isinstance(frame, LLMFullResponseEndFrame):
            if self._speaking:
                self._speaking = False
                await self.push_frame(TTSStoppedFrame())
                await self.push_frame(BotStoppedSpeakingFrame())
            await self.push_frame(frame, direction)
            return
        await self.push_frame(frame, direction)


class _InMemoryTestTransport(BaseTransport):
    """In-memory Pipecat BaseTransport for deterministic frame-flow tests."""

    def __init__(self) -> None:
        super().__init__(name="TestTransport")
        self._in = _PassThroughProcessor()
        self._out = _PassThroughProcessor()
        self._register_event_handler("on_client_connected")
        self._register_event_handler("on_client_disconnected")

    def input(self) -> FrameProcessor:
        return self._in

    def output(self) -> FrameProcessor:
        return self._out


def test_real_provider_pipeline_constructs_cleanly(
    configured_voice_settings: VoiceWorkerSettings,
    real_backend_client: BackendApiClient,
) -> None:
    """Verify real ElevenLabs STT/TTS, Gemini LLM, Silero VAD, and SmartTurn v3 assemble."""
    conn = SmallWebRTCConnection(ice_servers=[])
    bundle = build_voice_pipeline(
        call_id="call-construct-only",
        settings=configured_voice_settings,
        backend_client=real_backend_client,
        webrtc_connection=conn,
    )
    tool_names = [t.name for t in bundle.context.tools.standard_tools]
    assert tool_names == [
        "check_doctor_availability",
        "book_appointment",
        "cancel_appointment",
    ]
    assert bundle.observer is not None
    assert bundle.phone_coordinator is not None


async def test_pipecat_pipeline_turn_barge_in_dedupe_and_metrics_with_real_api(
    configured_voice_settings: VoiceWorkerSettings,
    real_backend_client: BackendApiClient,
    real_api_backend: dict[str, Any],
) -> None:
    fast_turn_settings = configured_voice_settings.model_copy(
        update={"user_turn_stop_timeout_secs": 0.5}
    )
    call = await real_backend_client.create_call(pc_id="pc-pipe-1", initial_status="ACTIVE")
    transport = _InMemoryTestTransport()
    stt = _PassThroughProcessor()
    llm = _ScriptedLLMProcessor(
        responses=[
            "Just to confirm, your mobile number is 9 8 7 6 5, 4 3 2 1 0, is that correct?",
            "Thank you, your number is confirmed. How can I help you?",
        ]
    )
    tts = _ScriptedTTSProcessor()

    bundle = build_voice_pipeline(
        call_id=call.id,
        settings=fast_turn_settings,
        backend_client=real_backend_client,
        transport_override=transport,
        stt_override=stt,
        llm_override=llm,
        tts_override=tts,
    )
    bundle.observer.start()
    runner = WorkerRunner(handle_sigint=False, handle_sigterm=False)
    await runner.add_workers(bundle.task)
    run_task = asyncio.create_task(runner.run())

    # Give PipelineTask StartFrame setup a brief tick before pushing simulated turn frames.
    await asyncio.sleep(0.05)

    # Turn 1: Caller speaks mobile number with interim + consecutive duplicate final frame.
    # Let real LLMUserAggregator + SmartTurn stop timeout fire on_user_turn_stopped naturally!
    await bundle.task.queue_frames(
        [
            VADUserStartedSpeakingFrame(),
            UserStartedSpeakingFrame(),
            InterimTranscriptionFrame(text="my number is 98765", user_id="caller", timestamp="1"),
            TranscriptionFrame(text="my number is 9876543210", user_id="caller", timestamp="2"),
            TranscriptionFrame(text="my number is 9876543210", user_id="caller", timestamp="3"),
            VADUserStoppedSpeakingFrame(stop_secs=0.2),
            UserStoppedSpeakingFrame(),
        ]
    )
    # Wait past user_turn_stop_timeout_secs (0.5s) for real aggregator -> LLM -> TTS turn.
    await asyncio.sleep(0.8)
    await bundle.phone_coordinator.wait_until_synced()

    # Wait until VERIFY_REPETITION transitioned state to AWAITING_CALLER_CONFIRMATION.
    assert bundle.phone_coordinator.snapshot.verification_status == "AWAITING_CALLER_CONFIRMATION"

    # Turn 2: Simulate barge-in interruption + caller confirmation utterance through pipeline!
    await bundle.task.queue_frames(
        [
            LLMFullResponseStartFrame(),
            LLMTextFrame(text="Are you ready to pick a slot"),
            BotStartedSpeakingFrame(),
            InterruptionFrame(),
            BotStoppedSpeakingFrame(),
            VADUserStartedSpeakingFrame(),
            UserStartedSpeakingFrame(),
            TranscriptionFrame(text="Yes, that is correct", user_id="caller", timestamp="4"),
            VADUserStoppedSpeakingFrame(stop_secs=0.2),
            UserStoppedSpeakingFrame(),
        ]
    )
    await asyncio.sleep(0.8)
    await bundle.phone_coordinator.wait_until_synced()

    await bundle.task.queue_frame(EndFrame())
    await asyncio.wait_for(run_task, timeout=5.0)
    await bundle.observer.stop_and_drain(timeout_secs=3.0)
    await bundle.phone_coordinator.close()

    assert bundle.observer.error_count == 0
    assert bundle.observer.interruption_count >= 1
    assert bundle.phone_coordinator.is_confirmed is True
    assert bundle.observer.latencies.avg_llm_ttfb_ms is not None
    assert bundle.observer.latencies.avg_tts_ttfb_ms is not None

    # Record terminal latencies via CALL_COMPLETED and verify database state has NO leaked PII.
    await real_backend_client.post_internal_event(
        call.id,
        event_type="CALL_COMPLETED",
        payload={
            "avg_stt_ttfb_ms": bundle.observer.latencies.avg_stt_ttfb_ms,
            "avg_llm_ttfb_ms": bundle.observer.latencies.avg_llm_ttfb_ms,
            "avg_tts_ttfb_ms": bundle.observer.latencies.avg_tts_ttfb_ms,
        },
        event_id="test-pipe-complete",
    )

    http_client = real_api_backend["http_client"]
    assert isinstance(http_client, httpx.AsyncClient)
    detail_resp = await http_client.get(f"/api/v1/calls/{call.id}")
    assert detail_resp.status_code == 200
    detail = detail_resp.json()

    serialized = json.dumps(detail)
    assert "9876543210" not in serialized
    assert "+91XXXXXX3210" in serialized
    assert detail["phone_confirmed"] is True
    assert detail["status"] == "COMPLETED"
    assert detail["interruption_count"] >= 1
    # Verify final caller transcript turns weren't duplicated by LLMUserAggregator either!
    final_caller_turns = [
        t for t in detail["transcript_turns"] if t["speaker"] == "CALLER" and t["is_final"]
    ]
    texts = [t["text"] for t in final_caller_turns]
    assert texts.count("my number is +91XXXXXX3210") == 1
    interrupted_agent_turns = [
        t for t in detail["transcript_turns"] if t["speaker"] == "AGENT" and t["was_interrupted"]
    ]
    assert len(interrupted_agent_turns) >= 1
    assert bundle.observer._worker_task is None
    assert len(bundle.phone_coordinator._pending_tasks) == 0


async def test_observer_reports_none_latencies_when_unmeasured(
    configured_voice_settings: VoiceWorkerSettings,
    real_backend_client: BackendApiClient,
) -> None:
    call = await real_backend_client.create_call(pc_id="pc-zero-lat", initial_status="ACTIVE")
    phone = PhoneVerificationCoordinator(call_id=call.id, backend_client=real_backend_client)
    observer = AgentStateObserver(
        call_id=call.id,
        backend_client=real_backend_client,
        phone_coordinator=phone,
    )
    observer.start()
    await observer.stop_and_drain(timeout_secs=2.0)
    assert observer.latencies.avg_stt_ttfb_ms is None
    assert observer.latencies.avg_llm_ttfb_ms is None
    assert observer.latencies.avg_tts_ttfb_ms is None
    assert observer.latencies.avg_e2e_turn_ms is None


async def test_health_and_readiness_endpoints(
    configured_voice_settings: VoiceWorkerSettings,
    real_backend_client: BackendApiClient,
) -> None:
    # 1. Missing mandatory secrets -> /health stays 200 with live_pipeline_configured=False,
    # while /readiness fails cleanly with HTTP 503.
    unconfigured = VoiceWorkerSettings(
        _env_file=None,  # type: ignore[call-arg]
        backend_api_base_url="http://127.0.0.1:9",
        internal_service_token="",
        elevenlabs_api_key="",
        elevenlabs_voice_id="",
        gemini_api_key="",
    )
    app_unconf = create_voice_app(unconfigured)
    async with (
        app_unconf.router.lifespan_context(app_unconf),
        httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app_unconf),
            base_url="http://voice.test",
        ) as client,
    ):
        health_resp = await client.get("/health")
        assert health_resp.status_code == 200
        health_data = health_resp.json()
        assert health_data["live_pipeline_configured"] is False
        assert "ELEVENLABS_API_KEY" in health_data["missing_config"]

        ready_resp = await client.get("/readiness")
        assert ready_resp.status_code == 503
        ready_data = ready_resp.json()
        assert ready_data["status"] == "not_ready"
        assert ready_data["checks"]["provider_config_complete"] is False
        assert ready_data["checks"]["backend_reachable"] is False

    # 2. Valid config + live medicall_api backend -> /readiness returns 200 ready!
    app_ready = create_voice_app(
        configured_voice_settings,
        backend_client=real_backend_client,
    )
    async with (
        app_ready.router.lifespan_context(app_ready),
        httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app_ready),
            base_url="http://voice.test",
        ) as client,
    ):
        health_ok = await client.get("/health")
        assert health_ok.status_code == 200
        health_payload = health_ok.json()
        assert health_payload["llm_model"] == configured_voice_settings.gemini_model
        assert health_payload["stt_model"] == configured_voice_settings.elevenlabs_stt_model
        assert health_payload["tts_model"] == configured_voice_settings.elevenlabs_tts_model
        health_text = health_ok.text
        for secret in configured_voice_settings.secret_values():
            assert secret not in health_text

        ready_ok = await client.get("/readiness")
        assert ready_ok.status_code == 200
        assert ready_ok.json()["status"] == "ready"
        assert ready_ok.json()["checks"]["backend_reachable"] is True


async def test_webrtc_offer_negotiation_limits_and_clean_teardown(
    configured_voice_settings: VoiceWorkerSettings,
    real_backend_client: BackendApiClient,
    real_api_backend: dict[str, Any],
    monkeypatch: Any,
) -> None:
    # Patch only external STT/LLM/TTS services inside build_voice_pipeline so local aiortc
    # SmallWebRTCConnection + SmallWebRTCTransport + PipelineTask execute cleanly offline.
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

    limited_settings = configured_voice_settings.model_copy(update={"max_concurrent_sessions": 1})
    app = create_voice_app(
        limited_settings,
        backend_client=real_backend_client,
    )

    peer = RTCPeerConnection()
    peer.addTransceiver("audio", direction="sendrecv")
    offer = await peer.createOffer()
    await peer.setLocalDescription(offer)

    peer2 = RTCPeerConnection()
    peer2.addTransceiver("audio", direction="sendrecv")
    offer2 = await peer2.createOffer()
    await peer2.setLocalDescription(offer2)

    try:
        async with (
            app.router.lifespan_context(app),
            httpx.AsyncClient(
                transport=httpx.ASGITransport(app=app),
                base_url="http://voice.test",
            ) as client,
        ):
            # Malformed SDP rejected with 422.
            bad_resp = await client.post("/webrtc/offer", json={"type": "offer"})
            assert bad_resp.status_code == 422

            # Real WebRTC SDP offer succeeds and starts isolated session + call record.
            ok_resp = await client.post(
                "/webrtc/offer",
                json={"sdp": peer.localDescription.sdp, "type": peer.localDescription.type},
            )
            assert ok_resp.status_code == 200
            answer = ok_resp.json()
            assert answer["type"] == "answer"
            assert answer["sdp"]
            pc_id = answer["pc_id"]
            assert pc_id
            assert answer["call_id"]

            # Unauthenticated /sessions is rejected with 401.
            unauth_resp = await client.get("/sessions")
            assert unauth_resp.status_code == 401
            assert unauth_resp.json()["error"]["code"] == "UNAUTHORIZED_INTERNAL_CALL"

            # Authenticated /sessions succeeds with valid token.
            token = limited_settings.internal_service_token or ""
            sessions_resp = await client.get("/sessions", headers={"X-Internal-Token": token})
            assert sessions_resp.status_code == 200
            assert sessions_resp.json()["active_sessions"] == 1
            call_id = sessions_resp.json()["items"][0]["call_id"]

            # Trickle ICE end-of-candidates patch handled cleanly.
            patch_resp = await client.patch(
                "/webrtc/offer",
                json={
                    "pc_id": pc_id,
                    "candidates": [{"candidate": "", "sdpMid": "0", "sdpMLineIndex": 0}],
                },
            )
            assert patch_resp.status_code == 200

            # Concurrent session limit rejects 2nd peer with 503 SESSION_LIMIT_EXCEEDED.
            limit_resp = await client.post(
                "/webrtc/offer",
                json={"sdp": peer2.localDescription.sdp, "type": peer2.localDescription.type},
            )
            assert limit_resp.status_code == 503
            assert limit_resp.json()["error"]["code"] == "SESSION_LIMIT_EXCEEDED"

        # Lifespan exit triggers shutdown_all() -> session count is 0 and backend call is closed!
        manager: VoiceSessionManager = app.state.session_manager
        assert manager.active_session_count == 0

        api_client = real_api_backend["http_client"]
        assert isinstance(api_client, httpx.AsyncClient)
        call_detail = (await api_client.get(f"/api/v1/calls/{call_id}")).json()
        assert call_detail["status"] in {"DISCONNECTED", "COMPLETED"}
        assert call_detail["pc_id"] == pc_id
    finally:
        await peer.close()
        await peer2.close()


def _f02_client_and_db(real_api_backend: dict[str, Any]) -> tuple[Any, Any]:
    from medicall_voice.clients.backend_client import BackendApiClient
    from medicall_voice.config import VoiceWorkerSettings

    http_client = real_api_backend["http_client"]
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
    return client, api_app.state.session_factory


async def test_f02_pipeline_gate_syncs_before_llm_runs_even_if_turn_stopped_delayed(
    real_api_backend: dict[str, Any],
) -> None:
    from pipecat.frames.frames import (
        LLMContextFrame,
        TranscriptionFrame,
        UserStartedSpeakingFrame,
        UserStoppedSpeakingFrame,
    )
    from pipecat.pipeline.pipeline import Pipeline
    from pipecat.pipeline.worker import PipelineWorker
    from pipecat.processors.aggregators.llm_context import LLMContext
    from pipecat.processors.aggregators.llm_response_universal import (
        LLMContextAggregatorPair,
        LLMUserAggregatorParams,
    )
    from pipecat.processors.frame_processor import FrameProcessor
    from pipecat.turns.user_turn_strategies import ExternalUserTurnStrategies
    from pipecat.utils.time import time_now_iso8601
    from pipecat.workers.runner import WorkerRunner
    from sqlalchemy import select

    from medicall_api.db.models import Appointment, Doctor, DoctorSlot, SlotStatus
    from medicall_voice.phone.coordinator import PhoneVerificationCoordinator
    from medicall_voice.pipeline.observers import AgentStateObserver
    from medicall_voice.pipeline.phone_gate import PhoneVerificationGateProcessor
    from medicall_voice.tools.handlers import AppointmentToolExecutor

    client, session_factory = _f02_client_and_db(real_api_backend)

    async with session_factory() as db:
        doctor = (await db.execute(select(Doctor).order_by(Doctor.full_name))).scalars().first()
        assert doctor is not None
        slot = (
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
            .first()
        )
        assert slot is not None

    call = await client.create_call()
    phone = PhoneVerificationCoordinator(call_id=call.id, backend_client=client)
    await phone.handle_caller_utterance("My mobile number is 9876543210")
    await phone.handle_agent_utterance("I heard +91 9876543210. Is that right?")
    assert phone.snapshot.verification_status == "AWAITING_CALLER_CONFIRMATION"

    # Count verification transitions to prove gate + observer do not duplicate sync calls.
    confirm_calls = 0
    original_update_phone = client.update_phone_verification

    async def counting_update_phone(cid: str, **kwargs: Any) -> Any:
        nonlocal confirm_calls
        if kwargs.get("action") == "CONFIRM_CALLER":
            confirm_calls += 1
        return await original_update_phone(cid, **kwargs)

    client.update_phone_verification = counting_update_phone  # type: ignore[method-assign]

    observer = AgentStateObserver(call_id=call.id, backend_client=client, phone_coordinator=phone)
    observer.start()
    executor = AppointmentToolExecutor(
        call_id=call.id,
        backend_client=client,
        phone_coordinator=phone,
    )

    allow_stop_handler = asyncio.Event()
    orig_mark_stopped = observer.mark_user_turn_stopped

    async def delayed_mark_stopped(full_text: str | None) -> None:
        await allow_stop_handler.wait()
        await orig_mark_stopped(full_text)

    observer.mark_user_turn_stopped = delayed_mark_stopped  # type: ignore[method-assign]

    context = LLMContext(messages=[{"role": "system", "content": "Receptionist"}])
    pair = LLMContextAggregatorPair(
        context,
        user_params=LLMUserAggregatorParams(user_turn_strategies=ExternalUserTurnStrategies()),
    )
    user_agg = pair.user()
    phone_gate = PhoneVerificationGateProcessor(
        call_id=call.id,
        phone_coordinator=phone,
        observer=observer,
    )

    async def on_user_turn_stopped(_agg: Any, _strategy: Any, msg: Any) -> None:
        text = getattr(msg, "content", None)
        await observer.mark_user_turn_stopped(text if isinstance(text, str) else None)

    user_agg.add_event_handler("on_user_turn_stopped", on_user_turn_stopped)

    tool_results: list[dict[str, Any]] = []
    pre_tool_status: list[str] = []
    tool_done = asyncio.Event()

    class ImmediateToolLLM(FrameProcessor):
        async def process_frame(self, frame: Any, direction: Any) -> None:
            await super().process_frame(frame, direction)
            if isinstance(frame, LLMContextFrame):
                pre_tool_status.append(phone.snapshot.verification_status)
                res = await executor.execute_book_appointment(
                    arguments={
                        "caller_phone": "+919876543210",
                        "doctor_id": doctor.id,
                        "slot_id": slot.id,
                        "patient_name": "Meera Patel",
                        "reason_for_visit": "Follow up",
                    },
                    tool_call_id="f02-gate-book-1",
                )
                tool_results.append(res)
                tool_done.set()
            await self.push_frame(frame, direction)

    pipeline = Pipeline([user_agg, phone_gate, ImmediateToolLLM()])
    task = PipelineWorker(pipeline)
    runner = WorkerRunner(handle_sigint=False)
    await runner.add_workers(task)
    run_task = asyncio.create_task(runner.run())
    try:
        await task.queue_frames(
            [
                UserStartedSpeakingFrame(),
                TranscriptionFrame(
                    text="Yes, that is correct",
                    user_id="caller",
                    timestamp=time_now_iso8601(),
                ),
                UserStoppedSpeakingFrame(),
            ]
        )
        # Complete tool execution while on_user_turn_stopped handler is STILL blocked.
        await asyncio.wait_for(tool_done.wait(), timeout=5.0)
        assert pre_tool_status == ["VERIFIED"]
        assert len(tool_results) == 1
        assert tool_results[0]["ok"] is True
        assert tool_results[0]["status"] == "BOOKED"

        # Now let delayed on_user_turn_stopped run; it must NOT double-confirm the phone.
        allow_stop_handler.set()
        await asyncio.sleep(0)
    finally:
        allow_stop_handler.set()
        client.update_phone_verification = original_update_phone  # type: ignore[method-assign]
        await observer.stop_and_drain()
        await phone.close()
        await task.cancel()
        await asyncio.wait_for(run_task, timeout=2.0)

    assert confirm_calls == 1
    async with session_factory() as db:
        rows = (
            (await db.execute(select(Appointment).where(Appointment.slot_id == slot.id)))
            .scalars()
            .all()
        )
        assert len(rows) == 1 and rows[0].status == "CONFIRMED"


async def test_f02_tool_blocks_on_in_progress_sync_barrier_and_succeeds(
    real_api_backend: dict[str, Any],
) -> None:
    from sqlalchemy import select

    from medicall_api.db.models import Doctor, DoctorSlot, SlotStatus
    from medicall_voice.phone.coordinator import PhoneVerificationCoordinator
    from medicall_voice.tools.handlers import AppointmentToolExecutor

    client, session_factory = _f02_client_and_db(real_api_backend)

    async with session_factory() as db:
        doctor = (await db.execute(select(Doctor).order_by(Doctor.full_name))).scalars().first()
        assert doctor is not None
        slot = (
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
            .first()
        )
        assert slot is not None

    call = await client.create_call()
    phone = PhoneVerificationCoordinator(call_id=call.id, backend_client=client)
    await phone.handle_caller_utterance("My mobile number is 9876543210")
    await phone.handle_agent_utterance("Repeating +91 9876543210, correct?")
    executor = AppointmentToolExecutor(
        call_id=call.id,
        backend_client=client,
        phone_coordinator=phone,
    )

    sync_started = asyncio.Event()
    allow_sync_finish = asyncio.Event()
    original_update = client.update_phone_verification

    async def gated_update(cid: str, **kwargs: Any) -> Any:
        if kwargs.get("action") == "CONFIRM_CALLER":
            sync_started.set()
            await allow_sync_finish.wait()
        return await original_update(cid, **kwargs)

    client.update_phone_verification = gated_update  # type: ignore[method-assign]
    try:
        phone.schedule_caller_utterance("Yes, confirmed")
        await asyncio.wait_for(sync_started.wait(), timeout=2.0)

        book_task = asyncio.create_task(
            executor.execute_book_appointment(
                arguments={
                    "caller_phone": "+919876543210",
                    "doctor_id": doctor.id,
                    "slot_id": slot.id,
                    "patient_name": "Barrier Patient",
                    "reason_for_visit": "Consult",
                },
                tool_call_id="f02-barrier-1",
            )
        )
        # Yield multiple event-loop turns; tool must remain blocked on the verification barrier.
        for _ in range(10):
            await asyncio.sleep(0)
            assert not book_task.done()

        allow_sync_finish.set()
        res = await asyncio.wait_for(book_task, timeout=2.0)
        assert res["ok"] is True
        assert res["status"] == "BOOKED"
    finally:
        allow_sync_finish.set()
        client.update_phone_verification = original_update  # type: ignore[method-assign]
        await phone.close()


async def test_f02_sync_failure_propagates_and_fails_closed_when_previously_verified(
    real_api_backend: dict[str, Any],
) -> None:
    from sqlalchemy import select

    from medicall_api.db.models import Doctor, DoctorSlot, SlotStatus
    from medicall_voice.phone.coordinator import PhoneVerificationCoordinator
    from medicall_voice.tools.handlers import AppointmentToolExecutor

    client, session_factory = _f02_client_and_db(real_api_backend)

    async with session_factory() as db:
        doctor = (await db.execute(select(Doctor).order_by(Doctor.full_name))).scalars().first()
        assert doctor is not None
        slot = (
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
            .first()
        )
        assert slot is not None

    call = await client.create_call()
    phone = PhoneVerificationCoordinator(call_id=call.id, backend_client=client)
    await phone.handle_caller_utterance("9876543210")
    await phone.handle_agent_utterance("Confirm +91 9876543210?")
    await phone.handle_caller_utterance("Yes")
    assert phone.is_confirmed

    executor = AppointmentToolExecutor(
        call_id=call.id,
        backend_client=client,
        phone_coordinator=phone,
    )
    original_update = client.update_phone_verification

    async def failing_update(cid: str, **kwargs: Any) -> Any:
        _ = (cid, kwargs)
        raise RuntimeError("Simulated backend HTTP 500")

    client.update_phone_verification = failing_update  # type: ignore[method-assign]
    try:
        failed_task = phone.schedule_caller_utterance("Actually no, my new number is 9988776655")
        try:
            await failed_task
            raise AssertionError("Expected RuntimeError from failing_update")
        except RuntimeError:
            pass
        # Non-phone turn afterward must NOT clear the unresolved sync failure.
        await phone.handle_caller_utterance("Please book the morning slot")
        assert phone.has_sync_failure is True

        book_res = await executor.execute_book_appointment(
            arguments={
                "caller_phone": "+919876543210",
                "doctor_id": doctor.id,
                "slot_id": slot.id,
                "patient_name": "Stale Blocker",
                "reason_for_visit": "Follow up",
            },
            tool_call_id="f02-fail-closed-book",
        )
        assert book_res["ok"] is False
        assert book_res["error_code"] == "PHONE_VERIFICATION_SYNC_FAILED"

        cancel_res = await executor.execute_cancel_appointment(
            arguments={"caller_phone": "+919876543210"},
            tool_call_id="f02-fail-closed-cancel",
        )
        assert cancel_res["ok"] is False
        assert cancel_res["error_code"] == "PHONE_VERIFICATION_SYNC_FAILED"
    finally:
        client.update_phone_verification = original_update  # type: ignore[method-assign]
        await phone.close()


async def test_f02_rapid_consecutive_turns_preserve_agent_then_caller_order(
    real_api_backend: dict[str, Any],
) -> None:
    from pipecat.frames.frames import LLMContextUserTurnFrame
    from pipecat.processors.frame_processor import FrameDirection
    from pipecat.utils.time import time_now_iso8601

    from medicall_voice.phone.coordinator import PhoneVerificationCoordinator
    from medicall_voice.pipeline.phone_gate import PhoneVerificationGateProcessor

    client, _ = _f02_client_and_db(real_api_backend)
    call = await client.create_call()
    phone = PhoneVerificationCoordinator(call_id=call.id, backend_client=client)
    await phone.handle_caller_utterance("My mobile number is 9876543210")
    assert phone.snapshot.verification_status == "AWAITING_REPETITION"

    action_order: list[str] = []
    agent_entered = asyncio.Event()
    allow_agent_finish = asyncio.Event()
    original_update = client.update_phone_verification

    async def ordered_update(cid: str, **kwargs: Any) -> Any:
        action = str(kwargs.get("action"))
        if action == "VERIFY_REPETITION":
            agent_entered.set()
            await allow_agent_finish.wait()
        action_order.append(action)
        return await original_update(cid, **kwargs)

    client.update_phone_verification = ordered_update  # type: ignore[method-assign]
    gate = PhoneVerificationGateProcessor(call_id=call.id, phone_coordinator=phone)
    try:
        phone.schedule_agent_utterance("Repeating +91 9876543210, is that correct?")
        await asyncio.wait_for(agent_entered.wait(), timeout=2.0)

        caller_turn_task = asyncio.create_task(
            gate.process_frame(
                LLMContextUserTurnFrame(
                    text="Yes, that is correct",
                    timestamp=time_now_iso8601(),
                ),
                FrameDirection.DOWNSTREAM,
            )
        )
        for _ in range(10):
            await asyncio.sleep(0)
            assert not caller_turn_task.done()

        allow_agent_finish.set()
        await asyncio.wait_for(caller_turn_task, timeout=2.0)
        assert action_order == ["VERIFY_REPETITION", "CONFIRM_CALLER"]
        assert phone.is_confirmed is True
        assert phone.verified_phone_e164 == "+919876543210"
    finally:
        allow_agent_finish.set()
        client.update_phone_verification = original_update  # type: ignore[method-assign]
        await phone.close()


async def test_f02_session_shutdown_and_timeout_fail_closed_with_zero_leaked_tasks(
    real_api_backend: dict[str, Any],
) -> None:
    from medicall_voice.errors import PhoneVerificationSyncError
    from medicall_voice.phone.coordinator import PhoneVerificationCoordinator

    client, _ = _f02_client_and_db(real_api_backend)

    # Case A: Shutdown while background sync is pending cancels cleanly with zero leaked tasks.
    call_shutdown = await client.create_call()
    phone_shutdown = PhoneVerificationCoordinator(call_id=call_shutdown.id, backend_client=client)
    await phone_shutdown.handle_caller_utterance("9876543210")
    await phone_shutdown.handle_agent_utterance("Confirm +91 9876543210?")

    started_a = asyncio.Event()
    blocker_a = asyncio.Event()
    original_update = client.update_phone_verification

    async def blocked_update_a(cid: str, **kwargs: Any) -> Any:
        _ = (cid, kwargs)
        started_a.set()
        await blocker_a.wait()
        raise AssertionError("should be cancelled before unblocking")

    client.update_phone_verification = blocked_update_a  # type: ignore[method-assign]
    try:
        pending_task = phone_shutdown.schedule_caller_utterance("Yes")
        await asyncio.wait_for(started_a.wait(), timeout=2.0)
        await phone_shutdown.close()
        assert pending_task.done()
        assert not phone_shutdown._pending_tasks
        assert not phone_shutdown._pending_turn_tokens

        try:
            await phone_shutdown.wait_until_synced(timeout_secs=0.1)
            raise AssertionError("Expected PhoneVerificationSyncError after shutdown")
        except PhoneVerificationSyncError as exc:
            assert exc.retryable is False
    finally:
        blocker_a.set()
        client.update_phone_verification = original_update  # type: ignore[method-assign]

    # Case B: Timeout leaves verification state stale and wait_until_synced raises explicitly.
    call_timeout = await client.create_call()
    phone_timeout = PhoneVerificationCoordinator(call_id=call_timeout.id, backend_client=client)
    await phone_timeout.handle_caller_utterance("9876543210")
    await phone_timeout.handle_agent_utterance("Confirm +91 9876543210?")

    started_b = asyncio.Event()
    blocker_b = asyncio.Event()

    async def blocked_update_b(cid: str, **kwargs: Any) -> Any:
        started_b.set()
        await blocker_b.wait()
        return await original_update(cid, **kwargs)

    client.update_phone_verification = blocked_update_b  # type: ignore[method-assign]
    try:
        phone_timeout.schedule_caller_utterance("Yes")
        await asyncio.wait_for(started_b.wait(), timeout=2.0)
        try:
            await phone_timeout.wait_until_synced(timeout_secs=0.01)
            raise AssertionError("Expected PhoneVerificationSyncError on sync timeout")
        except PhoneVerificationSyncError as exc:
            assert exc.retryable is True
        assert phone_timeout.has_sync_failure is True
    finally:
        blocker_b.set()
        client.update_phone_verification = original_update  # type: ignore[method-assign]
        await phone_timeout.close()


class _Round2DownstreamSpy(FrameProcessor):
    """Captures frames forwarded past PhoneVerificationGateProcessor deterministically."""

    def __init__(self) -> None:
        super().__init__()
        self.started = asyncio.Event()
        self.frames: list[Frame] = []
        self.interruption_seen = asyncio.Event()
        self.context_seen = asyncio.Event()

    async def process_frame(self, frame: Frame, direction: FrameDirection) -> None:
        from pipecat.frames.frames import StartFrame

        await super().process_frame(frame, direction)
        self.frames.append(frame)
        if isinstance(frame, StartFrame):
            self.started.set()
        elif isinstance(frame, InterruptionFrame):
            self.interruption_seen.set()
        elif isinstance(frame, LLMContextFrame):
            self.context_seen.set()
        await self.push_frame(frame, direction)


async def _pick_first_available_doctor_slot(session_factory: Any) -> tuple[str, str]:
    from sqlalchemy import select

    from medicall_api.db.models import Doctor, DoctorSlot, SlotStatus

    async with session_factory() as db:
        doctor = (await db.execute(select(Doctor).order_by(Doctor.full_name))).scalars().first()
        assert doctor is not None
        slot = (
            (
                await db.execute(
                    select(DoctorSlot)
                    .where(
                        DoctorSlot.doctor_id == doctor.id,
                        DoctorSlot.status == SlotStatus.AVAILABLE,
                    )
                    .order_by(DoctorSlot.start_at_utc)
                )
            )
            .scalars()
            .first()
        )
        assert slot is not None
        return doctor.id, slot.id


async def _verify_phone_via_coordinator(phone: PhoneVerificationCoordinator, digits: str) -> None:
    await phone.handle_caller_utterance(f"My number is {digits}")
    await phone.handle_agent_utterance(f"I heard {digits}. Is that correct?")
    await phone.handle_caller_utterance("Yes, that is correct")
    assert phone.is_confirmed is True


async def test_f02_r2_defect_a_verified_caller_interrupted_on_non_phone_turn_books(
    real_api_backend: dict[str, Any],
) -> None:
    from pipecat.frames.frames import LLMContextUserTurnFrame
    from pipecat.pipeline.pipeline import Pipeline
    from pipecat.pipeline.worker import PipelineWorker
    from pipecat.workers.runner import WorkerRunner

    from medicall_voice.pipeline.observers import AgentStateObserver
    from medicall_voice.pipeline.phone_gate import PhoneVerificationGateProcessor
    from medicall_voice.tools.handlers import AppointmentToolExecutor

    client, session_factory = _f02_client_and_db(real_api_backend)
    doctor_id, slot_id = await _pick_first_available_doctor_slot(session_factory)
    call = await client.create_call()
    phone = PhoneVerificationCoordinator(call_id=call.id, backend_client=client)
    await _verify_phone_via_coordinator(phone, "9876543210")

    observer = AgentStateObserver(call_id=call.id, backend_client=client, phone_coordinator=phone)
    observer.start()
    gate = PhoneVerificationGateProcessor(
        call_id=call.id,
        phone_coordinator=phone,
        observer=observer,
    )
    spy = _Round2DownstreamSpy()
    pipeline = Pipeline([gate, spy])
    task = PipelineWorker(pipeline)
    runner = WorkerRunner(handle_sigint=False, handle_sigterm=False)
    await runner.add_workers(task)
    run_task = asyncio.create_task(runner.run())

    entered_sync = asyncio.Event()
    orig_sync = phone.sync_caller_utterance

    async def pause_before_completion(
        utterance: str,
        *,
        turn_token: int | None = None,
        timeout_secs: float = 5.0,
    ) -> Any:
        entered_sync.set()
        # Hold the coordinator lock around non-phone sync or yield before internal lock.
        await asyncio.Future()  # Cancelled deterministically when InterruptionFrame arrives.
        return await orig_sync(utterance, turn_token=turn_token, timeout_secs=timeout_secs)

    # Acquire lock externally so _handle_caller_utterance_internal suspends before any mutation.
    _ = pause_before_completion
    await phone._lock.acquire()
    try:
        await asyncio.wait_for(spy.started.wait(), timeout=2.0)

        turn_entered = asyncio.Event()
        orig_internal = phone._handle_caller_utterance_internal

        async def signaled_internal(
            utterance: str,
            *,
            turn_token: int | None = None,
        ) -> Any:
            turn_entered.set()
            return await orig_internal(utterance, turn_token=turn_token)

        phone._handle_caller_utterance_internal = signaled_internal  # type: ignore[method-assign]
        await task.queue_frame(
            LLMContextUserTurnFrame(
                text="Check Dr. Sharma slots please",
                timestamp="2026-01-01T00:00:10Z",
            )
        )
        await asyncio.wait_for(turn_entered.wait(), timeout=2.0)
        await task.queue_frame(InterruptionFrame())
        await asyncio.wait_for(spy.interruption_seen.wait(), timeout=2.0)
        phone._lock.release()

        await phone.wait_until_synced(timeout_secs=2.0)
        assert phone.has_sync_failure is False
        assert phone.sync_error is None
        assert phone.is_confirmed is True

        executor = AppointmentToolExecutor(
            call_id=call.id,
            backend_client=client,
            phone_coordinator=phone,
        )
        book_res = await executor.execute_book_appointment(
            arguments={
                "caller_phone": "+919876543210",
                "doctor_id": doctor_id,
                "slot_id": slot_id,
                "patient_name": "Asha Nair",
                "reason_for_visit": "Follow up",
            },
            tool_call_id="r2-a1-book",
        )
        assert book_res["ok"] is True
        assert book_res["status"] == "BOOKED"
    finally:
        if phone._lock.locked():
            phone._lock.release()
        await task.queue_frame(EndFrame())
        await asyncio.wait_for(run_task, timeout=5.0)
        await observer.stop_and_drain(timeout_secs=2.0)
        await phone.close()


async def test_f02_r2_defect_a_interrupted_confirm_blocks_booking_and_followup_recovers(
    real_api_backend: dict[str, Any],
) -> None:
    from pipecat.frames.frames import LLMContextUserTurnFrame
    from pipecat.pipeline.pipeline import Pipeline
    from pipecat.pipeline.worker import PipelineWorker
    from pipecat.workers.runner import WorkerRunner

    from medicall_voice.errors import PhoneVerificationSyncError
    from medicall_voice.pipeline.observers import AgentStateObserver
    from medicall_voice.pipeline.phone_gate import PhoneVerificationGateProcessor
    from medicall_voice.tools.handlers import AppointmentToolExecutor

    client, session_factory = _f02_client_and_db(real_api_backend)
    doctor_id, slot_id = await _pick_first_available_doctor_slot(session_factory)
    call = await client.create_call()
    phone = PhoneVerificationCoordinator(call_id=call.id, backend_client=client)
    await phone.handle_caller_utterance("My number is 9876543210")
    await phone.handle_agent_utterance("I heard +91 9876543210. Correct?")

    observer = AgentStateObserver(call_id=call.id, backend_client=client, phone_coordinator=phone)
    observer.start()
    gate = PhoneVerificationGateProcessor(
        call_id=call.id,
        phone_coordinator=phone,
        observer=observer,
    )
    spy = _Round2DownstreamSpy()
    pipeline = Pipeline([gate, spy])
    task = PipelineWorker(pipeline)
    runner = WorkerRunner(handle_sigint=False, handle_sigterm=False)
    await runner.add_workers(task)
    run_task = asyncio.create_task(runner.run())

    confirm_in_flight = asyncio.Event()
    unblock_http = asyncio.Event()
    orig_update = client.update_phone_verification

    async def server_committed_but_client_interrupted(cid: str, **kwargs: Any) -> Any:
        # Persist VERIFIED on backend DB first, then pause response reading until interrupted.
        result = await orig_update(cid, **kwargs)
        confirm_in_flight.set()
        await unblock_http.wait()
        return result

    client.update_phone_verification = server_committed_but_client_interrupted  # type: ignore[method-assign]
    try:
        await asyncio.wait_for(spy.started.wait(), timeout=2.0)
        await task.queue_frame(
            LLMContextUserTurnFrame(
                text="Yes, confirm it",
                timestamp="2026-01-01T00:00:20Z",
            )
        )
        await asyncio.wait_for(confirm_in_flight.wait(), timeout=2.0)
        await task.queue_frame(InterruptionFrame())
        await asyncio.wait_for(spy.interruption_seen.wait(), timeout=2.0)

        executor = AppointmentToolExecutor(
            call_id=call.id,
            backend_client=client,
            phone_coordinator=phone,
        )
        blocked_res = await executor.execute_book_appointment(
            arguments={
                "caller_phone": "+919876543210",
                "doctor_id": doctor_id,
                "slot_id": slot_id,
                "patient_name": "Rohan Kulkarni",
                "reason_for_visit": "Consult",
            },
            tool_call_id="r2-a2-blocked",
        )
        assert blocked_res["ok"] is False
        assert blocked_res["error_code"] == "PHONE_VERIFICATION_SYNC_FAILED"
        assert phone.is_confirmed is False
        assert phone.has_sync_failure is True
        assert isinstance(phone.sync_error, PhoneVerificationSyncError)

        # Follow-up confirmation reconciles backend state (409 recovered via GET /calls/{id}).
        client.update_phone_verification = orig_update  # type: ignore[method-assign]
        unblock_http.set()
        from pipecat.frames.frames import LLMContextFrame
        from pipecat.processors.aggregators.llm_context import LLMContext

        spy.context_seen.clear()
        await task.queue_frames(
            [
                LLMContextUserTurnFrame(
                    text="Yes, that is my number",
                    timestamp="2026-01-01T00:00:25Z",
                ),
                LLMContextFrame(
                    context=LLMContext(
                        messages=[{"role": "user", "content": "Yes, that is my number"}]
                    )
                ),
            ]
        )
        await asyncio.wait_for(spy.context_seen.wait(), timeout=2.0)
        await phone.wait_until_synced(timeout_secs=2.0)
        assert phone.has_sync_failure is False
        assert phone.is_confirmed is True

        recovered_res = await executor.execute_book_appointment(
            arguments={
                "caller_phone": "+919876543210",
                "doctor_id": doctor_id,
                "slot_id": slot_id,
                "patient_name": "Rohan Kulkarni",
                "reason_for_visit": "Consult",
            },
            tool_call_id="r2-a3-recovered",
        )
        assert recovered_res["ok"] is True
        assert recovered_res["status"] == "BOOKED"
    finally:
        unblock_http.set()
        client.update_phone_verification = orig_update  # type: ignore[method-assign]
        await task.queue_frame(EndFrame())
        await asyncio.wait_for(run_task, timeout=5.0)
        await observer.stop_and_drain(timeout_secs=2.0)
        await phone.close()


async def test_f02_r2_defect_a_backend_http_500_stays_fail_closed_even_after_interruption(
    real_api_backend: dict[str, Any],
) -> None:
    from pipecat.frames.frames import LLMContextUserTurnFrame
    from pipecat.pipeline.pipeline import Pipeline
    from pipecat.pipeline.worker import PipelineWorker
    from pipecat.workers.runner import WorkerRunner

    from medicall_voice.errors import BackendClientError, VoiceWorkerErrorCode
    from medicall_voice.pipeline.observers import AgentStateObserver
    from medicall_voice.pipeline.phone_gate import PhoneVerificationGateProcessor
    from medicall_voice.tools.handlers import AppointmentToolExecutor

    client, session_factory = _f02_client_and_db(real_api_backend)
    doctor_id, slot_id = await _pick_first_available_doctor_slot(session_factory)
    call = await client.create_call()
    phone = PhoneVerificationCoordinator(call_id=call.id, backend_client=client)
    await phone.handle_caller_utterance("9876543210")
    await phone.handle_agent_utterance("Please confirm 9876543210")

    orig_update = client.update_phone_verification

    async def fail_with_500(cid: str, **kwargs: Any) -> Any:
        _ = (cid, kwargs)
        raise BackendClientError(
            "Internal server error",
            code=VoiceWorkerErrorCode.BACKEND_HTTP_ERROR,
            retryable=True,
            status_code=500,
        )

    client.update_phone_verification = fail_with_500  # type: ignore[method-assign]
    try:
        try:
            await phone.sync_caller_utterance("Yes, confirm it")
            raise AssertionError("Expected PhoneVerificationSyncError after HTTP 500")
        except Exception:
            pass

        observer = AgentStateObserver(
            call_id=call.id, backend_client=client, phone_coordinator=phone
        )
        observer.start()
        gate = PhoneVerificationGateProcessor(
            call_id=call.id,
            phone_coordinator=phone,
            observer=observer,
        )
        spy = _Round2DownstreamSpy()
        pipeline = Pipeline([gate, spy])
        task = PipelineWorker(pipeline)
        runner = WorkerRunner(handle_sigint=False, handle_sigterm=False)
        await runner.add_workers(task)
        run_task = asyncio.create_task(runner.run())
        await phone._lock.acquire()
        try:
            await asyncio.wait_for(spy.started.wait(), timeout=2.0)
            turn_entered = asyncio.Event()
            orig_internal = phone._handle_caller_utterance_internal

            async def signaled_internal(u: str, *, turn_token: int | None = None) -> Any:
                turn_entered.set()
                return await orig_internal(u, turn_token=turn_token)

            phone._handle_caller_utterance_internal = signaled_internal  # type: ignore[method-assign]
            await task.queue_frame(
                LLMContextUserTurnFrame(
                    text="Check Dr. Sharma availability",
                    timestamp="2026-01-01T00:00:30Z",
                )
            )
            await asyncio.wait_for(turn_entered.wait(), timeout=2.0)
            await task.queue_frame(InterruptionFrame())
            await asyncio.wait_for(spy.interruption_seen.wait(), timeout=2.0)
            phone._lock.release()

            # A subsequent interrupted non-phone turn must NEVER clear the earlier HTTP 500 failure.
            executor = AppointmentToolExecutor(
                call_id=call.id,
                backend_client=client,
                phone_coordinator=phone,
            )
            res = await executor.execute_book_appointment(
                arguments={
                    "caller_phone": "+919876543210",
                    "doctor_id": doctor_id,
                    "slot_id": slot_id,
                    "patient_name": "Test Caller",
                    "reason_for_visit": "Consult",
                },
                tool_call_id="r2-a4-500-fail-closed",
            )
            assert phone.has_sync_failure is True
            assert res["ok"] is False
            assert res["error_code"] == "PHONE_VERIFICATION_SYNC_FAILED"
        finally:
            if phone._lock.locked():
                phone._lock.release()
            await task.queue_frame(EndFrame())
            await asyncio.wait_for(run_task, timeout=5.0)
            await observer.stop_and_drain(timeout_secs=2.0)
    finally:
        client.update_phone_verification = orig_update  # type: ignore[method-assign]
        await phone.close()


async def test_f02_r2_defect_a_older_interrupted_turn_cannot_overwrite_newer_decision(
    real_api_backend: dict[str, Any],
) -> None:
    from medicall_voice.clients.backend_client import PhoneVerificationResult

    client, _ = _f02_client_and_db(real_api_backend)
    call = await client.create_call()
    phone = PhoneVerificationCoordinator(call_id=call.id, backend_client=client)
    await phone.handle_caller_utterance("9876543210")
    await phone.handle_agent_utterance("Please confirm 9876543210")

    old_token = phone.begin_caller_turn()
    phone.mark_turn_interrupted(old_token, pipeline_interrupted=False)

    # Newer decision rejects the number (and clears snapshot candidate/verified).
    await phone.handle_caller_utterance("No, that is wrong")
    assert phone.snapshot.verification_status == "REJECTED"
    assert phone.is_confirmed is False

    # Late completion from older interrupted token attempting to apply VERIFIED must be refused.
    stale_verified = PhoneVerificationResult(
        call_id=call.id,
        verification_status="VERIFIED",
        phone_confirmed=True,
        caller_phone_masked="+91XXXXXX3210",
        ambiguous=False,
        message="late response",
    )
    applied = phone._apply_backend_result(
        stale_verified,
        candidate_e164="+919876543210",
        turn_token=old_token,
    )
    assert applied is False
    assert phone.snapshot.verification_status == "REJECTED"
    assert phone.is_confirmed is False

    # Also verify pre-HTTP guard aborts stale token cleanly inside internal handler.
    snapshot_after, transitioned = await phone._handle_caller_utterance_internal(
        "9111122222",
        turn_token=old_token,
    )
    assert transitioned is False
    assert snapshot_after.verification_status == "REJECTED"
    await phone.close()


async def test_f02_r2_defect_b_duplicate_stt_frames_no_jam_and_rapid_identical_turns(
    real_api_backend: dict[str, Any],
) -> None:
    from pipecat.frames.frames import (
        LLMContextFrame,
        LLMContextUserTurnFrame,
        TranscriptionFrame,
        UserStartedSpeakingFrame,
        UserStoppedSpeakingFrame,
    )
    from pipecat.pipeline.pipeline import Pipeline
    from pipecat.pipeline.worker import PipelineWorker
    from pipecat.processors.aggregators.llm_context import LLMContext
    from pipecat.processors.aggregators.llm_response_universal import (
        LLMContextAggregatorPair,
        LLMUserAggregatorParams,
    )
    from pipecat.turns.user_turn_strategies import ExternalUserTurnStrategies
    from pipecat.workers.runner import WorkerRunner

    from medicall_voice.pipeline.observers import AgentStateObserver
    from medicall_voice.pipeline.phone_gate import PhoneVerificationGateProcessor

    client, _ = _f02_client_and_db(real_api_backend)
    call = await client.create_call()
    phone = PhoneVerificationCoordinator(call_id=call.id, backend_client=client)
    observer = AgentStateObserver(call_id=call.id, backend_client=client, phone_coordinator=phone)
    observer.start()

    scheduled_inputs: list[str] = []
    orig_schedule = phone.schedule_caller_utterance

    def spy_schedule(utterance: str) -> Any:
        scheduled_inputs.append(utterance)
        return orig_schedule(utterance)

    phone.schedule_caller_utterance = spy_schedule  # type: ignore[method-assign]

    sync_calls: list[str] = []
    orig_sync = phone.sync_caller_utterance

    async def spy_sync(
        utterance: str,
        *,
        turn_token: int | None = None,
        timeout_secs: float = 5.0,
    ) -> Any:
        sync_calls.append(utterance)
        return await orig_sync(utterance, turn_token=turn_token, timeout_secs=timeout_secs)

    phone.sync_caller_utterance = spy_sync  # type: ignore[method-assign]

    context = LLMContext(messages=[{"role": "system", "content": "Receptionist"}])
    pair = LLMContextAggregatorPair(
        context,
        user_params=LLMUserAggregatorParams(user_turn_strategies=ExternalUserTurnStrategies()),
    )
    user_agg = pair.user()
    turn_stopped_events: list[asyncio.Event] = []

    async def on_user_turn_stopped(_agg: Any, _strategy: Any, msg: Any) -> None:
        text = getattr(msg, "content", None)
        timestamp = getattr(msg, "timestamp", None)
        await observer.mark_user_turn_stopped(
            text if isinstance(text, str) else None,
            turn_timestamp=timestamp if isinstance(timestamp, str) else None,
        )
        if turn_stopped_events:
            turn_stopped_events[-1].set()

    user_agg.add_event_handler("on_user_turn_stopped", on_user_turn_stopped)

    gate = PhoneVerificationGateProcessor(
        call_id=call.id,
        phone_coordinator=phone,
        observer=observer,
    )
    spy = _Round2DownstreamSpy()
    pipeline = Pipeline([user_agg, gate, spy])
    task = PipelineWorker(pipeline)
    runner = WorkerRunner(handle_sigint=False, handle_sigterm=False)
    await runner.add_workers(task)
    run_task = asyncio.create_task(runner.run())
    try:
        await asyncio.wait_for(spy.started.wait(), timeout=2.0)

        # Turn 1: Consecutive identical TranscriptionFrames ("my number is 9876543210").
        t1_done = asyncio.Event()
        turn_stopped_events.append(t1_done)
        await task.queue_frames(
            [
                UserStartedSpeakingFrame(),
                TranscriptionFrame(
                    text="my number is 9876543210",
                    user_id="caller",
                    timestamp="2026-01-01T00:01:01Z",
                ),
                TranscriptionFrame(
                    text="my number is 9876543210",
                    user_id="caller",
                    timestamp="2026-01-01T00:01:02Z",
                ),
                UserStoppedSpeakingFrame(),
            ]
        )
        await asyncio.wait_for(t1_done.wait(), timeout=2.0)
        spy.context_seen.clear()
        await task.queue_frame(LLMContextFrame(context=context))
        await asyncio.wait_for(spy.context_seen.wait(), timeout=2.0)
        await phone.wait_until_synced(timeout_secs=2.0)
        assert not observer._gate_synced_turns
        assert len(sync_calls) + len(scheduled_inputs) == 1
        assert phone.snapshot.verification_status == "AWAITING_REPETITION"

        # Agent repeats number -> AWAITING_CALLER_CONFIRMATION.
        await phone.handle_agent_utterance("Please confirm +91 9876543210.")
        assert phone.snapshot.verification_status == "AWAITING_CALLER_CONFIRMATION"

        # Turn 2: Follow-up confirmation flows cleanly with zero head-of-line jam.
        t2_done = asyncio.Event()
        turn_stopped_events.append(t2_done)
        sync_before_t2 = len(sync_calls)
        sched_before_t2 = len(scheduled_inputs)
        await task.queue_frames(
            [
                UserStartedSpeakingFrame(),
                TranscriptionFrame(
                    text="Yes, that is correct",
                    user_id="caller",
                    timestamp="2026-01-01T00:01:05Z",
                ),
                UserStoppedSpeakingFrame(),
            ]
        )
        await asyncio.wait_for(t2_done.wait(), timeout=2.0)
        spy.context_seen.clear()
        await task.queue_frame(LLMContextFrame(context=context))
        await asyncio.wait_for(spy.context_seen.wait(), timeout=2.0)
        await phone.wait_until_synced(timeout_secs=2.0)
        assert not observer._gate_synced_turns
        assert (len(sync_calls) - sync_before_t2) + (len(scheduled_inputs) - sched_before_t2) == 1
        assert phone.is_confirmed is True

        # Explicit Gate-before-Stop Order A test for doubled STT context vs collapsed observer text:
        sched_before_order_a = len(scheduled_inputs)
        await observer.on_push_frame(
            type(
                "_DummyPush",
                (),
                {
                    "frame": TranscriptionFrame(
                        text="my number is 9876543210",
                        user_id="caller",
                        timestamp="2026-01-01T00:01:08Z",
                    )
                },
            )()
        )
        await observer.on_push_frame(
            type(
                "_DummyPush",
                (),
                {
                    "frame": TranscriptionFrame(
                        text="my number is 9876543210",
                        user_id="caller",
                        timestamp="2026-01-01T00:01:09Z",
                    )
                },
            )()
        )
        observer.mark_phone_turn_synced_by_gate(
            "my number is 9876543210 my number is 9876543210",
            timestamp="2026-01-01T00:01:08Z",
            turn_seq=99,
        )
        await observer.mark_user_turn_stopped(
            "my number is 9876543210 my number is 9876543210",
            turn_timestamp="2026-01-01T00:01:08Z",
        )
        assert not observer._gate_synced_turns
        assert len(scheduled_inputs) == sched_before_order_a

        # Cases 3-6 at coordinator + gate/observer boundary:
        # Case B3: Two separate identical caller turns both execute.
        before_count = len(sync_calls)
        before_sched_b3 = len(scheduled_inputs)
        spy.context_seen.clear()
        await task.queue_frames(
            [
                LLMContextUserTurnFrame(text="Yes", timestamp="2026-01-01T00:01:10Z"),
                LLMContextUserTurnFrame(text="Yes", timestamp="2026-01-01T00:01:12Z"),
                # Case B5: Duplicate frame delivery in same turn synced only once.
                LLMContextUserTurnFrame(text="Yes", timestamp="2026-01-01T00:01:12Z"),
                LLMContextFrame(context=context),
            ]
        )
        await asyncio.wait_for(spy.context_seen.wait(), timeout=2.0)
        await phone.wait_until_synced(timeout_secs=2.0)
        # Case B5: Duplicate stop callback in same turn does not duplicate scheduling or telemetry.
        await observer.mark_user_turn_stopped("Yes", turn_timestamp="2026-01-01T00:01:10Z")
        await observer.mark_user_turn_stopped("Yes", turn_timestamp="2026-01-01T00:01:12Z")
        await observer.mark_user_turn_stopped("Yes", turn_timestamp="2026-01-01T00:01:12Z")
        assert len(sync_calls) == before_count + 2
        assert len(scheduled_inputs) == before_sched_b3
        assert not observer._gate_synced_turns

        # Case B4: Multiple rapid distinct turns remain correlated FIFO.
        observer.mark_phone_turn_synced_by_gate("first turn", timestamp="2026-01-01T00:02:01Z")
        observer.mark_phone_turn_synced_by_gate("second turn", timestamp="2026-01-01T00:02:02Z")
        observer.mark_phone_turn_synced_by_gate("third turn", timestamp="2026-01-01T00:02:03Z")
        await observer.mark_user_turn_stopped("first turn", turn_timestamp="2026-01-01T00:02:01Z")
        await observer.mark_user_turn_stopped("second turn", turn_timestamp="2026-01-01T00:02:02Z")
        await observer.mark_user_turn_stopped("third turn", turn_timestamp="2026-01-01T00:02:03Z")
        assert len(scheduled_inputs) == before_sched_b3
        assert not observer._gate_synced_turns

        # Case B6: Stale unmatched entry followed by valid new turn clears cleanly without jamming.
        observer.mark_phone_turn_synced_by_gate("stale fragment", timestamp="")
        observer.mark_phone_turn_synced_by_gate("valid follow up", timestamp="")
        await observer.mark_user_turn_stopped("valid follow up")
        assert len(scheduled_inputs) == before_sched_b3
        assert not observer._gate_synced_turns
    finally:
        phone.schedule_caller_utterance = orig_schedule  # type: ignore[method-assign]
        phone.sync_caller_utterance = orig_sync  # type: ignore[method-assign]
        await task.queue_frame(EndFrame())
        await asyncio.wait_for(run_task, timeout=5.0)
        await observer.stop_and_drain(timeout_secs=2.0)
        await phone.close()


async def test_f02_r2_defect_c_speculation_frames_ignored_while_committed_turn_syncs(
    real_api_backend: dict[str, Any],
) -> None:
    from pipecat.frames.frames import LLMContextFrame, LLMContextUserTurnFrame
    from pipecat.pipeline.pipeline import Pipeline
    from pipecat.pipeline.worker import PipelineWorker
    from pipecat.processors.aggregators.llm_context import LLMContext
    from pipecat.workers.runner import WorkerRunner

    from medicall_voice.pipeline.observers import AgentStateObserver
    from medicall_voice.pipeline.phone_gate import PhoneVerificationGateProcessor
    from medicall_voice.tools.handlers import AppointmentToolExecutor

    client, session_factory = _f02_client_and_db(real_api_backend)
    doctor_id, slot_id = await _pick_first_available_doctor_slot(session_factory)
    call = await client.create_call()
    phone = PhoneVerificationCoordinator(call_id=call.id, backend_client=client)
    await phone.handle_caller_utterance("My mobile number is 9876543210")
    await phone.handle_agent_utterance("Did you say +91 9876543210?")
    assert phone.snapshot.verification_status == "AWAITING_CALLER_CONFIRMATION"

    observer = AgentStateObserver(call_id=call.id, backend_client=client, phone_coordinator=phone)
    observer.start()

    confirm_calls = 0
    orig_update = client.update_phone_verification

    async def count_confirm(cid: str, **kwargs: Any) -> Any:
        nonlocal confirm_calls
        if kwargs.get("action") == "CONFIRM_CALLER":
            confirm_calls += 1
        return await orig_update(cid, **kwargs)

    client.update_phone_verification = count_confirm  # type: ignore[method-assign]

    wait_calls = 0
    orig_wait = phone.wait_until_synced

    async def count_wait(*, timeout_secs: float = 5.0) -> None:
        nonlocal wait_calls
        wait_calls += 1
        await orig_wait(timeout_secs=timeout_secs)

    phone.wait_until_synced = count_wait  # type: ignore[method-assign]

    scheduled_inputs: list[str] = []
    orig_schedule = phone.schedule_caller_utterance

    def spy_schedule(utterance: str) -> Any:
        scheduled_inputs.append(utterance)
        return orig_schedule(utterance)

    phone.schedule_caller_utterance = spy_schedule  # type: ignore[method-assign]

    gate = PhoneVerificationGateProcessor(
        call_id=call.id,
        phone_coordinator=phone,
        observer=observer,
    )
    spy = _Round2DownstreamSpy()
    pipeline = Pipeline([gate, spy])
    task = PipelineWorker(pipeline)
    runner = WorkerRunner(handle_sigint=False, handle_sigterm=False)
    await runner.add_workers(task)
    run_task = asyncio.create_task(runner.run())
    try:
        await asyncio.wait_for(spy.started.wait(), timeout=2.0)

        # Case C1 + C2 + C3 + C5: Speculative turn & context frames are forwarded without sync.
        ctx = LLMContext(messages=[{"role": "user", "content": "Yes, confirm it"}])
        await task.queue_frames(
            [
                LLMContextUserTurnFrame(
                    text="Yes, confirm it",
                    timestamp="2026-01-01T00:03:00Z",
                    speculation=True,
                ),
                LLMContextFrame(context=ctx, speculation=True),
            ]
        )
        await asyncio.wait_for(spy.context_seen.wait(), timeout=2.0)

        assert confirm_calls == 0
        assert wait_calls == 0
        assert phone.is_confirmed is False
        assert phone.snapshot.verification_status == "AWAITING_CALLER_CONFIRMATION"
        assert not observer._gate_synced_turns

        executor = AppointmentToolExecutor(
            call_id=call.id,
            backend_client=client,
            phone_coordinator=phone,
        )
        blocked = await executor.execute_book_appointment(
            arguments={
                "caller_phone": "+919876543210",
                "doctor_id": doctor_id,
                "slot_id": slot_id,
                "patient_name": "Neha Rao",
                "reason_for_visit": "Consult",
            },
            tool_call_id="r2-c-speculative-blocked",
        )
        assert blocked["ok"] is False
        assert blocked["error_code"] == "PHONE_CONFIRMATION_REQUIRED"

        # Case C4 + C5: Committed frame confirms once, no duplicate sync when turn stops.
        spy.context_seen.clear()
        wait_before_committed = wait_calls
        await task.queue_frames(
            [
                LLMContextUserTurnFrame(
                    text="Yes, confirm it",
                    timestamp="2026-01-01T00:03:01Z",
                    speculation=False,
                ),
                LLMContextFrame(context=ctx, speculation=False),
            ]
        )
        await asyncio.wait_for(spy.context_seen.wait(), timeout=2.0)
        await observer.mark_user_turn_stopped(
            "Yes, confirm it",
            turn_timestamp="2026-01-01T00:03:01Z",
        )

        assert confirm_calls == 1
        assert wait_calls == wait_before_committed + 1
        assert phone.is_confirmed is True
        assert phone.snapshot.verification_status == "VERIFIED"
        assert scheduled_inputs == []
        assert not observer._gate_synced_turns

        booked = await executor.execute_book_appointment(
            arguments={
                "caller_phone": "+919876543210",
                "doctor_id": doctor_id,
                "slot_id": slot_id,
                "patient_name": "Neha Rao",
                "reason_for_visit": "Consult",
            },
            tool_call_id="r2-c-committed-booked",
        )
        assert booked["ok"] is True
        assert booked["status"] == "BOOKED"
    finally:
        client.update_phone_verification = orig_update  # type: ignore[method-assign]
        phone.wait_until_synced = orig_wait  # type: ignore[method-assign]
        phone.schedule_caller_utterance = orig_schedule  # type: ignore[method-assign]
        await task.queue_frame(EndFrame())
        await asyncio.wait_for(run_task, timeout=5.0)
        await observer.stop_and_drain(timeout_secs=2.0)
        await phone.close()


async def test_f02_r2_defect_a_reject_recovery_and_close_fails_closed(
    real_api_backend: dict[str, Any],
) -> None:
    from pipecat.frames.frames import LLMContextFrame, LLMContextUserTurnFrame
    from pipecat.pipeline.pipeline import Pipeline
    from pipecat.pipeline.worker import PipelineWorker
    from pipecat.processors.aggregators.llm_context import LLMContext
    from pipecat.workers.runner import WorkerRunner

    from medicall_voice.errors import PhoneVerificationSyncError
    from medicall_voice.pipeline.phone_gate import PhoneVerificationGateProcessor

    client, _ = _f02_client_and_db(real_api_backend)

    # Case 1: Server already moved to VERIFIED during interrupted CONFIRM, then caller rejects.
    call_reject = await client.create_call()
    phone_reject = PhoneVerificationCoordinator(call_id=call_reject.id, backend_client=client)
    await phone_reject.handle_caller_utterance("9876543210")
    await phone_reject.handle_agent_utterance("Please confirm +91 9876543210.")

    confirm_started = asyncio.Event()
    unblock = asyncio.Event()
    orig_update = client.update_phone_verification

    async def commit_then_block(cid: str, **kwargs: Any) -> Any:
        res = await orig_update(cid, **kwargs)
        confirm_started.set()
        await unblock.wait()
        return res

    client.update_phone_verification = commit_then_block  # type: ignore[method-assign]
    gate = PhoneVerificationGateProcessor(call_id=call_reject.id, phone_coordinator=phone_reject)
    spy = _Round2DownstreamSpy()
    task = PipelineWorker(Pipeline([gate, spy]))
    runner = WorkerRunner(handle_sigint=False, handle_sigterm=False)
    await runner.add_workers(task)
    run_task = asyncio.create_task(runner.run())
    try:
        await asyncio.wait_for(spy.started.wait(), timeout=2.0)
        await task.queue_frame(
            LLMContextUserTurnFrame(text="Yes, confirm it", timestamp="2026-01-01T00:04:01Z")
        )
        await asyncio.wait_for(confirm_started.wait(), timeout=2.0)
        await task.queue_frame(InterruptionFrame())
        await asyncio.wait_for(spy.interruption_seen.wait(), timeout=2.0)

        client.update_phone_verification = orig_update  # type: ignore[method-assign]
        unblock.set()
        spy.context_seen.clear()
        await task.queue_frames(
            [
                LLMContextUserTurnFrame(
                    text="No, that is wrong",
                    timestamp="2026-01-01T00:04:05Z",
                ),
                LLMContextFrame(context=LLMContext(messages=[{"role": "user", "content": "No"}])),
            ]
        )
        await asyncio.wait_for(spy.context_seen.wait(), timeout=2.0)
        await phone_reject.wait_until_synced(timeout_secs=2.0)
        assert phone_reject.has_sync_failure is False
        assert phone_reject.is_confirmed is False
        assert phone_reject.snapshot.verification_status == "NOT_PROVIDED"
    finally:
        unblock.set()
        client.update_phone_verification = orig_update  # type: ignore[method-assign]
        await task.queue_frame(EndFrame())
        await asyncio.wait_for(run_task, timeout=5.0)
        await phone_reject.close()

    # Case 2: close() while non-phone sync is pending fails closed (non-retryable).
    call_close = await client.create_call()
    phone_close = PhoneVerificationCoordinator(call_id=call_close.id, backend_client=client)
    entered = asyncio.Event()
    orig_internal = phone_close._handle_caller_utterance_internal

    async def slow_internal(utterance: str, *, turn_token: int | None = None) -> Any:
        entered.set()
        await asyncio.Future()
        return await orig_internal(utterance, turn_token=turn_token)

    phone_close._handle_caller_utterance_internal = slow_internal  # type: ignore[method-assign]
    pending_bg = phone_close.schedule_caller_utterance("Check Dr. Sharma slots")
    await asyncio.wait_for(entered.wait(), timeout=2.0)
    await phone_close.close()
    assert pending_bg.done()
    assert phone_close.has_sync_failure is True
    try:
        await phone_close.wait_until_synced(timeout_secs=0.2)
        raise AssertionError("Expected PhoneVerificationSyncError after close()")
    except PhoneVerificationSyncError as exc:
        assert exc.retryable is False


async def test_resilient_elevenlabs_stt_absorbs_transient_drop_and_reports_permanent_error() -> (
    None
):
    from pipecat.services.elevenlabs.stt import CommitStrategy, ElevenLabsRealtimeSTTSettings
    from websockets.exceptions import ConnectionClosedError
    from websockets.protocol import State

    class _FailingSendWS:
        def __init__(self, exc: Exception) -> None:
            self.state = State.OPEN
            self.closed = False
            self._exc = exc

        async def send(self, _data: str) -> None:
            raise self._exc

        async def close(self) -> None:
            self.closed = True
            self.state = State.CLOSED

    stt = ResilientElevenLabsRealtimeSTTService(
        api_key="test-key",
        commit_strategy=CommitStrategy.MANUAL,
        reconnect_backoff_min_wait=1.0,
        reconnect_backoff_max_wait=5.0,
        ws_send_timeout=8.0,
        settings=ElevenLabsRealtimeSTTSettings(model="scribe_v2_realtime", language="en"),
    )
    pushed_errors: list[ErrorFrame] = []

    async def _capture_push(
        frame: Frame, direction: FrameDirection = FrameDirection.UPSTREAM
    ) -> None:
        if isinstance(frame, ErrorFrame):
            pushed_errors.append(frame)

    stt.push_frame = _capture_push  # type: ignore[method-assign]

    # 1. Transient ConnectionClosedError while reconnect_on_error=True & usable -> absorbed cleanly.
    ws_closed = _FailingSendWS(ConnectionClosedError(None, None))
    stt._websocket = ws_closed  # type: ignore[assignment]
    frames_transient = [frame async for frame in stt.run_stt(b"\x00\x00")]
    assert not any(isinstance(f, ErrorFrame) for f in frames_transient)
    assert pushed_errors == []

    # 2. TimeoutError on open socket closes stale socket so receive loop reconnects.
    ws_timeout = _FailingSendWS(TimeoutError("send stalled"))
    stt._websocket = ws_timeout  # type: ignore[assignment]
    frames_timeout = [frame async for frame in stt.run_stt(b"\x00\x00")]
    assert ws_timeout.closed is True
    assert not any(isinstance(f, ErrorFrame) for f in frames_timeout)
    assert pushed_errors == []

    # 3. Unusable service emits permanent ErrorFrame upstream via push_error().
    stt._is_usable = False
    stt._websocket = _FailingSendWS(ConnectionClosedError(None, None))  # type: ignore[assignment]
    _ = [frame async for frame in stt.run_stt(b"\x00\x00")]
    assert len(pushed_errors) == 1
    assert "ElevenLabs Realtime STT error:" in pushed_errors[0].error


def test_gemini3_thinking_config_omitted_while_gemini25_keeps_budget(
    configured_voice_settings: VoiceWorkerSettings,
    real_backend_client: BackendApiClient,
) -> None:
    g3_settings = configured_voice_settings.model_copy(update={"gemini_model": "gemini-3.6-flash"})
    bundle_g3 = build_voice_pipeline(
        call_id="call-g3-check",
        settings=g3_settings,
        backend_client=real_backend_client,
        webrtc_connection=SmallWebRTCConnection(ice_servers=[]),
        stt_override=_PassThroughProcessor(),
        tts_override=_PassThroughProcessor(),
    )
    assert bundle_g3.llm._settings.model == "gemini-3.6-flash"
    assert bundle_g3.llm._settings.thinking is None

    g25_settings = configured_voice_settings.model_copy(
        update={"gemini_model": "gemini-2.5-flash", "gemini_thinking_budget": 0}
    )
    bundle_g25 = build_voice_pipeline(
        call_id="call-g25-check",
        settings=g25_settings,
        backend_client=real_backend_client,
        webrtc_connection=SmallWebRTCConnection(ice_servers=[]),
        stt_override=_PassThroughProcessor(),
        tts_override=_PassThroughProcessor(),
    )
    assert bundle_g25.llm._settings.model == "gemini-2.5-flash"
    assert bundle_g25.llm._settings.thinking.thinking_budget == 0


async def test_pipeline_nonfatal_error_keeps_session_healthy_and_fatal_fails(
    configured_voice_settings: VoiceWorkerSettings,
    real_backend_client: BackendApiClient,
    real_api_backend: dict[str, Any],
) -> None:
    async def _noop_finished(_pc_id: str) -> None:
        return None

    # Non-fatal ErrorFrame should NOT set _terminal_status = "FAILED".
    call_ok = await real_backend_client.create_call(pc_id="pc-err-ok", initial_status="ACTIVE")
    bundle_ok = build_voice_pipeline(
        call_id=call_ok.id,
        settings=configured_voice_settings,
        backend_client=real_backend_client,
        transport_override=_InMemoryTestTransport(),
        stt_override=_PassThroughProcessor(),
        llm_override=_PassThroughProcessor(),
        tts_override=_PassThroughProcessor(),
    )
    runner_ok = CallSessionRunner(
        call_id=call_ok.id,
        pc_id="pc-err-ok",
        bundle=bundle_ok,
        settings=configured_voice_settings,
        backend_client=real_backend_client,
        on_finished=_noop_finished,
    )
    runner_ok.start()
    await asyncio.sleep(0.25)
    await bundle_ok.stt.push_frame(
        ErrorFrame("ElevenLabs Realtime STT error: no close frame received or sent", fatal=False),
        FrameDirection.UPSTREAM,
    )
    await asyncio.sleep(0.1)
    assert runner_ok._terminal_status is None
    await bundle_ok.task.queue_frame(EndFrame())
    await runner_ok.shutdown(terminal_status="COMPLETED", reason="normal_end")

    # Permanent ErrorFrame from an unusable processor MUST fail the session cleanly.
    call_bad = await real_backend_client.create_call(pc_id="pc-err-bad", initial_status="ACTIVE")
    unusable_stt = _PassThroughProcessor()
    unusable_stt._is_usable = False  # type: ignore[attr-defined]

    class _MockProcessor:
        is_usable = False

    bundle_bad = build_voice_pipeline(
        call_id=call_bad.id,
        settings=configured_voice_settings,
        backend_client=real_backend_client,
        transport_override=_InMemoryTestTransport(),
        stt_override=unusable_stt,
        llm_override=_PassThroughProcessor(),
        tts_override=_PassThroughProcessor(),
    )
    runner_bad = CallSessionRunner(
        call_id=call_bad.id,
        pc_id="pc-err-bad",
        bundle=bundle_bad,
        settings=configured_voice_settings,
        backend_client=real_backend_client,
        on_finished=_noop_finished,
    )
    runner_bad.start()
    await asyncio.sleep(0.25)
    await bundle_bad.stt.push_frame(
        ErrorFrame("ElevenLabs permanent auth rejection", processor=_MockProcessor()),  # type: ignore[arg-type]
        FrameDirection.UPSTREAM,
    )
    await asyncio.sleep(0.2)
    assert runner_bad._terminal_status == "FAILED"
    assert "auth rejection" in (runner_bad._disconnect_reason or "")
    await runner_bad.shutdown(terminal_status="FAILED", reason="cleanup")
