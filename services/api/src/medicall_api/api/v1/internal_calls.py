"""Authenticated internal endpoints for Pipecat voice-worker ingestion."""

from __future__ import annotations

from fastapi import APIRouter, Depends

from medicall_api.dependencies import get_call_session_service, verify_internal_token
from medicall_api.schemas import (
    InternalCallEventRequest,
    InternalEventIngestResponse,
    PhoneVerificationUpdateRequest,
    PhoneVerificationUpdateResponse,
    ToolExecutionDTO,
    ToolExecutionIngestRequest,
    TranscriptIngestRequest,
    TranscriptIngestResponse,
)
from medicall_api.services.call_session_service import CallSessionService

router = APIRouter(
    prefix="/api/v1/internal/calls",
    tags=["internal"],
    dependencies=[Depends(verify_internal_token)],
)


@router.post("/{call_id}/events", response_model=InternalEventIngestResponse)
async def ingest_internal_call_event(
    call_id: str,
    body: InternalCallEventRequest,
    call_service: CallSessionService = Depends(get_call_session_service),
) -> InternalEventIngestResponse:
    """Ingest validated lifecycle, state, and telemetry events from the voice worker."""
    return await call_service.ingest_internal_event(call_id, body)


@router.post("/{call_id}/transcript", response_model=TranscriptIngestResponse)
async def ingest_internal_transcript(
    call_id: str,
    body: TranscriptIngestRequest,
    call_service: CallSessionService = Depends(get_call_session_service),
) -> TranscriptIngestResponse:
    """Ingest interim or final transcript updates without duplicating final turns."""
    return await call_service.ingest_transcript(call_id, body)


@router.post("/{call_id}/tool-executions", response_model=ToolExecutionDTO)
async def ingest_internal_tool_execution(
    call_id: str,
    body: ToolExecutionIngestRequest,
    call_service: CallSessionService = Depends(get_call_session_service),
) -> ToolExecutionDTO:
    """Ingest sanitized tool execution lifecycle updates from the voice worker."""
    return await call_service.ingest_tool_execution(call_id, body)


@router.patch("/{call_id}/phone-verification", response_model=PhoneVerificationUpdateResponse)
async def update_internal_phone_verification(
    call_id: str,
    body: PhoneVerificationUpdateRequest,
    call_service: CallSessionService = Depends(get_call_session_service),
) -> PhoneVerificationUpdateResponse:
    """Advance call phone verification strictly via backend deterministic rules."""
    return await call_service.update_phone_verification(call_id, body)
