"""Call session lifecycle and call history REST endpoints."""

from __future__ import annotations

from fastapi import APIRouter, Depends, Query, status

from medicall_api.db.models import CallSessionStatus
from medicall_api.dependencies import (
    get_call_session_service,
    verify_worker_boundary_in_prod,
)
from medicall_api.schemas import (
    CallCreateRequest,
    CallDetailResponse,
    CallListResponse,
    CallStatusUpdateRequest,
    CallSummaryDTO,
)
from medicall_api.services.call_session_service import CallSessionService

router = APIRouter(prefix="/api/v1/calls", tags=["calls"])


@router.post(
    "",
    response_model=CallSummaryDTO,
    status_code=status.HTTP_201_CREATED,
    dependencies=[Depends(verify_worker_boundary_in_prod)],
)
async def create_call_session(
    body: CallCreateRequest,
    call_service: CallSessionService = Depends(get_call_session_service),
) -> CallSummaryDTO:
    """Create a new isolated voice call session."""
    return await call_service.create_call(body)


@router.get("", response_model=CallListResponse)
async def list_call_sessions(
    status_filter: CallSessionStatus | None = Query(default=None, alias="status"),
    limit: int = Query(default=20, ge=1, le=100),
    offset: int = Query(default=0, ge=0),
    call_service: CallSessionService = Depends(get_call_session_service),
) -> CallListResponse:
    """List call sessions ordered chronologically (most recent first)."""
    return await call_service.list_calls(
        status=status_filter,
        limit=limit,
        offset=offset,
    )


@router.get("/{call_id}", response_model=CallDetailResponse)
async def get_call_session(
    call_id: str,
    call_service: CallSessionService = Depends(get_call_session_service),
) -> CallDetailResponse:
    """Retrieve call session detail with transcript turns and tool execution logs."""
    return await call_service.get_call_detail(call_id)


@router.patch(
    "/{call_id}/status",
    response_model=CallSummaryDTO,
    dependencies=[Depends(verify_worker_boundary_in_prod)],
)
async def update_call_session_status(
    call_id: str,
    body: CallStatusUpdateRequest,
    call_service: CallSessionService = Depends(get_call_session_service),
) -> CallSummaryDTO:
    """Transition call session status along validated lifecycle edges."""
    return await call_service.transition_call_status(call_id, body)
