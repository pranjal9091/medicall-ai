"""Per-call WebRTC session lifecycle, isolation, idle nudges, and graceful cleanup."""

from __future__ import annotations

import asyncio
import contextlib
import logging
from datetime import UTC, datetime
from typing import Any
from uuid import uuid4

from pipecat.frames.frames import (
    EndTaskFrame,
    FatalErrorFrame,
    LLMMessagesAppendFrame,
    TTSSpeakFrame,
)
from pipecat.transports.smallwebrtc.connection import SmallWebRTCConnection
from pipecat.transports.smallwebrtc.request_handler import (
    ConnectionMode,
    SmallWebRTCPatchRequest,
    SmallWebRTCRequest,
    SmallWebRTCRequestHandler,
)
from pipecat.workers.runner import WorkerRunner

from medicall_voice.clients.backend_client import BackendApiClient
from medicall_voice.config import VoiceWorkerSettings
from medicall_voice.errors import SessionLimitExceededError, WorkerConfigurationError
from medicall_voice.logging_utils import sanitize_text
from medicall_voice.pipeline.builder import VoicePipelineBundle, build_voice_pipeline
from medicall_voice.prompts.system_prompt import build_initial_greeting_instruction


class CallSessionRunner:
    """Owns execution, event wiring, and deterministic teardown for one voice call."""

    def __init__(
        self,
        *,
        call_id: str,
        pc_id: str,
        bundle: VoicePipelineBundle,
        settings: VoiceWorkerSettings,
        backend_client: BackendApiClient,
        on_finished: Any,
        webrtc_connection: SmallWebRTCConnection | None = None,
        logger: logging.Logger | None = None,
    ) -> None:
        self.call_id = call_id
        self.pc_id = pc_id
        self.bundle = bundle
        self._settings = settings
        self._backend = backend_client
        self._on_finished = on_finished
        self._webrtc_connection = webrtc_connection
        self._logger = logger or logging.getLogger("medicall_voice")

        self._runner = WorkerRunner(handle_sigint=False, handle_sigterm=False)
        self._task: asyncio.Task[None] | None = None
        self._greeting_sent = False
        self._idle_nudge_count = 0
        self._terminal_status: str | None = None
        self._disconnect_reason: str | None = None
        self._finalized = False
        self._finalize_lock = asyncio.Lock()
        self._background_tasks: set[asyncio.Task[Any]] = set()
        self._disconnect_watchdog_task: asyncio.Task[None] | None = None
        self._disconnect_watchdog_timeout_secs: float = 5.0
        self._last_recovery_speak_at: float = 0.0

        self._wire_handlers()

    @property
    def is_active(self) -> bool:
        return self._task is not None and not self._task.done()

    def _track_task(self, task: asyncio.Task[Any]) -> asyncio.Task[Any]:
        self._background_tasks.add(task)
        task.add_done_callback(self._background_tasks.discard)
        return task

    def start(self) -> asyncio.Task[None]:
        """Start the Pipecat PipelineRunner background execution for this session."""
        if self._task is None:
            self.bundle.observer.start()
            self._task = asyncio.create_task(
                self._execute(),
                name=f"call-pipeline-{self.call_id}",
            )
        return self._task

    async def shutdown(
        self,
        *,
        terminal_status: str = "DISCONNECTED",
        reason: str = "worker_shutdown",
    ) -> None:
        """Cancel/end the pipeline cleanly and wait for full finalization."""
        if self._terminal_status is None:
            self._terminal_status = terminal_status
            self._disconnect_reason = reason

        with contextlib.suppress(Exception):
            await self.bundle.task.cancel()

        if self._task is not None:
            try:
                await asyncio.wait_for(
                    self._task,
                    timeout=self._settings.pipeline_cancel_timeout_secs + 2.0,
                )
            except TimeoutError:
                self._task.cancel()
                with contextlib.suppress(asyncio.CancelledError):
                    await self._task
            except asyncio.CancelledError:
                pass

        await self._finalize()

    def _start_disconnect_watchdog(self, timeout_secs: float | None = None) -> None:
        timeout = timeout_secs or self._disconnect_watchdog_timeout_secs
        if self._disconnect_watchdog_task is None or self._disconnect_watchdog_task.done():
            self._logger.info(
                "Starting WebRTC disconnect watchdog (timeout=%.1fs call_id=%s)",
                timeout,
                self.call_id,
            )
            self._disconnect_watchdog_task = asyncio.create_task(
                self._watchdog_timeout_loop(timeout),
                name=f"webrtc-watchdog-{self.call_id}",
            )

    def _cancel_disconnect_watchdog(self) -> None:
        if self._disconnect_watchdog_task is not None and not self._disconnect_watchdog_task.done():
            self._logger.info(
                "Cancelling WebRTC disconnect watchdog (call_id=%s)",
                self.call_id,
            )
            self._disconnect_watchdog_task.cancel()
            self._disconnect_watchdog_task = None

    async def _watchdog_timeout_loop(self, timeout_secs: float) -> None:
        try:
            await asyncio.sleep(timeout_secs)
            self._logger.warning(
                "WebRTC disconnect watchdog expired after %.1fs (call_id=%s pc_id=%s)",
                timeout_secs,
                self.call_id,
                self.pc_id,
            )
            await self.shutdown(
                terminal_status="DISCONNECTED",
                reason="webrtc_ice_disconnect_watchdog_timeout",
            )
        except asyncio.CancelledError:
            pass

    def _wire_handlers(self) -> None:
        transport = self.bundle.transport
        task = self.bundle.task
        user_aggregator = self.bundle.user_aggregator

        async def on_client_connected(_transport: Any, _connection: Any) -> None:
            self._cancel_disconnect_watchdog()
            self._logger.info(
                "WebRTC client connected call_id=%s pc_id=%s",
                self.call_id,
                self.pc_id,
            )
            try:
                await self._backend.update_call_status(self.call_id, status="ACTIVE")
            except Exception as exc:
                self._logger.warning(
                    "Failed updating call status to ACTIVE call_id=%s err=%s",
                    self.call_id,
                    exc,
                )

            await self.bundle.observer.set_agent_state("LISTENING")

            if not self._greeting_sent:
                self._greeting_sent = True
                greeting_prompt = build_initial_greeting_instruction(
                    clinic_name=self._settings.clinic_name
                )
                await task.queue_frames(
                    [
                        LLMMessagesAppendFrame(
                            messages=[{"role": "user", "content": greeting_prompt}],
                            run_llm=True,
                        )
                    ]
                )

        async def on_client_disconnected(_transport: Any, _connection: Any) -> None:
            self._cancel_disconnect_watchdog()
            self._logger.info(
                "WebRTC client disconnected call_id=%s pc_id=%s",
                self.call_id,
                self.pc_id,
            )
            if self._terminal_status is None:
                self._terminal_status = "DISCONNECTED"
                self._disconnect_reason = "webrtc_disconnected"
            with contextlib.suppress(Exception):
                await task.cancel()

        async def on_user_turn_idle(_agg: Any) -> None:
            self._idle_nudge_count += 1
            if self._idle_nudge_count == 1:
                self._logger.info("Caller idle prompt triggered call_id=%s", self.call_id)
                await task.queue_frame(
                    TTSSpeakFrame(
                        "Just checking in — I am still here whenever you'd like to continue."
                    )
                )
            else:
                self._logger.info(
                    "Repeated caller idle timeout reached call_id=%s",
                    self.call_id,
                )
                self._terminal_status = "TIMED_OUT"
                self._disconnect_reason = "caller_idle_timeout"
                await task.queue_frame(
                    TTSSpeakFrame(
                        "I haven't heard from you for a while, so I'll end this call now. "
                        "Feel free to call back anytime."
                    )
                )
                await task.queue_frame(EndTaskFrame())

        async def on_pipeline_idle_timeout(_task: Any) -> None:
            self._logger.info("Pipeline global idle timeout call_id=%s", self.call_id)
            if self._terminal_status is None:
                self._terminal_status = "TIMED_OUT"
                self._disconnect_reason = "pipeline_idle_timeout"

        async def on_pipeline_error(_task: Any, error_frame: Any) -> None:
            msg = sanitize_text(
                str(getattr(error_frame, "error", "pipeline_error")),
                self._settings.secret_values(),
            )
            processor = getattr(error_frame, "processor", None)
            processor_usable = getattr(processor, "is_usable", True)
            is_fatal = (
                isinstance(error_frame, FatalErrorFrame)
                or bool(getattr(error_frame, "fatal", False))
                or processor_usable is False
            )
            if not is_fatal:
                self._logger.warning(
                    "Pipeline recoverable error call_id=%s error=%s",
                    self.call_id,
                    msg,
                )
                proc_name = str(getattr(processor, "name", "") or "").lower()
                if "llm" in proc_name or "google" in proc_name:
                    now_mono = asyncio.get_running_loop().time()
                    if now_mono - self._last_recovery_speak_at >= 10.0:
                        self._last_recovery_speak_at = now_mono
                        with contextlib.suppress(Exception):
                            await task.queue_frame(
                                TTSSpeakFrame(
                                    "I'm sorry, our assistant experienced a brief service delay. "
                                    "Could you please repeat that?"
                                )
                            )
                return
            self._logger.error("Pipeline fatal error call_id=%s error=%s", self.call_id, msg)
            if self._terminal_status is None:
                self._terminal_status = "FAILED"
                self._disconnect_reason = msg[:160]

        transport.add_event_handler("on_client_connected", on_client_connected)
        transport.add_event_handler("on_client_disconnected", on_client_disconnected)
        user_aggregator.add_event_handler("on_user_turn_idle", on_user_turn_idle)
        task.add_event_handler("on_idle_timeout", on_pipeline_idle_timeout)
        task.add_event_handler("on_pipeline_error", on_pipeline_error)

        if self._webrtc_connection is not None:

            @self._webrtc_connection.event_handler("connected")  # type: ignore[untyped-decorator]
            async def on_conn_connected(_conn: Any) -> None:
                self._cancel_disconnect_watchdog()

            @self._webrtc_connection.event_handler("disconnected")  # type: ignore[untyped-decorator]
            async def on_conn_disconnected(_conn: Any) -> None:
                self._start_disconnect_watchdog()

            @self._webrtc_connection.event_handler("failed")  # type: ignore[untyped-decorator]
            async def on_conn_failed(_conn: Any) -> None:
                self._cancel_disconnect_watchdog()
                self._track_task(
                    asyncio.create_task(
                        self.shutdown(
                            terminal_status="FAILED",
                            reason="webrtc_peer_connection_failed",
                        )
                    )
                )

            @self._webrtc_connection.event_handler("closed")  # type: ignore[untyped-decorator]
            async def on_conn_closed(_conn: Any) -> None:
                self._cancel_disconnect_watchdog()
                self._track_task(
                    asyncio.create_task(
                        self.shutdown(
                            terminal_status="DISCONNECTED",
                            reason="webrtc_peer_connection_closed",
                        )
                    )
                )

            if hasattr(self._webrtc_connection, "pc") and self._webrtc_connection.pc is not None:
                pc = self._webrtc_connection.pc

                @pc.on("iceconnectionstatechange")
                def on_ice_state_change() -> None:
                    state = pc.iceConnectionState
                    if state in {"connected", "completed"}:
                        self._cancel_disconnect_watchdog()
                    elif state == "disconnected":
                        self._start_disconnect_watchdog()
                    elif state in {"failed", "closed"}:
                        self._cancel_disconnect_watchdog()
                        self._track_task(
                            asyncio.create_task(
                                self.shutdown(
                                    terminal_status="FAILED"
                                    if state == "failed"
                                    else "DISCONNECTED",
                                    reason=f"ice_connection_{state}",
                                )
                            )
                        )

    async def _execute(self) -> None:
        try:
            await self._runner.add_workers(self.bundle.task)
            await self._runner.run()
            if self._terminal_status is None:
                self._terminal_status = "COMPLETED"
                self._disconnect_reason = "completed"
        except asyncio.CancelledError:
            if self._terminal_status is None:
                self._terminal_status = "DISCONNECTED"
                self._disconnect_reason = "cancelled"
        except Exception as exc:
            safe_msg = sanitize_text(str(exc), self._settings.secret_values())
            self._logger.error("Pipeline runner crashed call_id=%s err=%s", self.call_id, safe_msg)
            if self._terminal_status is None:
                self._terminal_status = "FAILED"
                self._disconnect_reason = safe_msg[:160] or "pipeline_exception"
        finally:
            await self._finalize()

    async def _finalize(self) -> None:
        async with self._finalize_lock:
            if self._finalized:
                return
            self._finalized = True

            self._cancel_disconnect_watchdog()

            await self.bundle.observer.stop_and_drain(timeout_secs=2.5)
            await self.bundle.phone_coordinator.close()

            terminal = self._terminal_status or "DISCONNECTED"
            reason = self._disconnect_reason or "session_closed"

            event_type = (
                "CALL_COMPLETED"
                if terminal == "COMPLETED"
                else ("CALL_FAILED" if terminal == "FAILED" else "CALL_STATE_CHANGED")
            )
            latencies = self.bundle.observer.latencies
            payload: dict[str, Any] = {
                "status": terminal,
                "disconnect_reason": reason[:160],
                "summary_text": (
                    f"Phone verified: {self.bundle.phone_coordinator.is_confirmed}; "
                    f"interruptions: {self.bundle.observer.interruption_count}"
                ),
            }
            if latencies.avg_stt_ttfb_ms is not None:
                payload["avg_stt_ttfb_ms"] = latencies.avg_stt_ttfb_ms
            if latencies.avg_llm_ttfb_ms is not None:
                payload["avg_llm_ttfb_ms"] = latencies.avg_llm_ttfb_ms
            if latencies.avg_tts_ttfb_ms is not None:
                payload["avg_tts_ttfb_ms"] = latencies.avg_tts_ttfb_ms

            try:
                await self._backend.post_internal_event(
                    self.call_id,
                    event_type=event_type,
                    payload=payload,
                    event_id=f"finish-{uuid4().hex[:12]}",
                    timestamp_utc=datetime.now(UTC),
                )
            except Exception as exc:
                self._logger.warning(
                    "Failed reporting terminal call status call_id=%s status=%s err=%s",
                    self.call_id,
                    terminal,
                    exc,
                )

            with contextlib.suppress(Exception):
                await self._on_finished(self.pc_id)


class VoiceSessionManager:
    """Coordinates WebRTC signaling, isolated per-call sessions, and clean worker shutdown."""

    def __init__(
        self,
        *,
        settings: VoiceWorkerSettings,
        backend_client: BackendApiClient,
        logger: logging.Logger | None = None,
    ) -> None:
        self._settings = settings
        self._backend = backend_client
        self._logger = logger or logging.getLogger("medicall_voice")
        self._sessions: dict[str, CallSessionRunner] = {}
        self._sessions_lock = asyncio.Lock()

        connection_mode = (
            ConnectionMode.SINGLE
            if settings.webrtc_connection_mode == "single"
            else ConnectionMode.MULTIPLE
        )
        self._webrtc_handler = SmallWebRTCRequestHandler(
            ice_servers=settings.ice_servers(),
            connection_mode=connection_mode,
        )

    @property
    def active_session_count(self) -> int:
        return len(self._sessions)

    def active_sessions_summary(self) -> list[dict[str, Any]]:
        return [
            {
                "call_id": runner.call_id,
                "pc_id": runner.pc_id,
                "agent_state": runner.bundle.observer.agent_state,
                "phone_confirmed": runner.bundle.phone_coordinator.is_confirmed,
                "interruption_count": runner.bundle.observer.interruption_count,
            }
            for runner in self._sessions.values()
        ]

    async def handle_webrtc_offer(self, request: SmallWebRTCRequest) -> dict[str, str] | None:
        """Accept a WebRTC SDP offer, register call session, and start isolated Pipecat pipeline."""
        missing = self._settings.missing_required_config()
        if missing:
            raise WorkerConfigurationError(missing)

        if (not request.pc_id or request.pc_id not in self._sessions) and len(
            self._sessions
        ) >= self._settings.max_concurrent_sessions:
            raise SessionLimitExceededError(self._settings.max_concurrent_sessions)

        callback_error: BaseException | None = None
        created_connection: SmallWebRTCConnection | None = None

        async def _on_new_connection(webrtc_connection: SmallWebRTCConnection) -> None:
            nonlocal callback_error, created_connection
            created_connection = webrtc_connection
            try:
                await self._start_session_for_connection(webrtc_connection)
            except BaseException as exc:
                callback_error = exc
                raise

        answer = await self._webrtc_handler.handle_web_request(request, _on_new_connection)

        if callback_error is not None:
            if created_connection is not None:
                with contextlib.suppress(Exception):
                    await created_connection.disconnect()  # type: ignore[no-untyped-call]
            raise callback_error

        if isinstance(answer, dict):
            pc_id = answer.get("pc_id")
            if isinstance(pc_id, str) and pc_id in self._sessions:
                answer = {**answer, "call_id": self._sessions[pc_id].call_id}

        return answer

    async def handle_webrtc_patch(self, request: SmallWebRTCPatchRequest) -> None:
        """Handle trickle ICE candidate patches cleanly for an active peer connection."""
        await self._webrtc_handler.handle_patch_request(request)

    async def _start_session_for_connection(self, webrtc_connection: SmallWebRTCConnection) -> None:
        pc_id = webrtc_connection.pc_id
        async with self._sessions_lock:
            if pc_id in self._sessions:
                return
            if len(self._sessions) >= self._settings.max_concurrent_sessions:
                raise SessionLimitExceededError(self._settings.max_concurrent_sessions)

            call_summary = await self._backend.create_call(
                pc_id=pc_id,
                initial_status="CONNECTING",
            )
            try:
                bundle = build_voice_pipeline(
                    call_id=call_summary.id,
                    settings=self._settings,
                    backend_client=self._backend,
                    webrtc_connection=webrtc_connection,
                    logger=self._logger,
                )
            except BaseException as exc:
                with contextlib.suppress(Exception):
                    await self._backend.update_call_status(
                        call_summary.id,
                        status="FAILED",
                        disconnect_reason=f"pipeline_init_failed:{exc.__class__.__name__}"[:160],
                    )
                raise
            runner = CallSessionRunner(
                call_id=call_summary.id,
                pc_id=pc_id,
                bundle=bundle,
                settings=self._settings,
                backend_client=self._backend,
                on_finished=self._discard_session,
                webrtc_connection=webrtc_connection,
                logger=self._logger,
            )
            self._sessions[pc_id] = runner
            runner.start()
            self._logger.info(
                "Started isolated voice session call_id=%s pc_id=%s",
                call_summary.id,
                pc_id,
            )

    async def _discard_session(self, pc_id: str) -> None:
        async with self._sessions_lock:
            self._sessions.pop(pc_id, None)

    async def shutdown_all(self) -> None:
        """Gracefully close all active sessions and underlying WebRTC connections."""
        async with self._sessions_lock:
            runners = list(self._sessions.values())
        if runners:
            await asyncio.gather(
                *(
                    runner.shutdown(
                        terminal_status="DISCONNECTED",
                        reason="worker_shutdown",
                    )
                    for runner in runners
                ),
                return_exceptions=True,
            )
        async with self._sessions_lock:
            self._sessions.clear()
        with contextlib.suppress(Exception):
            await self._webrtc_handler.close()  # type: ignore[no-untyped-call]
