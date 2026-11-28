"""Call session, transcript, tool observability, and internal worker schemas."""

from __future__ import annotations

from datetime import datetime
from enum import StrEnum
from typing import Any, Literal

from pydantic import BaseModel, Field, model_validator

from medicall_api.db.models import (
    AgentState,
    CallSessionStatus,
    PhoneVerificationState,
    ToolExecutionStatus,
    TranscriptSpeaker,
)
from medicall_api.schemas.common import PaginationMeta


class PhoneVerificationSnapshot(BaseModel):
    state: PhoneVerificationState
    candidate_phone_e164: str | None = None
    candidate_phone_masked: str | None = None
    verified_phone_e164: str | None = None
    verified_phone_masked: str | None = None
    message: str


class CallCreateRequest(BaseModel):
    pc_id: str | None = Field(default=None, min_length=1, max_length=128)
    initial_status: Literal[
        CallSessionStatus.INITIALIZING,
        CallSessionStatus.CONNECTING,
        CallSessionStatus.ACTIVE,
    ] = CallSessionStatus.INITIALIZING


class CallStatusUpdateRequest(BaseModel):
    status: CallSessionStatus
    disconnect_reason: str | None = Field(default=None, max_length=160)
    summary_text: str | None = Field(default=None, max_length=2000)


class TranscriptTurnDTO(BaseModel):
    id: str
    call_session_id: str
    turn_index: int
    speaker: TranscriptSpeaker
    text: str
    is_final: bool
    was_interrupted: bool
    stt_latency_ms: float | None = None
    llm_ttfb_ms: float | None = None
    tts_ttfb_ms: float | None = None
    created_at: datetime
    updated_at: datetime


class ToolExecutionDTO(BaseModel):
    id: str
    call_session_id: str | None
    tool_call_id: str
    tool_name: str
    idempotency_key: str | None
    request_summary: dict[str, Any]
    response_summary: dict[str, Any]
    status: ToolExecutionStatus
    error_code: str | None
    started_at: datetime
    completed_at: datetime | None
    duration_ms: float | None


class ToolExecutionListResponse(BaseModel):
    items: list[ToolExecutionDTO]
    pagination: PaginationMeta


class CallSummaryDTO(BaseModel):
    id: str
    pc_id: str | None
    status: CallSessionStatus
    agent_state: AgentState
    caller_phone_masked: str | None
    phone_verification_status: PhoneVerificationState
    phone_confirmed: bool
    phone_confirmed_at: datetime | None
    started_at: datetime
    ended_at: datetime | None
    duration_seconds: float | None
    disconnect_reason: str | None
    avg_stt_ttfb_ms: float | None
    avg_llm_ttfb_ms: float | None
    avg_tts_ttfb_ms: float | None
    total_turn_count: int
    interruption_count: int
    summary_text: str | None
    created_at: datetime
    updated_at: datetime


class CallDetailResponse(CallSummaryDTO):
    transcript_turns: list[TranscriptTurnDTO] = Field(default_factory=list)
    tool_executions: list[ToolExecutionDTO] = Field(default_factory=list)


class CallListResponse(BaseModel):
    items: list[CallSummaryDTO]
    pagination: PaginationMeta


class InternalEventType(StrEnum):
    CALL_STATE_CHANGED = "CALL_STATE_CHANGED"
    AGENT_STATE_CHANGED = "AGENT_STATE_CHANGED"
    TRANSCRIPT_UPDATED = "TRANSCRIPT_UPDATED"
    TOOL_STARTED = "TOOL_STARTED"
    TOOL_COMPLETED = "TOOL_COMPLETED"
    TOOL_FAILED = "TOOL_FAILED"
    PHONE_VERIFICATION_UPDATED = "PHONE_VERIFICATION_UPDATED"
    CALL_COMPLETED = "CALL_COMPLETED"
    CALL_FAILED = "CALL_FAILED"


class TranscriptIngestRequest(BaseModel):
    turn_index: int = Field(ge=0, le=100000)
    speaker: TranscriptSpeaker
    text: str = Field(min_length=1, max_length=4000)
    is_final: bool = True
    was_interrupted: bool = False
    timestamp_utc: datetime | None = None
    stt_latency_ms: float | None = Field(default=None, ge=0.0, le=60000.0)
    llm_ttfb_ms: float | None = Field(default=None, ge=0.0, le=60000.0)
    tts_ttfb_ms: float | None = Field(default=None, ge=0.0, le=60000.0)


class TranscriptIngestResponse(BaseModel):
    deduplicated: bool = False
    turn: TranscriptTurnDTO


class ToolExecutionIngestRequest(BaseModel):
    tool_call_id: str = Field(min_length=1, max_length=128)
    tool_name: str = Field(min_length=1, max_length=80)
    status: ToolExecutionStatus
    idempotency_key: str | None = Field(default=None, max_length=128)
    input_summary: dict[str, Any] = Field(default_factory=dict)
    result_summary: dict[str, Any] = Field(default_factory=dict)
    error_code: str | None = Field(default=None, max_length=64)
    started_at_utc: datetime | None = None
    completed_at_utc: datetime | None = None
    duration_ms: float | None = Field(default=None, ge=0.0, le=300000.0)


class PhoneVerificationAction(StrEnum):
    SUBMIT_NUMBER = "SUBMIT_NUMBER"
    VERIFY_REPETITION = "VERIFY_REPETITION"
    CONFIRM_CALLER = "CONFIRM_CALLER"
    REJECT_CALLER = "REJECT_CALLER"
    RESET = "RESET"


class PhoneVerificationUpdateRequest(BaseModel):
    action: PhoneVerificationAction
    raw_phone: str | None = Field(default=None, max_length=120)
    agent_spoken_text: str | None = Field(default=None, max_length=2000)
    caller_utterance: str | None = Field(default=None, max_length=1000)

    @model_validator(mode="after")
    def _validate_required_fields_for_action(self) -> PhoneVerificationUpdateRequest:
        if self.action == PhoneVerificationAction.SUBMIT_NUMBER and not self.raw_phone:
            raise ValueError("raw_phone is required for SUBMIT_NUMBER.")
        if self.action == PhoneVerificationAction.VERIFY_REPETITION and not self.agent_spoken_text:
            raise ValueError("agent_spoken_text is required for VERIFY_REPETITION.")
        if self.action == PhoneVerificationAction.CONFIRM_CALLER and not self.caller_utterance:
            raise ValueError("caller_utterance is required for CONFIRM_CALLER.")
        return self


class PhoneVerificationUpdateResponse(BaseModel):
    call_id: str
    verification_status: PhoneVerificationState
    phone_confirmed: bool
    caller_phone_masked: str | None
    ambiguous: bool = False
    message: str


class InternalCallEventRequest(BaseModel):
    event_id: str | None = Field(default=None, min_length=1, max_length=128)
    event_type: InternalEventType
    timestamp_utc: datetime | None = None
    payload: dict[str, Any] = Field(default_factory=dict)


class InternalEventIngestResponse(BaseModel):
    accepted: bool = True
    deduplicated: bool = False
    call_id: str
    event_type: InternalEventType
