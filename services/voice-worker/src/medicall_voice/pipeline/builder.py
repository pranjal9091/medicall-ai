"""Assembles a real-time Pipecat WebRTC -> ElevenLabs STT -> Gemini -> ElevenLabs TTS pipeline."""

from __future__ import annotations

import asyncio
import base64
import contextlib
import json
import logging
from collections.abc import AsyncGenerator, AsyncIterator
from dataclasses import dataclass
from typing import Any, cast

from pipecat.audio.turn.smart_turn.local_smart_turn_v3 import LocalSmartTurnAnalyzerV3
from pipecat.audio.vad.silero import SileroVADAnalyzer
from pipecat.audio.vad.vad_analyzer import VADParams
from pipecat.frames.frames import Frame
from pipecat.pipeline.pipeline import Pipeline
from pipecat.pipeline.worker import PipelineParams, PipelineWorker
from pipecat.processors.aggregators.llm_context import LLMContext
from pipecat.processors.aggregators.llm_response_universal import (
    LLMAssistantAggregator,
    LLMContextAggregatorPair,
    LLMUserAggregator,
    LLMUserAggregatorParams,
)
from pipecat.processors.frame_processor import FrameProcessor
from pipecat.processors.frameworks.rtvi import (
    RTVIFunctionCallReportLevel,
    RTVIObserver,
    RTVIObserverParams,
    RTVIProcessor,
)
from pipecat.services.elevenlabs.stt import (
    CommitStrategy,
    ElevenLabsRealtimeSTTService,
    ElevenLabsRealtimeSTTSettings,
)
from pipecat.services.elevenlabs.tts import ElevenLabsTTSService, ElevenLabsTTSSettings
from pipecat.services.google.llm import (
    GoogleLLMService,
    GoogleLLMSettings,
    GoogleThinkingConfig,
)
from pipecat.transports.base_transport import BaseTransport, TransportParams
from pipecat.transports.smallwebrtc.connection import SmallWebRTCConnection
from pipecat.transports.smallwebrtc.transport import SmallWebRTCTransport
from pipecat.turns.user_start import VADUserTurnStartStrategy
from pipecat.turns.user_stop import TurnAnalyzerUserTurnStopStrategy
from pipecat.turns.user_turn_strategies import UserTurnStrategies
from websockets.exceptions import ConnectionClosed
from websockets.protocol import State

from medicall_voice.clients.backend_client import BackendApiClient
from medicall_voice.config import VoiceWorkerSettings
from medicall_voice.errors import WorkerConfigurationError
from medicall_voice.phone.coordinator import PhoneVerificationCoordinator
from medicall_voice.pipeline.observers import AgentStateObserver
from medicall_voice.pipeline.phone_gate import PhoneVerificationGateProcessor
from medicall_voice.prompts.system_prompt import build_system_prompt
from medicall_voice.tools.handlers import AppointmentToolExecutor
from medicall_voice.tools.schemas import build_appointment_tools_schema

_logger = logging.getLogger(__name__)


class ResilientElevenLabsRealtimeSTTService(ElevenLabsRealtimeSTTService):
    """ElevenLabs Realtime STT service that delegates transient socket drops to auto-reconnect."""

    async def run_stt(self, audio: bytes) -> AsyncGenerator[Frame | None]:
        """Stream PCM audio chunks without emitting spurious errors during socket reconnects."""
        ws = self._websocket
        if ws and ws.state is State.OPEN:
            try:
                audio_base64 = base64.b64encode(audio).decode("utf-8")
                message = {
                    "message_type": "input_audio_chunk",
                    "audio_base_64": audio_base64,
                    "commit": False,
                    "sample_rate": self.send_sample_rate,
                }
                await ws.send(json.dumps(message))
            except (ConnectionClosed, TimeoutError) as exc:
                if self._disconnecting:
                    yield None
                    return
                if self._reconnect_on_error and self.is_usable:
                    _logger.warning(
                        "Transient ElevenLabs Realtime STT socket error; awaiting reconnect: %s",
                        exc,
                    )
                    if ws.state is State.OPEN:
                        with contextlib.suppress(Exception):
                            await ws.close()
                    yield None
                    return
                await self.push_error(
                    error_msg=f"ElevenLabs Realtime STT error: {exc}",
                    exception=exc,
                    force_treat_as_permanent=not self.is_usable,
                )
            except Exception as exc:
                await self.push_error(
                    error_msg=f"ElevenLabs Realtime STT error: {exc}",
                    exception=exc,
                    force_treat_as_permanent=not self.is_usable,
                )

        yield None


_RETRYABLE_STATUS_CODES = frozenset({429, 500, 502, 503, 504})
_RETRYABLE_STATUS_NAMES = frozenset(
    {"UNAVAILABLE", "RESOURCE_EXHAUSTED", "DEADLINE_EXCEEDED", "INTERNAL"}
)
_RETRYABLE_ERROR_MARKERS = (
    "503",
    "502",
    "504",
    "429",
    "service unavailable",
    "high demand",
    "temporarily unavailable",
    "overloaded",
    "rate limit",
    "resource_exhausted",
)


def _is_retryable_llm_exception(exc: BaseException) -> bool:
    """Return True for transient Gemini capacity, rate-limit, or network failures."""
    if isinstance(exc, (TimeoutError, ConnectionError)):
        return True
    code = getattr(exc, "code", None)
    if isinstance(code, int) and code in _RETRYABLE_STATUS_CODES:
        return True
    status_name = str(getattr(exc, "status", "") or "").upper()
    if status_name in _RETRYABLE_STATUS_NAMES:
        return True
    lowered = str(exc).lower()
    return any(marker in lowered for marker in _RETRYABLE_ERROR_MARKERS)


def _format_user_friendly_llm_error(exc: BaseException | None, raw_msg: str) -> str:
    """Translate raw provider exception strings into concise user-facing notices."""
    if exc is not None and _is_retryable_llm_exception(exc):
        return (
            "Temporary AI model capacity delay (503 / high demand). "
            "Automatic retries ran; please repeat your last sentence if needed."
        )
    lowered = raw_msg.lower()
    if any(marker in lowered for marker in ("503", "high demand", "service unavailable")):
        return (
            "Temporary AI model capacity delay (503 / high demand). "
            "Automatic retries ran; please repeat your last sentence if needed."
        )
    return raw_msg


class ResilientGoogleLLMService(GoogleLLMService):
    """Google Gemini LLM service with transient 503/429 retry and fallback model switching."""

    def __init__(
        self,
        *,
        fallback_models: tuple[str, ...] = (),
        max_transient_retries: int = 2,
        **kwargs: Any,
    ) -> None:
        super().__init__(**kwargs)
        self._fallback_models = tuple(model.strip() for model in fallback_models if model.strip())
        self._max_transient_retries = max(0, max_transient_retries)

    def _build_attempt_schedule(self, primary_model: str) -> list[tuple[str, float]]:
        """Order retry attempts across primary backoff and distinct healthy fallback models."""
        schedule: list[tuple[str, float]] = [(primary_model, 0.0)]
        if self._max_transient_retries <= 0:
            return schedule
        fallbacks = [m for m in self._fallback_models if m != primary_model]
        if fallbacks and self._max_transient_retries == 1:
            schedule.append((fallbacks[0], 0.25))
            return schedule

        primary_retries = self._max_transient_retries - (1 if fallbacks else 0)
        for idx in range(primary_retries):
            schedule.append((primary_model, 0.4 * (idx + 1)))
        for fb in fallbacks:
            schedule.append((fb, 0.2))
        return schedule

    async def _stream_response(self, context: LLMContext) -> AsyncIterator[Any]:
        """Retry transient capacity/timeout failures before first output chunk or use fallback."""
        llm_settings = cast(Any, self._settings)
        original_model = str(getattr(llm_settings, "model", "") or "")
        original_thinking = getattr(llm_settings, "thinking", None)
        schedule = self._build_attempt_schedule(original_model)
        total = len(schedule)

        try:
            for idx, (model_name, backoff_secs) in enumerate(schedule):
                if backoff_secs > 0:
                    await asyncio.sleep(backoff_secs)
                if llm_settings.model != model_name:
                    llm_settings.model = model_name
                if "gemini-2.5" not in model_name.lower() and isinstance(
                    original_thinking, GoogleThinkingConfig
                ):
                    llm_settings.thinking = None
                else:
                    llm_settings.thinking = original_thinking

                chunk_emitted = False
                try:
                    async for chunk in super()._stream_response(context):
                        chunk_emitted = True
                        yield chunk
                    return
                except Exception as exc:
                    has_more = idx + 1 < total
                    if chunk_emitted or not has_more or not _is_retryable_llm_exception(exc):
                        raise
                    next_model = schedule[idx + 1][0]
                    _logger.warning(
                        "Transient Gemini error on model=%s (%s/%s): %s; retrying with model=%s",
                        model_name,
                        idx + 1,
                        total,
                        exc.__class__.__name__,
                        next_model,
                    )
        finally:
            llm_settings.model = original_model
            llm_settings.thinking = original_thinking

    async def push_error(
        self,
        error_msg: str,
        exception: Exception | None = None,
        fatal: bool = False,
        category: Any = None,
        force_treat_as_permanent: bool = False,
    ) -> None:
        """Sanitize raw Google API errors before publishing ErrorFrame upstream."""
        clean_msg = _format_user_friendly_llm_error(exception, error_msg)
        await super().push_error(
            error_msg=clean_msg,
            exception=exception,
            fatal=fatal,
            category=category,
            force_treat_as_permanent=force_treat_as_permanent,
        )


@dataclass
class VoicePipelineBundle:
    """Strongly-typed bundle containing all per-call Pipecat components."""

    call_id: str
    pipeline: Pipeline
    task: PipelineWorker
    transport: BaseTransport
    rtvi: RTVIProcessor
    context: LLMContext
    context_aggregator: LLMContextAggregatorPair
    user_aggregator: LLMUserAggregator
    assistant_aggregator: LLMAssistantAggregator
    stt: FrameProcessor
    llm: FrameProcessor
    tts: FrameProcessor
    observer: AgentStateObserver
    phone_coordinator: PhoneVerificationCoordinator
    tool_executor: AppointmentToolExecutor


def build_voice_pipeline(
    *,
    call_id: str,
    settings: VoiceWorkerSettings,
    backend_client: BackendApiClient,
    webrtc_connection: SmallWebRTCConnection | None = None,
    transport_override: BaseTransport | None = None,
    stt_override: FrameProcessor | None = None,
    llm_override: FrameProcessor | None = None,
    tts_override: FrameProcessor | None = None,
    logger: logging.Logger | None = None,
) -> VoicePipelineBundle:
    """Construct a complete isolated Pipecat voice pipeline for one call session."""
    resolved_logger = logger or logging.getLogger("medicall_voice")

    if transport_override is None and webrtc_connection is None:
        raise ValueError("Either webrtc_connection or transport_override must be supplied.")

    if stt_override is None or llm_override is None or tts_override is None:
        missing: list[str] = []
        if stt_override is None and not settings.elevenlabs_api_key:
            missing.append("ELEVENLABS_API_KEY")
        if tts_override is None and not settings.elevenlabs_api_key:
            missing.append("ELEVENLABS_API_KEY")
        if tts_override is None and not settings.elevenlabs_voice_id:
            missing.append("ELEVENLABS_VOICE_ID")
        if llm_override is None and not settings.effective_gemini_api_key:
            missing.append("GEMINI_API_KEY")
        if missing:
            raise WorkerConfigurationError(sorted(set(missing)))

    transport: BaseTransport
    if transport_override is not None:
        transport = transport_override
    else:
        assert webrtc_connection is not None
        transport = SmallWebRTCTransport(
            webrtc_connection=webrtc_connection,
            params=TransportParams(
                audio_in_enabled=True,
                audio_in_sample_rate=settings.elevenlabs_stt_sample_rate,
                audio_out_enabled=True,
                audio_out_sample_rate=settings.elevenlabs_tts_sample_rate,
            ),
        )

    stt: FrameProcessor
    if stt_override is not None:
        stt = stt_override
    else:
        assert settings.elevenlabs_api_key is not None
        stt = ResilientElevenLabsRealtimeSTTService(
            api_key=settings.elevenlabs_api_key,
            commit_strategy=CommitStrategy.MANUAL,
            sample_rate=settings.elevenlabs_stt_sample_rate,
            reconnect_backoff_min_wait=1.0,
            reconnect_backoff_max_wait=5.0,
            ws_close_timeout=3.0,
            ws_send_timeout=8.0,
            settings=ElevenLabsRealtimeSTTSettings(
                model=settings.elevenlabs_stt_model,
                language=settings.elevenlabs_stt_language,
            ),
        )

    tts: FrameProcessor
    if tts_override is not None:
        tts = tts_override
    else:
        assert settings.elevenlabs_api_key is not None
        assert settings.elevenlabs_voice_id is not None
        tts = ElevenLabsTTSService(
            api_key=settings.elevenlabs_api_key,
            sample_rate=settings.elevenlabs_tts_sample_rate,
            settings=ElevenLabsTTSSettings(
                voice=settings.elevenlabs_voice_id,
                model=settings.elevenlabs_tts_model,
                language=settings.elevenlabs_stt_language,
            ),
        )

    system_prompt = build_system_prompt(
        clinic_name=settings.clinic_name,
        timezone_name=settings.clinic_timezone,
    )
    tools_schema = build_appointment_tools_schema()

    phone_coordinator = PhoneVerificationCoordinator(
        call_id=call_id,
        backend_client=backend_client,
        logger=resolved_logger,
    )
    observer = AgentStateObserver(
        call_id=call_id,
        backend_client=backend_client,
        phone_coordinator=phone_coordinator,
        secret_values=settings.secret_values(),
        logger=resolved_logger,
    )
    tool_executor = AppointmentToolExecutor(
        call_id=call_id,
        backend_client=backend_client,
        phone_coordinator=phone_coordinator,
        tool_timeout_secs=settings.tool_call_timeout_secs,
        on_agent_state_change=observer.set_agent_state,
        secret_values=settings.secret_values(),
        logger=resolved_logger,
    )

    llm: FrameProcessor
    if llm_override is not None:
        llm = llm_override
    else:
        gemini_key = settings.effective_gemini_api_key
        assert gemini_key is not None
        google_settings_kwargs: dict[str, Any] = {
            "model": settings.gemini_model,
            "system_instruction": system_prompt,
            "temperature": settings.gemini_temperature,
        }
        # Only pre-Gemini-3 models use thinking_budget; Gemini 3+ and Gemma 4 use thinking_level
        # defaults applied automatically by Pipecat when `thinking` is omitted.
        if "gemini-2.5" in settings.gemini_model.lower():
            google_settings_kwargs["thinking"] = GoogleThinkingConfig(
                thinking_budget=settings.gemini_thinking_budget
            )
        fallback_tuple = (settings.gemini_fallback_model,) if settings.gemini_fallback_model else ()
        llm = ResilientGoogleLLMService(
            api_key=gemini_key,
            settings=GoogleLLMSettings(**google_settings_kwargs),
            stream_idle_timeout_secs=settings.llm_stream_idle_timeout_secs,
            retry_on_timeout=True,
            retry_timeout_secs=min(8.0, settings.llm_stream_idle_timeout_secs / 2.0),
            fallback_models=fallback_tuple,
            max_transient_retries=settings.gemini_max_transient_retries,
        )

    register_fn = getattr(llm, "register_function", None)
    if callable(register_fn):
        register_fn(
            "check_doctor_availability",
            tool_executor.handle_check_doctor_availability,
        )
        register_fn(
            "book_appointment",
            tool_executor.handle_book_appointment,
            cancel_on_interruption=False,
        )
        register_fn(
            "cancel_appointment",
            tool_executor.handle_cancel_appointment,
            cancel_on_interruption=False,
        )

    vad_analyzer = SileroVADAnalyzer(
        sample_rate=settings.elevenlabs_stt_sample_rate,
        params=VADParams(
            confidence=settings.pipecat_vad_confidence,
            start_secs=settings.pipecat_vad_start_secs,
            stop_secs=settings.pipecat_vad_stop_secs,
            min_volume=settings.pipecat_vad_min_volume,
        ),
    )
    smart_turn_analyzer = LocalSmartTurnAnalyzerV3(cpu_count=settings.smart_turn_cpu_count)
    user_turn_strategies = UserTurnStrategies(
        start=[VADUserTurnStartStrategy(enable_interruptions=True)],
        stop=[
            TurnAnalyzerUserTurnStopStrategy(
                turn_analyzer=smart_turn_analyzer,
                wait_for_transcript=True,
            )
        ],
    )

    context = LLMContext(messages=[], tools=tools_schema)
    context_aggregator = LLMContextAggregatorPair(
        context,
        user_params=LLMUserAggregatorParams(
            vad_analyzer=vad_analyzer,
            user_turn_strategies=user_turn_strategies,
            user_turn_stop_timeout=settings.user_turn_stop_timeout_secs,
            user_waiting_timeout=settings.user_waiting_timeout_secs,
            user_idle_timeout=settings.user_idle_timeout_secs,
        ),
    )

    user_aggregator = context_aggregator.user()
    assistant_aggregator = context_aggregator.assistant()
    phone_gate = PhoneVerificationGateProcessor(
        call_id=call_id,
        phone_coordinator=phone_coordinator,
        observer=observer,
    )

    async def on_user_turn_stopped(_agg: Any, _strategy: Any, message: Any) -> None:
        text = getattr(message, "content", None)
        timestamp = getattr(message, "timestamp", None)
        await observer.mark_user_turn_stopped(
            text if isinstance(text, str) else None,
            turn_timestamp=timestamp if isinstance(timestamp, str) else None,
        )

    user_aggregator.add_event_handler("on_user_turn_stopped", on_user_turn_stopped)

    rtvi = RTVIProcessor()
    rtvi_observer = RTVIObserver(
        rtvi,
        params=RTVIObserverParams(
            bot_llm_enabled=True,
            bot_tts_enabled=True,
            bot_speaking_enabled=True,
            user_transcription_enabled=True,
            user_speaking_enabled=True,
            metrics_enabled=settings.pipeline_enable_metrics,
            function_call_report_level={"*": RTVIFunctionCallReportLevel.NAME},
        ),
    )

    pipeline = Pipeline(
        [
            transport.input(),
            rtvi,
            stt,
            user_aggregator,
            phone_gate,
            llm,
            tts,
            transport.output(),
            assistant_aggregator,
        ]
    )

    task = PipelineWorker(
        pipeline,
        params=PipelineParams(
            audio_in_sample_rate=settings.elevenlabs_stt_sample_rate,
            audio_out_sample_rate=settings.elevenlabs_tts_sample_rate,
            enable_metrics=settings.pipeline_enable_metrics,
            enable_usage_metrics=settings.pipeline_enable_metrics,
            report_only_initial_ttfb=False,
        ),
        observers=[rtvi_observer, observer],
        idle_timeout_secs=settings.pipeline_idle_timeout_secs,
        cancel_timeout_secs=settings.pipeline_cancel_timeout_secs,
        enable_rtvi=False,
    )

    return VoicePipelineBundle(
        call_id=call_id,
        pipeline=pipeline,
        task=task,
        transport=transport,
        rtvi=rtvi,
        context=context,
        context_aggregator=context_aggregator,
        user_aggregator=user_aggregator,
        assistant_aggregator=assistant_aggregator,
        stt=stt,
        llm=llm,
        tts=tts,
        observer=observer,
        phone_coordinator=phone_coordinator,
        tool_executor=tool_executor,
    )
