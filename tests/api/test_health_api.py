"""FastAPI foundation tests: lifespan, health endpoint, and safe domain error handlers."""

from __future__ import annotations

import asyncio

from fastapi import APIRouter
from httpx import ASGITransport, AsyncClient

from medicall_api.config import Settings
from medicall_api.errors import PhoneConfirmationRequiredError
from medicall_api.main import create_app
from tests.api.conftest import run_alembic_upgrade


async def test_health_endpoint_reports_sqlite_wal_and_no_secrets(
    db_settings: Settings,
) -> None:
    await asyncio.to_thread(run_alembic_upgrade, db_settings.database_url)
    app = create_app(db_settings)

    # Add a probe route dynamically to verify domain exception sanitization.
    probe_router = APIRouter()

    @probe_router.get("/api/v1/_test-domain-error")
    async def _raise_domain_error() -> None:
        raise PhoneConfirmationRequiredError("Phone confirmation missing.")

    app.include_router(probe_router)

    async with app.router.lifespan_context(app):
        transport = ASGITransport(app=app)
        async with AsyncClient(transport=transport, base_url="http://test") as client:
            health_res = await client.get("/api/v1/health")
            assert health_res.status_code == 200
            body = health_res.json()
            assert body["status"] == "ok"
            assert body["database"]["connected"] is True
            assert body["database"]["dialect"] == "sqlite"
            assert body["database"]["journal_mode"] == "wal"
            assert body["database"]["foreign_keys_enabled"] is True
            assert "internal_service_token" not in str(body)

            err_res = await client.get("/api/v1/_test-domain-error")
            assert err_res.status_code == 403
            err_json = err_res.json()
            assert err_json["error"]["code"] == "PHONE_CONFIRMATION_REQUIRED"
            assert "Traceback" not in err_res.text
