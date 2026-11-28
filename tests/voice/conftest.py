"""Shared fixtures for MediCall voice-worker unit, integration, and pipeline tests."""

from __future__ import annotations

from collections.abc import AsyncIterator
from pathlib import Path

import httpx
import pytest

from medicall_api.config import Settings as ApiSettings
from medicall_api.db.base import Base
from medicall_api.db.seed import seed_database
from medicall_api.db.session import create_db_engine, create_session_factory
from medicall_api.main import create_app as create_api_app
from medicall_voice.clients.backend_client import BackendApiClient
from medicall_voice.config import VoiceWorkerSettings

TEST_INTERNAL_TOKEN = "test-internal-token-123456"


@pytest.fixture
def configured_voice_settings() -> VoiceWorkerSettings:
    """Deterministic VoiceWorkerSettings using test-only credentials and zero STUN."""
    return VoiceWorkerSettings(
        backend_api_base_url="http://backend.test",
        internal_service_token=TEST_INTERNAL_TOKEN,
        elevenlabs_api_key="test-elevenlabs-key-value",
        elevenlabs_voice_id="test-voice-id-value",
        gemini_api_key="test-gemini-key-value",
        webrtc_stun_url=None,
        webrtc_stun_urls="",
        backend_retry_backoff_secs=0.05,
        backend_max_read_retries=2,
        tool_call_timeout_secs=5.0,
        pipeline_idle_timeout_secs=60.0,
        user_idle_timeout_secs=10.0,
    )


@pytest.fixture
async def real_api_backend(tmp_path: Path) -> AsyncIterator[dict[str, object]]:
    """Spin up a real FastAPI medicall_api app backed by a fresh seeded SQLite DB."""
    db_path = tmp_path / "voice_integration.db"
    api_settings = ApiSettings(
        app_env="test",
        database_url=f"sqlite+aiosqlite:///{db_path}",
        internal_service_token=TEST_INTERNAL_TOKEN,
        clinic_timezone="Asia/Kolkata",
        min_booking_lead_minutes=0,
    )
    engine = create_db_engine(api_settings)
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)

    session_factory = create_session_factory(engine)
    seed_summary = await seed_database(session_factory, days_ahead=5)

    api_app = create_api_app(api_settings)
    # Manually manage lifespan state for ASGITransport without binding sockets.
    async with api_app.router.lifespan_context(api_app):
        transport = httpx.ASGITransport(app=api_app)
        async with httpx.AsyncClient(
            transport=transport,
            base_url="http://backend.test",
        ) as async_client:
            yield {
                "api_app": api_app,
                "api_settings": api_settings,
                "http_client": async_client,
                "seed_summary": seed_summary,
                "session_factory": session_factory,
            }
    await engine.dispose()


@pytest.fixture
async def real_backend_client(
    configured_voice_settings: VoiceWorkerSettings,
    real_api_backend: dict[str, object],
) -> BackendApiClient:
    """BackendApiClient talking directly to real medicall_api over HTTP ASGITransport."""
    http_client = real_api_backend["http_client"]
    assert isinstance(http_client, httpx.AsyncClient)
    return BackendApiClient(configured_voice_settings, client=http_client)
