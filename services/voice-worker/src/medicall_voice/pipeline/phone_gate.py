"""Inline Pipecat frame barrier ensuring phone verification sync runs before LLM execution."""

from __future__ import annotations

import asyncio
import logging
from collections import deque
from typing import TYPE_CHECKING

from pipecat.frames.frames import (
    CancelFrame,
    EndFrame,
    Frame,
    InterruptionFrame,
    LLMContextFrame,
    LLMContextUserTurnFrame,
)
from pipecat.processors.frame_processor import FrameDirection, FrameProcessor

if TYPE_CHECKING:
    from medicall_voice.phone.coordinator import PhoneVerificationCoordinator
    from medicall_voice.pipeline.observers import AgentStateObserver


class PhoneVerificationGateProcessor(FrameProcessor):
    """Synchronizes caller phone verification between user aggregation and LLM inference."""

    def __init__(
        self,
        *,
        call_id: str,
        phone_coordinator: PhoneVerificationCoordinator,
        observer: AgentStateObserver | None = None,
        sync_timeout_secs: float = 5.0,
        logger: logging.Logger | None = None,
        name: str | None = None,
    ) -> None:
        super().__init__(name=name or "PhoneVerificationGate")
        self._call_id = call_id
        self._phone = phone_coordinator
        self._observer = observer
        self._sync_timeout_secs = sync_timeout_secs
        self._logger = logger or logging.getLogger("medicall_voice.pipeline.phone_gate")
        self._interruption_seq: int = 0
        self._active_turn_token: int | None = None
        self._synced_frame_keys: deque[tuple[str, str]] = deque(maxlen=64)

    async def process_frame(self, frame: Frame, direction: FrameDirection) -> None:
        """Synchronize committed caller phone state before forwarding LLM inference frames."""
        if isinstance(frame, InterruptionFrame):
            self._interruption_seq += 1
            if self._active_turn_token is not None:
                self._phone.mark_turn_interrupted(
                    self._active_turn_token,
                    pipeline_interrupted=True,
                )

        await super().process_frame(frame, direction)

        if direction == FrameDirection.DOWNSTREAM and not isinstance(
            frame, (CancelFrame, EndFrame, InterruptionFrame)
        ):
            is_speculation = bool(getattr(frame, "speculation", False))
            if isinstance(frame, LLMContextUserTurnFrame):
                if not is_speculation:
                    text = (frame.text or "").strip()
                    timestamp = str(frame.timestamp or "").strip()
                    if text:
                        await self._sync_turn(text, timestamp=timestamp)
            elif isinstance(frame, LLMContextFrame) and not is_speculation:
                await self._await_pending_sync()

        await self.push_frame(frame, direction)

    async def _sync_turn(self, text: str, *, timestamp: str) -> None:
        normalized = " ".join(text.split())
        if timestamp and (timestamp, normalized) in self._synced_frame_keys:
            return
        if timestamp:
            self._synced_frame_keys.append((timestamp, normalized))

        interruption_seq_at_start = self._interruption_seq
        if (
            timestamp
            and self._observer is not None
            and self._observer.was_turn_finalized_by_stop(text, timestamp=timestamp)
        ):
            # on_user_turn_stopped already scheduled this exact turn; preserve the LLM barrier
            # without duplicating backend verification sync or polluting _gate_synced_turns.
            await self._await_pending_sync()
            return

        token = self._phone.begin_caller_turn()
        self._active_turn_token = token
        if self._observer is not None:
            # Record before awaiting so a concurrent on_user_turn_stopped skips duplicate sync.
            self._observer.mark_phone_turn_synced_by_gate(
                text,
                timestamp=timestamp,
                turn_seq=token,
            )
        try:
            await self._phone.sync_caller_utterance(
                text,
                turn_token=token,
                timeout_secs=self._sync_timeout_secs,
            )
        except asyncio.CancelledError:
            if self._interruption_seq != interruption_seq_at_start:
                self._phone.mark_turn_interrupted(token, pipeline_interrupted=True)
            raise
        except Exception as exc:
            self._logger.warning(
                "Phone verification turn sync failed before LLM frame call_id=%s err=%s",
                self._call_id,
                exc,
            )
        finally:
            if self._active_turn_token == token:
                self._active_turn_token = None

    async def _await_pending_sync(self) -> None:
        try:
            await self._phone.wait_until_synced(timeout_secs=self._sync_timeout_secs)
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            self._logger.warning(
                "Pending phone verification wait failed before LLMContextFrame call_id=%s err=%s",
                self._call_id,
                exc,
            )
