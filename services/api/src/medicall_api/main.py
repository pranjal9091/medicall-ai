"""FastAPI application entrypoint and lifespan manager for MediCall AI API."""

from __future__ import annotations

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware

from medicall_api.api.v1.appointments import router as appointments_router
from medicall_api.api.v1.calls import router as calls_router
from medicall_api.api.v1.doctors import router as doctors_router
from medicall_api.api.v1.health import router as health_router
from medicall_api.api.v1.internal_calls import router as internal_calls_router
from medicall_api.api.v1.overview import router as overview_router
from medicall_api.api.v1.tools import router as tools_router
from medicall_api.api.v1.ws import router as ws_router
from medicall_api.config import Settings, get_settings
from medicall_api.db.session import create_db_engine, create_session_factory
from medicall_api.errors import register_exception_handlers
from medicall_api.logging_utils import configure_logging
from medicall_api.middleware import RequestIDMiddleware
from medicall_api.services.event_hub import InMemoryWebSocketEventHub


def create_app(settings: Settings | None = None) -> FastAPI:
    """Create a configured FastAPI application without implicit schema creation."""
    resolved_settings = settings or get_settings()
    logger = configure_logging(resolved_settings.log_level)

    @asynccontextmanager
    async def lifespan(app: FastAPI) -> AsyncIterator[None]:
        engine = create_db_engine(resolved_settings)
        session_factory = create_session_factory(engine)
        event_hub = InMemoryWebSocketEventHub(
            max_queue_size=resolved_settings.ws_max_queue_size,
            send_timeout_secs=resolved_settings.ws_send_timeout_secs,
            heartbeat_interval_secs=resolved_settings.ws_heartbeat_interval_secs,
        )
        app.state.settings = resolved_settings
        app.state.engine = engine
        app.state.session_factory = session_factory
        app.state.event_hub = event_hub
        logger.info("MediCall AI API started (env=%s)", resolved_settings.app_env)
        try:
            yield
        finally:
            await event_hub.close_all()
            await engine.dispose()
            logger.info("MediCall AI API shutdown complete")

    is_production = resolved_settings.app_env == "production"
    app = FastAPI(
        title="MediCall AI Backend API",
        version=resolved_settings.app_version,
        lifespan=lifespan,
        docs_url=None if is_production else "/docs",
        redoc_url=None if is_production else "/redoc",
        openapi_url=None if is_production else "/openapi.json",
    )

    allow_creds = "*" not in resolved_settings.cors_origins
    app.add_middleware(RequestIDMiddleware)
    app.add_middleware(
        CORSMiddleware,
        allow_origins=resolved_settings.cors_origins,
        allow_credentials=allow_creds,
        allow_methods=["GET", "POST", "PATCH", "DELETE", "OPTIONS"],
        allow_headers=[
            "Content-Type",
            "Authorization",
            "Idempotency-Key",
            "X-Internal-Token",
            "X-Admin-Token",
            "X-Request-ID",
            "ngrok-skip-browser-warning",
        ],
    )

    register_exception_handlers(app)
    app.include_router(health_router)
    app.include_router(doctors_router)
    app.include_router(appointments_router)
    app.include_router(tools_router)
    app.include_router(calls_router)
    app.include_router(internal_calls_router)
    app.include_router(overview_router)
    app.include_router(ws_router)
    return app


app = create_app()
