"""Health and readiness endpoints for MediCall AI API."""

from __future__ import annotations

from fastapi import APIRouter, Depends, Response, status
from sqlalchemy.ext.asyncio import AsyncEngine

from medicall_api.config import Settings
from medicall_api.db.base import utc_now
from medicall_api.db.session import check_database_health
from medicall_api.dependencies import get_app_settings, get_db_engine, get_event_hub
from medicall_api.schemas import (
    HealthDatabaseStatus,
    HealthResponse,
    ProcessHealthResponse,
    ReadinessResponse,
)
from medicall_api.services.event_hub import InMemoryWebSocketEventHub

router = APIRouter(prefix="/api/v1", tags=["system"])


@router.get("/health", response_model=HealthResponse)
async def health_check(
    engine: AsyncEngine = Depends(get_db_engine),
    settings: Settings = Depends(get_app_settings),
) -> HealthResponse:
    """Verify live database connectivity, SQLite WAL status, and config flags."""
    db_info = await check_database_health(engine)
    db_status = HealthDatabaseStatus(**db_info)
    return HealthResponse(
        status="ok" if db_status.connected else "degraded",
        service=settings.app_name,
        database=db_status,
        config=settings.health_config_flags(),
    )


@router.get("/system/health", response_model=ProcessHealthResponse)
async def system_liveness(
    settings: Settings = Depends(get_app_settings),
) -> ProcessHealthResponse:
    """Lightweight liveness probe indicating the API process is serving requests."""
    return ProcessHealthResponse(
        status="ok",
        service=settings.app_name,
        version=settings.app_version,
        timestamp_utc=utc_now(),
    )


@router.get("/system/readiness", response_model=ReadinessResponse)
async def system_readiness(
    response: Response,
    engine: AsyncEngine = Depends(get_db_engine),
    settings: Settings = Depends(get_app_settings),
    event_hub: InMemoryWebSocketEventHub = Depends(get_event_hub),
) -> ReadinessResponse:
    """Dependency readiness probe verifying database connectivity without leaking secrets."""
    try:
        db_info = await check_database_health(engine)
        db_status = HealthDatabaseStatus(**db_info)
    except Exception:
        db_status = HealthDatabaseStatus(
            connected=False,
            dialect="sqlite" if settings.is_sqlite() else "other",
        )

    is_ready = db_status.connected
    if not is_ready:
        response.status_code = status.HTTP_503_SERVICE_UNAVAILABLE

    return ReadinessResponse(
        status="ready" if is_ready else "not_ready",
        service=settings.app_name,
        database=db_status,
        websocket_connections=event_hub.connection_count,
        config=settings.health_config_flags(),
    )
