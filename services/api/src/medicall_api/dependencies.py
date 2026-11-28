"""FastAPI dependency injection helpers and internal authentication guard."""

from __future__ import annotations

import hmac
from typing import cast

from fastapi import Depends, Header, Request
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, async_sessionmaker

from medicall_api.config import Settings
from medicall_api.errors import InternalAuthNotConfiguredError, UnauthorizedInternalCallError
from medicall_api.services.availability_service import AvailabilityService
from medicall_api.services.booking_service import BookingService
from medicall_api.services.call_session_service import CallSessionService
from medicall_api.services.cancellation_service import CancellationService
from medicall_api.services.event_hub import InMemoryWebSocketEventHub
from medicall_api.services.query_service import QueryService


def get_app_settings(request: Request) -> Settings:
    return cast(Settings, request.app.state.settings)


def get_db_engine(request: Request) -> AsyncEngine:
    return cast(AsyncEngine, request.app.state.engine)


def get_session_factory(request: Request) -> async_sessionmaker[AsyncSession]:
    return cast(async_sessionmaker[AsyncSession], request.app.state.session_factory)


def get_event_hub(request: Request) -> InMemoryWebSocketEventHub:
    return cast(InMemoryWebSocketEventHub, request.app.state.event_hub)


def get_availability_service(request: Request) -> AvailabilityService:
    return AvailabilityService(get_session_factory(request), get_app_settings(request))


def get_booking_service(request: Request) -> BookingService:
    return BookingService(
        get_session_factory(request),
        get_app_settings(request),
        event_publisher=get_event_hub(request),
    )


def get_cancellation_service(request: Request) -> CancellationService:
    return CancellationService(
        get_session_factory(request),
        get_app_settings(request),
        event_publisher=get_event_hub(request),
    )


def get_call_session_service(request: Request) -> CallSessionService:
    return CallSessionService(
        get_session_factory(request),
        get_app_settings(request),
        event_publisher=get_event_hub(request),
    )


def get_query_service(request: Request) -> QueryService:
    return QueryService(get_session_factory(request), get_app_settings(request))


def verify_internal_token(
    x_internal_token: str | None = Header(default=None, alias="X-Internal-Token"),
    settings: Settings = Depends(get_app_settings),
) -> None:
    """Validate internal voice-worker authentication using constant-time comparison."""
    if not settings.is_internal_auth_configured():
        raise InternalAuthNotConfiguredError(
            "Internal service authentication is not safely configured."
        )
    if not x_internal_token:
        raise UnauthorizedInternalCallError("Missing X-Internal-Token header.")
    expected = settings.internal_service_token.strip().encode("utf-8")
    provided = x_internal_token.strip().encode("utf-8")
    if not hmac.compare_digest(provided, expected):
        raise UnauthorizedInternalCallError("Invalid internal service credentials.")


def verify_worker_boundary_in_prod(
    x_internal_token: str | None = Header(default=None, alias="X-Internal-Token"),
    settings: Settings = Depends(get_app_settings),
) -> None:
    """Enforce internal token in staging/production or when explicitly supplied/required."""
    strict_required = (
        settings.app_env in {"staging", "production"}
        or settings.require_internal_auth_on_worker_routes
    )
    if not strict_required and not x_internal_token:
        return
    verify_internal_token(x_internal_token=x_internal_token, settings=settings)


def verify_admin_token(
    x_admin_token: str | None = Header(default=None, alias="X-Admin-Token"),
    authorization: str | None = Header(default=None, alias="Authorization"),
    settings: Settings = Depends(get_app_settings),
) -> None:
    """Protect administrative operations in staging/production or when ADMIN_API_TOKEN is set.

    In local `development` and `test` without `ADMIN_API_TOKEN` configured, access is allowed
    for local developer ergonomics while clearly distinguished from production posture.
    """
    is_protected_env = settings.app_env in {"staging", "production"}
    has_configured_token = bool(settings.admin_api_token.strip())

    if is_protected_env and not settings.is_admin_auth_configured():
        raise InternalAuthNotConfiguredError(
            "Administrative operator authentication (ADMIN_API_TOKEN) is not safely configured."
        )

    if not is_protected_env and not has_configured_token:
        return

    if not settings.is_admin_auth_configured():
        raise InternalAuthNotConfiguredError(
            "Administrative operator authentication (ADMIN_API_TOKEN) is configured unsafely."
        )

    provided = (x_admin_token or "").strip()
    if not provided and authorization and authorization.lower().startswith("bearer "):
        provided = authorization[7:].strip()

    if not provided:
        raise UnauthorizedInternalCallError("Missing administrative credentials.")

    expected = settings.admin_api_token.strip().encode("utf-8")
    if not hmac.compare_digest(provided.encode("utf-8"), expected):
        raise UnauthorizedInternalCallError("Invalid administrative credentials.")
