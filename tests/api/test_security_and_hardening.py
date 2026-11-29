"""Security, authentication, CORS/WebSocket origin, and PII redaction regression tests."""

from __future__ import annotations

import asyncio
from pathlib import Path
from typing import Literal

import pytest
from fastapi.testclient import TestClient
from starlette.websockets import WebSocketDisconnect

from medicall_api.config import Settings
from medicall_api.db.seed import seed_database
from medicall_api.db.session import create_db_engine, create_session_factory
from medicall_api.logging_utils import mask_phone_in_text
from medicall_api.main import create_app
from medicall_voice.config import VoiceWorkerSettings
from medicall_voice.main import create_voice_app
from tests.api.conftest import run_alembic_upgrade


async def _seed_sqlite_db(settings: Settings) -> None:
    engine = create_db_engine(settings)
    try:
        await seed_database(create_session_factory(engine))
    finally:
        await engine.dispose()


def _prepare_settings(
    db_file: Path,
    *,
    app_env: Literal["development", "test", "staging", "production"] = "test",
    internal_service_token: str = "dev-internal-token-change-me",
    admin_api_token: str = "",
    cors_origins: list[str] | None = None,
) -> Settings:
    settings = Settings(
        app_env=app_env,
        database_url=f"sqlite+aiosqlite:///{db_file}",
        internal_service_token=internal_service_token,
        admin_api_token=admin_api_token,
        cors_origins=cors_origins or ["http://localhost:5173"],
    )
    run_alembic_upgrade(settings.database_url)
    asyncio.run(_seed_sqlite_db(settings))
    return settings


def test_admin_cancel_enforces_token_when_configured_and_in_production(tmp_path: Path) -> None:
    dev_settings = _prepare_settings(
        tmp_path / "admin_dev.db",
        app_env="development",
        admin_api_token="admin-secret-token-999",
    )
    with TestClient(create_app(dev_settings)) as client:
        appts = client.get("/api/v1/appointments").json()["items"]
        confirmed_id = next(a["id"] for a in appts if a["status"] == "CONFIRMED")

        missing = client.post(
            f"/api/v1/appointments/{confirmed_id}/cancel",
            json={"cancellation_reason": "Unauthorized attempt"},
        )
        assert missing.status_code == 401

        wrong = client.post(
            f"/api/v1/appointments/{confirmed_id}/cancel",
            headers={"X-Admin-Token": "wrong-admin-token"},
            json={"cancellation_reason": "Wrong secret"},
        )
        assert wrong.status_code == 401

        ok = client.post(
            f"/api/v1/appointments/{confirmed_id}/cancel",
            headers={"X-Admin-Token": "admin-secret-token-999"},
            json={"cancellation_reason": "Verified operator cancellation"},
        )
        assert ok.status_code == 200
        assert ok.json()["status"] == "CANCELLED"

    # Production without ADMIN_API_TOKEN must fail closed (503) and disable docs/OpenAPI.
    prod_settings = _prepare_settings(
        tmp_path / "admin_prod_unconfigured.db",
        app_env="production",
        internal_service_token="prod-internal-secret-999",
        admin_api_token="",
    )
    with TestClient(create_app(prod_settings)) as prod_client:
        assert prod_client.get("/openapi.json").status_code == 404
        assert prod_client.get("/docs").status_code == 404
        assert prod_client.get("/redoc").status_code == 404

        appts = prod_client.get("/api/v1/appointments").json()["items"]
        confirmed_id = next(a["id"] for a in appts if a["status"] == "CONFIRMED")
        fail_closed = prod_client.post(
            f"/api/v1/appointments/{confirmed_id}/cancel",
            json={"cancellation_reason": "Should fail closed"},
        )
        assert fail_closed.status_code == 503


def test_worker_routes_enforced_in_production_and_allowed_with_token(tmp_path: Path) -> None:
    prod_settings = _prepare_settings(
        tmp_path / "worker_prod.db",
        app_env="production",
        internal_service_token="prod-internal-secret-999",
        admin_api_token="prod-admin-secret-999",
    )
    with TestClient(create_app(prod_settings)) as client:
        assert (
            client.post(
                "/api/v1/calls",
                json={"pc_id": "pc-sec-1", "initial_status": "ACTIVE"},
            ).status_code
            == 401
        )
        assert (
            client.post(
                "/api/v1/tools/book-appointment",
                json={},
            ).status_code
            == 401
        )
        assert (
            client.post(
                "/api/v1/tools/cancel-appointment",
                json={},
            ).status_code
            == 401
        )

        created = client.post(
            "/api/v1/calls",
            headers={"X-Internal-Token": "prod-internal-secret-999"},
            json={"pc_id": "pc-sec-1", "initial_status": "ACTIVE"},
        )
        assert created.status_code == 201
        call_id = created.json()["id"]

        assert (
            client.patch(
                f"/api/v1/calls/{call_id}/status",
                json={"status": "ENDING"},
            ).status_code
            == 401
        )
        updated = client.patch(
            f"/api/v1/calls/{call_id}/status",
            headers={"X-Internal-Token": "prod-internal-secret-999"},
            json={"status": "ENDING"},
        )
        assert updated.status_code == 200
        assert updated.json()["status"] == "ENDING"


def test_websocket_origin_allowlist_enforcement(tmp_path: Path) -> None:
    settings = _prepare_settings(
        tmp_path / "ws_origin.db",
        app_env="test",
        cors_origins=["http://localhost:5173"],
    )
    with TestClient(create_app(settings)) as client:
        with (
            pytest.raises(WebSocketDisconnect) as exc_info,
            client.websocket_connect(
                "/ws/v1/events",
                headers={"origin": "https://evil.example.com"},
            ),
        ):
            pass
        assert exc_info.value.code == 1008

        with client.websocket_connect(
            "/ws/v1/events",
            headers={"origin": "http://localhost:5173"},
        ) as ws:
            ws.send_json({"type": "ping"})
            assert ws.receive_json()["type"] == "pong"


def test_phone_masking_and_transcript_ingest_redaction(tmp_path: Path) -> None:
    spaced = mask_phone_in_text("My number is 9 8 7 6 5 4 3 2 1 0")
    assert "9 8 7 6 5" not in spaced
    assert "+91 ••••••3210" in spaced

    spoken = mask_phone_in_text("Please call nine eight seven six five four three two one zero")
    assert "nine eight seven" not in spoken
    assert "+91 ••••••3210" in spoken

    hyphen = mask_phone_in_text("Reach me at +91 98765-43210")
    assert "98765" not in hyphen
    assert "+91 ••••••3210" in hyphen

    settings = _prepare_settings(
        tmp_path / "pii_redaction.db",
        app_env="test",
        internal_service_token="test-internal-token-999",
    )
    with TestClient(create_app(settings)) as client:
        call_id = client.post(
            "/api/v1/calls",
            headers={"X-Internal-Token": "test-internal-token-999"},
            json={"pc_id": "pc-pii-1", "initial_status": "ACTIVE"},
        ).json()["id"]

        ingest = client.post(
            f"/api/v1/internal/calls/{call_id}/transcript",
            headers={"X-Internal-Token": "test-internal-token-999"},
            json={
                "turn_index": 0,
                "speaker": "CALLER",
                "text": "My phone is 9 8 7 6 5 4 3 2 1 0 please confirm",
                "is_final": True,
            },
        )
        assert ingest.status_code == 200

        detail = client.get(f"/api/v1/calls/{call_id}")
        assert detail.status_code == 200
        stored_text = detail.json()["transcript_turns"][0]["text"]
        assert "9 8 7 6 5" not in stored_text
        assert "9876543210" not in stored_text
        assert "+91 ••••••3210" in stored_text


def test_voice_worker_production_rejects_default_token_and_hides_docs() -> None:
    settings = VoiceWorkerSettings(
        app_env="production",
        internal_service_token="dev-internal-token-change-me",
        cors_origins_raw="http://localhost:5173",
    )
    assert settings.is_internal_token_safe() is False
    assert settings.cors_allowed_origins == ["http://localhost:5173"]

    with TestClient(create_voice_app(settings=settings)) as client:
        assert client.get("/openapi.json").status_code == 404
        assert client.get("/docs").status_code == 404
        assert (
            client.get(
                "/sessions",
                headers={"X-Internal-Token": "dev-internal-token-change-me"},
            ).status_code
            == 503
        )


def test_comma_separated_cors_origins_env_parsing(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("CORS_ORIGINS", "http://localhost:5173,http://127.0.0.1:5173")
    loaded = Settings()
    assert loaded.cors_origins == ["http://localhost:5173", "http://127.0.0.1:5173"]

    monkeypatch.setenv("CORS_ORIGINS", '["https://clinic.example.com"]')
    loaded_json = Settings()
    assert loaded_json.cors_origins == ["https://clinic.example.com"]


def test_vercel_cors_preflight_allows_tunnel_header(tmp_path: Path) -> None:
    settings = _prepare_settings(
        tmp_path / "cors_preflight.db",
        app_env="production",
        cors_origins=["https://medicall-ai.vercel.app"],
    )
    with TestClient(create_app(settings)) as api_client:
        preflight = api_client.options(
            "/api/v1/health",
            headers={
                "Origin": "https://medicall-ai.vercel.app",
                "Access-Control-Request-Method": "GET",
                "Access-Control-Request-Headers": "content-type,ngrok-skip-browser-warning",
            },
        )
        assert preflight.status_code == 200
        assert (
            preflight.headers.get("access-control-allow-origin") == "https://medicall-ai.vercel.app"
        )
        allowed_hdrs = (preflight.headers.get("access-control-allow-headers") or "").lower()
        assert "ngrok-skip-browser-warning" in allowed_hdrs

    voice_settings = VoiceWorkerSettings(
        app_env="production",
        internal_service_token="strong-prod-token-12345",
        cors_origins_raw="https://medicall-ai.vercel.app",
    )
    with TestClient(create_voice_app(settings=voice_settings)) as voice_client:
        voice_preflight = voice_client.options(
            "/webrtc/offer",
            headers={
                "Origin": "https://medicall-ai.vercel.app",
                "Access-Control-Request-Method": "POST",
                "Access-Control-Request-Headers": "content-type,ngrok-skip-browser-warning",
            },
        )
        assert voice_preflight.status_code == 200
        assert (
            voice_preflight.headers.get("access-control-allow-origin")
            == "https://medicall-ai.vercel.app"
        )
        allowed_voice_hdrs = (
            voice_preflight.headers.get("access-control-allow-headers") or ""
        ).lower()
        assert "ngrok-skip-browser-warning" in allowed_voice_hdrs
