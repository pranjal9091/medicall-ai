"""FastAPI application entrypoint and lifespan manager for the MediCall voice worker."""

from __future__ import annotations

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from pathlib import Path

from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware
from fastapi.staticfiles import StaticFiles

from medicall_voice.api.routes import router as voice_router
from medicall_voice.clients.backend_client import BackendApiClient
from medicall_voice.config import VoiceWorkerSettings, get_voice_settings
from medicall_voice.logging_utils import configure_logging
from medicall_voice.pipeline.session_manager import VoiceSessionManager


def create_voice_app(
    settings: VoiceWorkerSettings | None = None,
    *,
    backend_client: BackendApiClient | None = None,
    session_manager: VoiceSessionManager | None = None,
) -> FastAPI:
    """Create the independently runnable WebRTC Pipecat voice-worker ASGI app."""
    resolved_settings = settings or get_voice_settings()
    logger = configure_logging(
        resolved_settings.log_level,
        secret_values=resolved_settings.secret_values(),
    )

    @asynccontextmanager
    async def lifespan(app: FastAPI) -> AsyncIterator[None]:
        owns_client = backend_client is None
        client = backend_client or BackendApiClient(resolved_settings, logger=logger)
        owns_manager = session_manager is None
        manager = session_manager or VoiceSessionManager(
            settings=resolved_settings,
            backend_client=client,
            logger=logger,
        )

        app.state.settings = resolved_settings
        app.state.backend_client = client
        app.state.session_manager = manager
        app.state.logger = logger

        missing = resolved_settings.missing_required_config()
        if missing:
            logger.warning(
                "MediCall voice worker started with incomplete live config (%s)",
                ", ".join(missing),
            )
        else:
            logger.info(
                "MediCall voice worker started cleanly (host=%s port=%s backend=%s)",
                resolved_settings.voice_worker_host,
                resolved_settings.voice_worker_port,
                resolved_settings.normalized_backend_url,
            )

        try:
            yield
        finally:
            if owns_manager:
                await manager.shutdown_all()
            if owns_client:
                await client.aclose()
            logger.info("MediCall voice worker shutdown complete")

    is_production = resolved_settings.app_env == "production"
    app = FastAPI(
        title="MediCall AI Voice Worker",
        version="0.1.0",
        lifespan=lifespan,
        docs_url=None if is_production else "/docs",
        redoc_url=None if is_production else "/redoc",
        openapi_url=None if is_production else "/openapi.json",
    )
    allow_creds = "*" not in resolved_settings.cors_allowed_origins
    app.add_middleware(
        CORSMiddleware,
        allow_origins=resolved_settings.cors_allowed_origins,
        allow_credentials=allow_creds,
        allow_methods=["GET", "POST", "PATCH", "OPTIONS"],
        allow_headers=[
            "Content-Type",
            "Authorization",
            "X-Internal-Token",
            "X-Request-ID",
            "ngrok-skip-browser-warning",
        ],
    )
    app.include_router(voice_router)

    dist_assets_dir = Path(__file__).resolve().parents[4] / "apps" / "web" / "dist" / "assets"
    if dist_assets_dir.is_dir():
        app.mount("/assets", StaticFiles(directory=str(dist_assets_dir)), name="web-assets")

    return app


app = create_voice_app()
