"""Pipeline observability, ordered backend telemetry, latency tracking, and transcript dedupe."""

from __future__ import annotations

import asyncio
import contextlib
import logging
import time
from collections import deque
from collections.abc import Coroutine
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any
from uuid import uuid4

from pipecat.frames.frames import (
    BotStartedSpeakingFrame,
    BotStoppedSpeakingFrame,
    CancelFrame,
    EndFrame,
    ErrorFrame,
    FatalErrorFrame,
    FunctionCallInProgressFrame,
    FunctionCallResultFrame,
    FunctionCallsStartedFrame,
    InterimTranscriptionFrame,
    InterruptionFrame,
    LLMContextFrame,
    LLMFullResponseEndFrame,
    LLMFullResponseStartFrame,
    LLMTextFrame,
    MetricsFrame,
    TranscriptionFrame,
    TTSAudioRawFrame,
    TTSSpeakFrame,
    TTSStartedFrame,
    TTSStoppedFrame,
    UserStartedSpeakingFrame,
    UserStoppedSpeakingFrame,
    VADUserStartedSpeakingFrame,
    VADUserStoppedSpeakingFrame,
)
from pipecat.metrics.metrics import (
    ProcessingMetricsData,
    SmartTurnMetricsData,
    TTFBMetricsData,
    TurnMetricsData,
)
from pipecat.observers.base_observer import BaseObserver, FramePushed

from medicall_voice.clients.backend_client import BackendApiClient
from medicall_voice.logging_utils import sanitize_text
from medicall_voice.phone.coordinator import PhoneVerificationCoordinator


@dataclass(frozen=True)
class _GateSyncedTurn:
    """Caller turn text already handed to inline PhoneVerificationGateProcessor."""

    normalized_text: str
    timestamp: str = ""
    turn_seq: int = 0


def _normalize_turn_text(text: str) -> str:
    return " ".join(text.strip().split())


def _tokens_expand_chunk_sequence(
    gate_tokens: list[str],
    chunk_token_lists: list[list[str]],
) -> bool:
    num_chunks = len(chunk_token_lists)
    total_tokens = len(gate_tokens)
    visited_failures: set[tuple[int, int]] = set()

    def _match(chunk_idx: int, pos: int) -> bool:
        if chunk_idx == num_chunks:
            return pos == total_tokens
        if (chunk_idx, pos) in visited_failures:
            return False
        chunk = chunk_token_lists[chunk_idx]
        step = len(chunk)
        if step == 0 or pos + step > total_tokens or gate_tokens[pos : pos + step] != chunk:
            visited_failures.add((chunk_idx, pos))
            return False
        cur = pos + step
        while cur <= total_tokens:
            if _match(chunk_idx + 1, cur):
                return True
            if cur + step <= total_tokens and gate_tokens[cur : cur + step] == chunk:
                cur += step
            else:
                break
        visited_failures.add((chunk_idx, pos))
        return False

    return _match(0, 0)


def _gate_text_matches_final(
    gate_text: str,
    final_text: str,
    *,
    dedup_chunks: tuple[str, ...] = (),
) -> bool:
    """Return True if gate_text matches final_text or its adjacent STT-duplicate expansion."""
    if gate_text == final_text:
        return True
    if not gate_text or not final_text:
        return False

    gate_tokens = gate_text.split()
    final_tokens = final_text.split()
    if len(gate_tokens) <= len(final_tokens):
        return False

    chunk_token_lists = [
        normalized.split()
        for raw_chunk in dedup_chunks
        if (normalized := _normalize_turn_text(raw_chunk))
    ]
    if chunk_token_lists and _tokens_expand_chunk_sequence(gate_tokens, chunk_token_lists):
        return True

    if len(gate_tokens) % len(final_tokens) == 0:
        repeat_count = len(gate_tokens) // len(final_tokens)
        if repeat_count >= 2 and gate_tokens == final_tokens * repeat_count:
            return True

    # Two-part split covers prefixed or suffixed adjacent STT duplicate chunks when chunk
    # boundaries were not recorded directly by on_push_frame(TranscriptionFrame).
    if len(final_tokens) >= 2:
        for split_idx in range(1, len(final_tokens)):
            if _tokens_expand_chunk_sequence(
                gate_tokens,
                [final_tokens[:split_idx], final_tokens[split_idx:]],
            ):
                return True

    return False


@dataclass
class LatencySummary:
    """Real monotonic and provider-measured turn latencies for a call session."""

    stt_first_transcript_samples_ms: list[float] = field(default_factory=list)
    stt_final_samples_ms: list[float] = field(default_factory=list)
    llm_ttfb_samples_ms: list[float] = field(default_factory=list)
    tts_ttfb_samples_ms: list[float] = field(default_factory=list)
    e2e_turn_samples_ms: list[float] = field(default_factory=list)
    smart_turn_probabilities: list[float] = field(default_factory=list)
    smart_turn_inference_samples_ms: list[float] = field(default_factory=list)

    @staticmethod
    def _avg(values: list[float]) -> float | None:
        if not values:
            return None
        return round(sum(values) / len(values), 2)

    @property
    def avg_stt_ttfb_ms(self) -> float | None:
        return self._avg(self.stt_final_samples_ms or self.stt_first_transcript_samples_ms)

    @property
    def avg_llm_ttfb_ms(self) -> float | None:
        return self._avg(self.llm_ttfb_samples_ms)

    @property
    def avg_tts_ttfb_ms(self) -> float | None:
        return self._avg(self.tts_ttfb_samples_ms)

    @property
    def avg_e2e_turn_ms(self) -> float | None:
        return self._avg(self.e2e_turn_samples_ms)


class AgentStateObserver(BaseObserver):
    """Observes pipeline frames once per push for state, latency, interruptions, and text."""

    def __init__(
        self,
        *,
        call_id: str,
        backend_client: BackendApiClient,
        phone_coordinator: PhoneVerificationCoordinator,
        secret_values: tuple[str, ...] = (),
        auto_finalize_transcription_on_end: bool = True,
        logger: logging.Logger | None = None,
    ) -> None:
        super().__init__(observe_every_push=False)
        self._call_id = call_id
        self._backend = backend_client
        self._phone = phone_coordinator
        self._gate_synced_turns: deque[_GateSyncedTurn] = deque(maxlen=64)
        self._finalized_caller_timestamps: deque[str] = deque(maxlen=64)
        self._finalized_caller_turns: dict[str, tuple[str, tuple[str, ...]]] = {}
        self._secret_values = secret_values
        self._auto_finalize_transcription_on_end = auto_finalize_transcription_on_end
        self._logger = logger or logging.getLogger("medicall_voice")

        self.agent_state: str = "IDLE"
        self.interruption_count: int = 0
        self.error_count: int = 0
        self.last_error_message: str | None = None
        self.latencies = LatencySummary()

        # Sequential per-session turn index shared by CALLER and AGENT (M2 unique constraint).
        self._next_turn_index: int = 0
        self._active_caller_turn_index: int | None = None
        self._caller_interim_last_text: str = ""
        self._caller_chunks: list[str] = []
        self._stt_duplicate_detected: bool = False
        self._last_finalized_caller_text: str | None = None

        self._assistant_chunks: list[str] = []
        self._pending_agent_texts: deque[str] = deque(maxlen=32)
        self._agent_turn_interrupted: bool = False
        self._tool_in_progress: bool = False
        self._agent_currently_speaking: bool = False

        # Monotonic latency checkpoints per turn.
        self._speech_started_at: float | None = None
        self._speech_stopped_at: float | None = None
        self._first_interim_recorded: bool = False
        self._llm_started_at: float | None = None
        self._llm_first_token_ms: float | None = None
        self._tts_started_at: float | None = None
        self._tts_first_audio_ms: float | None = None
        self._stt_turn_latency_ms: float | None = None

        # Ordered telemetry queue drained by one background task so frame pushing never blocks.
        self._queue: asyncio.Queue[Coroutine[Any, Any, None] | None] = asyncio.Queue(maxsize=256)
        self._worker_task: asyncio.Task[None] | None = None
        self._closed: bool = False

    @property
    def _pending_agent_text(self) -> str | None:
        return self._pending_agent_texts[0] if self._pending_agent_texts else None

    @_pending_agent_text.setter
    def _pending_agent_text(self, val: str | None) -> None:
        if val is None:
            if self._pending_agent_texts:
                self._pending_agent_texts.popleft()
        else:
            self._pending_agent_texts.append(val)

    def start(self) -> None:
        """Start the sequential background telemetry dispatcher."""
        if self._worker_task is None or self._worker_task.done():
            self._worker_task = asyncio.create_task(
                self._drain_loop(),
                name=f"telemetry-worker-{self._call_id}",
            )

    async def stop_and_drain(self, *, timeout_secs: float = 3.0) -> None:
        """Flush queued telemetry updates cleanly and cancel worker task on disconnect."""
        self.flush_pending_turns()
        self._closed = True
        if self._worker_task is None:
            return
        with contextlib.suppress(asyncio.QueueFull):
            self._queue.put_nowait(None)
        try:
            await asyncio.wait_for(self._worker_task, timeout=timeout_secs)
        except TimeoutError:
            self._worker_task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await self._worker_task
        except asyncio.CancelledError:
            pass
        finally:
            self._worker_task = None

    async def set_agent_state(self, state: str) -> None:
        """Enqueue AGENT_STATE_CHANGED only when transitioning to a distinct state."""
        if state == self.agent_state:
            return
        self.agent_state = state
        event_id = f"state-{uuid4().hex[:12]}"
        ts = datetime.now(UTC)
        self._enqueue(
            self._safe_post_event(
                event_type="AGENT_STATE_CHANGED",
                payload={"agent_state": state},
                event_id=event_id,
                timestamp_utc=ts,
            )
        )

    def mark_phone_turn_synced_by_gate(
        self,
        text: str,
        *,
        timestamp: str = "",
        turn_seq: int = 0,
    ) -> None:
        """Record a caller utterance already synced inline by PhoneVerificationGateProcessor."""
        normalized = _normalize_turn_text(text)
        if not normalized:
            return
        self._gate_synced_turns.append(
            _GateSyncedTurn(
                normalized_text=normalized,
                timestamp=timestamp.strip(),
                turn_seq=turn_seq,
            )
        )

    def was_turn_finalized_by_stop(self, text: str, *, timestamp: str = "") -> bool:
        """Return True if on_user_turn_stopped already finalized this timestamped turn."""
        ts_clean = timestamp.strip()
        if not ts_clean:
            return False
        record = self._finalized_caller_turns.get(ts_clean)
        if record is None:
            return False
        finalized_text, dedup_chunks = record
        normalized = _normalize_turn_text(text)
        if not normalized:
            return True
        return _gate_text_matches_final(
            normalized,
            finalized_text,
            dedup_chunks=dedup_chunks,
        )

    def _has_matching_gate_turn(
        self,
        text: str,
        *,
        turn_timestamp: str = "",
        dedup_chunks: tuple[str, ...] = (),
    ) -> bool:
        normalized = _normalize_turn_text(text)
        if not normalized or not self._gate_synced_turns:
            return False
        ts_clean = turn_timestamp.strip()
        for entry in self._gate_synced_turns:
            if ts_clean and entry.timestamp and entry.timestamp != ts_clean:
                continue
            if _gate_text_matches_final(
                entry.normalized_text,
                normalized,
                dedup_chunks=dedup_chunks,
            ):
                return True
        return False

    def _pop_gate_entries_through(self, end_idx: int) -> None:
        for _ in range(end_idx + 1):
            if self._gate_synced_turns:
                self._gate_synced_turns.popleft()

    def _consume_gate_synced_turn(
        self,
        text: str,
        *,
        turn_timestamp: str = "",
        dedup_chunks: tuple[str, ...] = (),
    ) -> str:
        """Return any caller utterance tail not yet synced by the inline pipeline gate."""
        normalized = _normalize_turn_text(text)
        if not normalized or not self._gate_synced_turns:
            return text

        ts_clean = turn_timestamp.strip()
        if ts_clean:
            # Drop stale unmatched turns whose timestamps strictly precede the stopping turn.
            self._gate_synced_turns = deque(
                (
                    entry
                    for entry in self._gate_synced_turns
                    if not (entry.timestamp and entry.timestamp < ts_clean)
                ),
                maxlen=self._gate_synced_turns.maxlen,
            )
            if not self._gate_synced_turns:
                return text

            entries = list(self._gate_synced_turns)
            ts_indices = [idx for idx, entry in enumerate(entries) if entry.timestamp == ts_clean]
            if ts_indices:
                first_idx = ts_indices[0]
                last_idx = ts_indices[-1]
                # Try cumulative spans starting at first_idx (plus last standalone entry).
                combined = ""
                prefix_end_idx: int | None = None
                prefix_text = ""
                for idx in range(first_idx, last_idx + 1):
                    segment = entries[idx].normalized_text
                    candidate = f"{combined} {segment}".strip() if combined else segment
                    if _gate_text_matches_final(candidate, normalized, dedup_chunks=dedup_chunks):
                        self._pop_gate_entries_through(idx)
                        return ""
                    if normalized.startswith(f"{candidate} "):
                        combined = candidate
                        prefix_end_idx = idx
                        prefix_text = candidate
                last_segment = entries[last_idx].normalized_text
                if _gate_text_matches_final(last_segment, normalized, dedup_chunks=dedup_chunks):
                    self._pop_gate_entries_through(last_idx)
                    return ""
                if prefix_end_idx is not None:
                    self._pop_gate_entries_through(prefix_end_idx)
                    return normalized[len(prefix_text) :].strip()

        entries = list(self._gate_synced_turns)
        best_prefix: tuple[int, str] | None = None
        for start_idx in range(len(entries)):
            combined = ""
            for end_idx in range(start_idx, len(entries)):
                entry = entries[end_idx]
                if ts_clean and entry.timestamp and entry.timestamp != ts_clean:
                    break
                segment = entry.normalized_text
                candidate = f"{combined} {segment}".strip() if combined else segment
                if _gate_text_matches_final(candidate, normalized, dedup_chunks=dedup_chunks):
                    self._pop_gate_entries_through(end_idx)
                    return ""
                if normalized.startswith(f"{candidate} "):
                    combined = candidate
                    if best_prefix is None or len(candidate) > len(best_prefix[1]):
                        best_prefix = (end_idx, candidate)
                    continue
                break

        if best_prefix is not None:
            self._pop_gate_entries_through(best_prefix[0])
            return normalized[len(best_prefix[1]) :].strip()

        return text

    async def mark_user_turn_stopped(
        self,
        full_text: str | None,
        *,
        turn_timestamp: str | None = None,
    ) -> None:
        """Finalize caller turn when UserAggregator declares turn complete."""
        raw_chunks = tuple(self._caller_chunks)
        if self._stt_duplicate_detected and self._caller_chunks:
            cleaned = " ".join(self._caller_chunks).strip()
        else:
            cleaned = (full_text or "").strip()
            if not cleaned and self._caller_chunks:
                cleaned = " ".join(self._caller_chunks).strip()
        self._caller_chunks.clear()
        self._stt_duplicate_detected = False
        self._caller_interim_last_text = ""

        if not cleaned:
            self._active_caller_turn_index = None
            return

        ts_clean = (turn_timestamp or "").strip()
        if ts_clean:
            if ts_clean in self._finalized_caller_timestamps:
                self._active_caller_turn_index = None
                return
            self._finalized_caller_timestamps.append(ts_clean)
            self._finalized_caller_turns[ts_clean] = (_normalize_turn_text(cleaned), raw_chunks)
            if len(self._finalized_caller_turns) > 64:
                oldest_key = next(iter(self._finalized_caller_turns))
                self._finalized_caller_turns.pop(oldest_key, None)
        elif (
            cleaned == self._last_finalized_caller_text
            and self._active_caller_turn_index is None
            and not self._has_matching_gate_turn(cleaned, dedup_chunks=raw_chunks)
        ):
            return

        turn_index = (
            self._active_caller_turn_index
            if self._active_caller_turn_index is not None
            else self._allocate_turn_index()
        )
        self._active_caller_turn_index = None
        self._last_finalized_caller_text = cleaned

        stt_ms = self._stt_turn_latency_ms
        self._stt_turn_latency_ms = None

        # Run phone extractor/state machine sync with raw spoken text before masking telemetry!
        remaining_text = self._consume_gate_synced_turn(
            cleaned,
            turn_timestamp=ts_clean,
            dedup_chunks=raw_chunks,
        )
        if remaining_text:
            self._phone.schedule_caller_utterance(remaining_text)

        self._enqueue(
            self._safe_post_transcript(
                turn_index=turn_index,
                speaker="CALLER",
                text=cleaned,
                is_final=True,
                was_interrupted=False,
                stt_latency_ms=stt_ms,
            )
        )

    def flush_pending_turns(self) -> None:
        """Finalize any open caller or agent turn buffers at end-of-call or pipeline shutdown."""
        if self._caller_chunks:
            raw_chunks = tuple(self._caller_chunks)
            merged_caller = " ".join(self._caller_chunks).strip()
            self._caller_chunks.clear()
            self._stt_duplicate_detected = False
            if merged_caller:
                turn_idx = (
                    self._active_caller_turn_index
                    if self._active_caller_turn_index is not None
                    else self._allocate_turn_index()
                )
                self._active_caller_turn_index = None
                self._last_finalized_caller_text = merged_caller
                remaining_text = self._consume_gate_synced_turn(
                    merged_caller,
                    dedup_chunks=raw_chunks,
                )
                if remaining_text:
                    self._phone.schedule_caller_utterance(remaining_text)
                self._enqueue(
                    self._safe_post_transcript(
                        turn_index=turn_idx,
                        speaker="CALLER",
                        text=merged_caller,
                        is_final=True,
                        was_interrupted=False,
                        stt_latency_ms=self._stt_turn_latency_ms,
                    )
                )

        if self._assistant_chunks:
            assembled = "".join(self._assistant_chunks).strip()
            self._assistant_chunks.clear()
            if assembled:
                self._pending_agent_texts.append(assembled)

        while self._pending_agent_texts:
            self._finalize_agent_turn()

    async def on_push_frame(self, data: FramePushed) -> None:
        """Observe key turn, STT, LLM, tool, TTS, metrics, and error frames once per push."""
        frame = data.frame
        now = time.monotonic()

        if isinstance(frame, (VADUserStartedSpeakingFrame, UserStartedSpeakingFrame)):
            if self._speech_started_at is None:
                self._speech_started_at = now
                self._first_interim_recorded = False
            await self.set_agent_state("LISTENING")
            return

        if isinstance(frame, InterruptionFrame):
            # A polite caller turn must not increment interruption_count when bot is silent!
            is_genuine = self._agent_currently_speaking
            if is_genuine:
                self.interruption_count += 1

            # When bot speech is interrupted during generation/repetition, capture partial text
            if self._assistant_chunks:
                partial = "".join(self._assistant_chunks).strip()
                self._assistant_chunks.clear()
                if partial:
                    self._pending_agent_texts.append(partial)
                    # Schedule partial with phone coordinator so repetition is recognized if spoken!
                    self._phone.schedule_agent_utterance(partial)

            if is_genuine or self._pending_agent_texts:
                self._agent_turn_interrupted = True
                while self._pending_agent_texts:
                    self._finalize_agent_turn()

            self._agent_currently_speaking = False
            # Do NOT clear _tool_in_progress here; let FunctionCallResultFrame manage tool state.
            await self.set_agent_state("LISTENING")
            return

        if isinstance(frame, InterimTranscriptionFrame):
            text = frame.text.strip()
            if not text:
                return
            if not self._first_interim_recorded and self._speech_started_at is not None:
                first_ms = (now - self._speech_started_at) * 1000.0
                self.latencies.stt_first_transcript_samples_ms.append(first_ms)
                self._first_interim_recorded = True
            if self._active_caller_turn_index is None:
                self._active_caller_turn_index = self._allocate_turn_index()
            if text != self._caller_interim_last_text:
                self._caller_interim_last_text = text
                self._enqueue(
                    self._safe_post_transcript(
                        turn_index=self._active_caller_turn_index,
                        speaker="CALLER",
                        text=text,
                        is_final=False,
                        was_interrupted=False,
                    )
                )
            return

        if isinstance(frame, TranscriptionFrame):
            text = frame.text.strip()
            if not text:
                return
            if self._stt_turn_latency_ms is None:
                ref_ts = self._speech_stopped_at or self._speech_started_at
                if ref_ts is not None:
                    stt_ms = max(0.0, (now - ref_ts) * 1000.0)
                    self._stt_turn_latency_ms = stt_ms
                    self.latencies.stt_final_samples_ms.append(stt_ms)

            # Avoid consecutive identical duplicate transcripts emitted by STT restarts.
            if self._caller_chunks and self._caller_chunks[-1] == text:
                self._stt_duplicate_detected = True
            else:
                self._caller_chunks.append(text)
            if self._active_caller_turn_index is None:
                self._active_caller_turn_index = self._allocate_turn_index()
            return

        if isinstance(frame, (VADUserStoppedSpeakingFrame, UserStoppedSpeakingFrame)):
            self._speech_stopped_at = now
            self._speech_started_at = None
            await self.set_agent_state("PROCESSING")
            return

        if isinstance(frame, (LLMContextFrame, LLMFullResponseStartFrame)):
            if isinstance(frame, LLMContextFrame) or self._llm_started_at is None:
                self._llm_started_at = now
                self._llm_first_token_ms = None
            if isinstance(frame, LLMFullResponseStartFrame):
                self._assistant_chunks.clear()
                self._agent_turn_interrupted = False
            if not self._tool_in_progress:
                await self.set_agent_state("PROCESSING")
            return

        if isinstance(frame, LLMTextFrame):
            if self._llm_first_token_ms is None and self._llm_started_at is not None:
                self._llm_first_token_ms = max(0.0, (now - self._llm_started_at) * 1000.0)
                self.latencies.llm_ttfb_samples_ms.append(self._llm_first_token_ms)
            if self._tts_started_at is None:
                self._tts_started_at = now
                self._tts_first_audio_ms = None
            if frame.text:
                self._assistant_chunks.append(frame.text)
            return

        if isinstance(frame, (FunctionCallsStartedFrame, FunctionCallInProgressFrame)):
            self._tool_in_progress = True
            await self.set_agent_state("EXECUTING_TOOL")
            return

        if isinstance(frame, FunctionCallResultFrame):
            self._tool_in_progress = False
            await self.set_agent_state("PROCESSING")
            return

        if isinstance(frame, LLMFullResponseEndFrame):
            assembled = "".join(self._assistant_chunks).strip()
            self._assistant_chunks.clear()
            if assembled:
                self._pending_agent_texts.append(assembled)
                self._phone.schedule_agent_utterance(assembled)
            return

        if isinstance(frame, TTSSpeakFrame):
            self._tts_started_at = now
            self._tts_first_audio_ms = None
            text = frame.text.strip()
            if text:
                self._pending_agent_texts.append(text)
                self._phone.schedule_agent_utterance(text)
            return

        if isinstance(frame, (TTSStartedFrame, BotStartedSpeakingFrame, TTSAudioRawFrame)):
            if self._tts_first_audio_ms is None and self._tts_started_at is not None:
                tts_ms = max(0.0, (now - self._tts_started_at) * 1000.0)
                self._tts_first_audio_ms = tts_ms
                self.latencies.tts_ttfb_samples_ms.append(tts_ms)
            if self._speech_stopped_at is not None:
                e2e_ms = max(0.0, (now - self._speech_stopped_at) * 1000.0)
                self.latencies.e2e_turn_samples_ms.append(e2e_ms)
                self._speech_stopped_at = None
            self._agent_currently_speaking = True
            await self.set_agent_state("SPEAKING")
            return

        if isinstance(frame, (BotStoppedSpeakingFrame, TTSStoppedFrame)):
            was_speaking = self._agent_currently_speaking
            self._agent_currently_speaking = False
            self._tts_started_at = None
            while self._pending_agent_texts:
                self._finalize_agent_turn()
            if was_speaking and not self._tool_in_progress:
                await self.set_agent_state("LISTENING")
            return

        if isinstance(frame, MetricsFrame):
            self._record_pipecat_metrics(frame)
            return

        if isinstance(frame, (ErrorFrame, FatalErrorFrame)):
            self.error_count += 1
            self.last_error_message = sanitize_text(frame.error, self._secret_values)
            self._logger.error(
                "Pipeline error frame call_id=%s fatal=%s error=%s",
                self._call_id,
                isinstance(frame, FatalErrorFrame) or getattr(frame, "fatal", False),
                self.last_error_message,
            )
            return

        if isinstance(frame, (EndFrame, CancelFrame)):
            if self._auto_finalize_transcription_on_end:
                self.flush_pending_turns()
            await self.set_agent_state("IDLE")
            return

    def _finalize_agent_turn(self) -> None:
        if not self._pending_agent_texts:
            return
        text = self._pending_agent_texts.popleft().strip()
        was_interrupted = self._agent_turn_interrupted
        self._agent_turn_interrupted = False
        if not text:
            return
        turn_index = self._allocate_turn_index()
        self._enqueue(
            self._safe_post_transcript(
                turn_index=turn_index,
                speaker="AGENT",
                text=text,
                is_final=True,
                was_interrupted=was_interrupted,
                llm_ttfb_ms=self._llm_first_token_ms,
                tts_ttfb_ms=self._tts_first_audio_ms,
            )
        )
        self._llm_first_token_ms = None
        self._tts_first_audio_ms = None

    def _record_pipecat_metrics(self, frame: MetricsFrame) -> None:
        for item in frame.data:
            if isinstance(item, TTFBMetricsData):
                ms = max(0.0, float(item.value) * 1000.0)
                proc = item.processor.lower()
                if "stt" in proc:
                    self.latencies.stt_final_samples_ms.append(ms)
                elif "llm" in proc or "google" in proc:
                    self.latencies.llm_ttfb_samples_ms.append(ms)
                elif "tts" in proc:
                    self.latencies.tts_ttfb_samples_ms.append(ms)
            elif isinstance(item, ProcessingMetricsData):
                # Recorded for diagnostics cleanly without altering TTFB buckets.
                pass
            elif isinstance(item, (SmartTurnMetricsData, TurnMetricsData)):
                self.latencies.smart_turn_probabilities.append(float(item.probability))
                self.latencies.smart_turn_inference_samples_ms.append(
                    float(item.e2e_processing_time_ms)
                )

    def _allocate_turn_index(self) -> int:
        idx = self._next_turn_index
        self._next_turn_index += 1
        return idx

    def _enqueue(self, coro: Coroutine[Any, Any, None]) -> None:
        if self._closed:
            coro.close()
            return
        if self._worker_task is None:
            self.start()
        try:
            self._queue.put_nowait(coro)
        except asyncio.QueueFull:
            coro.close()
            self._logger.warning(
                "Telemetry queue full; dropping event on call_id=%s", self._call_id
            )

    async def _drain_loop(self) -> None:
        while True:
            item = await self._queue.get()
            try:
                if item is None:
                    return
                await item
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                self._logger.warning(
                    "Non-fatal telemetry dispatch error call_id=%s err=%s",
                    self._call_id,
                    exc,
                )
            finally:
                self._queue.task_done()

    async def _safe_post_event(
        self,
        *,
        event_type: str,
        payload: dict[str, Any],
        event_id: str,
        timestamp_utc: datetime,
    ) -> None:
        try:
            await self._backend.post_internal_event(
                self._call_id,
                event_type=event_type,
                payload=payload,
                event_id=event_id,
                timestamp_utc=timestamp_utc,
            )
        except Exception as exc:
            self._logger.warning(
                "Telemetry event post failed call_id=%s type=%s err=%s",
                self._call_id,
                event_type,
                exc,
            )

    async def _safe_post_transcript(
        self,
        *,
        turn_index: int,
        speaker: str,
        text: str,
        is_final: bool,
        was_interrupted: bool,
        stt_latency_ms: float | None = None,
        llm_ttfb_ms: float | None = None,
        tts_ttfb_ms: float | None = None,
    ) -> None:
        try:
            await self._backend.post_transcript_turn(
                self._call_id,
                turn_index=turn_index,
                speaker=speaker,
                text=text,
                is_final=is_final,
                was_interrupted=was_interrupted,
                timestamp_utc=datetime.now(UTC),
                stt_latency_ms=stt_latency_ms,
                llm_ttfb_ms=llm_ttfb_ms,
                tts_ttfb_ms=tts_ttfb_ms,
            )
        except Exception as exc:
            self._logger.warning(
                "Transcript telemetry post failed call_id=%s turn_index=%s err=%s",
                self._call_id,
                turn_index,
                exc,
            )
