"""Dashboard overview KPIs and tool execution activity REST endpoints."""

from __future__ import annotations

from typing import Literal

from fastapi import APIRouter, Depends, Query

from medicall_api.db.models import ToolExecutionStatus
from medicall_api.dependencies import get_query_service
from medicall_api.schemas import OverviewMetricsResponse, ToolExecutionListResponse
from medicall_api.services.query_service import QueryService

router = APIRouter(prefix="/api/v1", tags=["dashboard"])


@router.get("/overview/metrics", response_model=OverviewMetricsResponse)
async def get_overview_metrics(
    query_service: QueryService = Depends(get_query_service),
) -> OverviewMetricsResponse:
    """Return aggregated appointment and call session metrics for the dashboard."""
    return await query_service.get_overview_metrics()


@router.get("/activity/tools", response_model=ToolExecutionListResponse)
async def list_tool_activity(
    tool_name: str | None = Query(default=None, max_length=80),
    status_filter: ToolExecutionStatus | None = Query(default=None, alias="status"),
    call_id: str | None = Query(default=None, max_length=36),
    sort_order: Literal["asc", "desc"] = Query(default="desc"),
    limit: int = Query(default=20, ge=1, le=100),
    offset: int = Query(default=0, ge=0),
    query_service: QueryService = Depends(get_query_service),
) -> ToolExecutionListResponse:
    """Return filtered, chronologically ordered sanitized tool execution history."""
    return await query_service.list_tool_activity(
        tool_name=tool_name,
        status=status_filter,
        call_id=call_id,
        sort_order=sort_order,
        limit=limit,
        offset=offset,
    )
