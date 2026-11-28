"""Integration tests for call sessions, internal ingestion, overview, and readiness."""

from __future__ import annotations

import asyncio

from httpx import ASGITransport, AsyncClient
from sqlalchemy import func, select

from medicall_api.config import Settings
from medicall_api.db.models import CallTranscriptTurn, ToolExecutionLog
from medicall_api.db.seed import seed_database
from medicall_api.db.session import create_db_engine, create_session_factory
from medicall_api.main import create_app
from tests.api.conftest import run_alembic_upgrade


async def test_call_session_lifecycle_transitions_and_history(db_settings: Settings) -> None:
    await asyncio.to_thread(run_alembic_upgrade, db_settings.database_url)
    app = create_app(db_settings)

    async with (
        app.router.lifespan_context(app),
        AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client,
    ):
        created = await client.post(
            "/api/v1/calls",
            json={"pc_id": "pc-life-1", "initial_status": "INITIALIZING"},
        )
        assert created.status_code == 201
        call_id = created.json()["id"]
        assert created.json()["status"] == "INITIALIZING"

        # Valid transitions: INITIALIZING -> CONNECTING -> ACTIVE -> ENDING -> COMPLETED.
        for target in ("CONNECTING", "ACTIVE", "ENDING", "COMPLETED"):
            res = await client.patch(
                f"/api/v1/calls/{call_id}/status",
                json={"status": target},
            )
            assert res.status_code == 200
            assert res.json()["status"] == target

        assert res.json()["ended_at"] is not None
        assert res.json()["duration_seconds"] >= 0.0

        # Completed session MUST NOT become active again.
        invalid = await client.patch(
            f"/api/v1/calls/{call_id}/status",
            json={"status": "ACTIVE"},
        )
        assert invalid.status_code == 409
        assert invalid.json()["error"]["code"] == "INVALID_STATE_TRANSITION"

        # Call history and detail endpoints.
        hist = await client.get("/api/v1/calls", params={"status": "COMPLETED", "limit": 10})
        assert hist.status_code == 200
        assert hist.json()["pagination"]["total"] == 1
        assert hist.json()["items"][0]["id"] == call_id

        detail = await client.get(f"/api/v1/calls/{call_id}")
        assert detail.status_code == 200
        assert detail.json()["id"] == call_id


async def test_internal_auth_transcript_dedupe_tool_logs_and_overview(
    db_settings: Settings,
) -> None:
    await asyncio.to_thread(run_alembic_upgrade, db_settings.database_url)
    engine = create_db_engine(db_settings)
    await seed_database(create_session_factory(engine))
    await engine.dispose()

    app = create_app(db_settings)
    valid_headers = {"X-Internal-Token": db_settings.internal_service_token}

    async with (
        app.router.lifespan_context(app),
        AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client,
    ):
        call_id = (
            await client.post(
                "/api/v1/calls",
                json={"pc_id": "pc-internal-1", "initial_status": "ACTIVE"},
            )
        ).json()["id"]

        # 1. Missing or wrong X-Internal-Token rejected.
        missing_tok = await client.post(
            f"/api/v1/internal/calls/{call_id}/transcript",
            json={"turn_index": 0, "speaker": "CALLER", "text": "Hi", "is_final": True},
        )
        assert missing_tok.status_code == 401
        assert missing_tok.json()["error"]["code"] == "UNAUTHORIZED_INTERNAL_CALL"

        wrong_tok = await client.post(
            f"/api/v1/internal/calls/{call_id}/transcript",
            headers={"X-Internal-Token": "wrong-secret"},
            json={"turn_index": 0, "speaker": "CALLER", "text": "Hi", "is_final": True},
        )
        assert wrong_tok.status_code == 401

        # 2. Interim updates reuse the same row (no unbounded interim rows), then finalize.
        interim1 = await client.post(
            f"/api/v1/internal/calls/{call_id}/transcript",
            headers=valid_headers,
            json={"turn_index": 0, "speaker": "CALLER", "text": "My num", "is_final": False},
        )
        assert interim1.status_code == 200
        interim2 = await client.post(
            f"/api/v1/internal/calls/{call_id}/transcript",
            headers=valid_headers,
            json={
                "turn_index": 0,
                "speaker": "CALLER",
                "text": "My number is 9876543210",
                "is_final": False,
            },
        )
        assert interim2.status_code == 200
        final1 = await client.post(
            f"/api/v1/internal/calls/{call_id}/transcript",
            headers=valid_headers,
            json={
                "turn_index": 0,
                "speaker": "CALLER",
                "text": "My number is 9876543210",
                "is_final": True,
            },
        )
        assert final1.status_code == 200
        assert final1.json()["deduplicated"] is False

        # Duplicate final transcript is safely deduplicated without inserting another row.
        final_dup = await client.post(
            f"/api/v1/internal/calls/{call_id}/transcript",
            headers=valid_headers,
            json={
                "turn_index": 0,
                "speaker": "CALLER",
                "text": "My number is 9876543210",
                "is_final": True,
            },
        )
        assert final_dup.status_code == 200
        assert final_dup.json()["deduplicated"] is True

        # Conflicting overwrite of finalized turn fails cleanly.
        final_conflict = await client.post(
            f"/api/v1/internal/calls/{call_id}/transcript",
            headers=valid_headers,
            json={
                "turn_index": 0,
                "speaker": "CALLER",
                "text": "Different text",
                "is_final": True,
            },
        )
        assert final_conflict.status_code == 409

        async with app.state.session_factory() as db:
            turn_count = (
                await db.execute(
                    select(func.count(CallTranscriptTurn.id)).where(
                        CallTranscriptTurn.call_session_id == call_id
                    )
                )
            ).scalar_one()
            assert turn_count == 1

        # 3. Internal event deduplication & invalid event rejection.
        evt1 = await client.post(
            f"/api/v1/internal/calls/{call_id}/events",
            headers=valid_headers,
            json={
                "event_id": "evt-agent-1",
                "event_type": "AGENT_STATE_CHANGED",
                "payload": {"agent_state": "LISTENING"},
            },
        )
        assert evt1.status_code == 200
        assert evt1.json()["deduplicated"] is False

        evt1_dup = await client.post(
            f"/api/v1/internal/calls/{call_id}/events",
            headers=valid_headers,
            json={
                "event_id": "evt-agent-1",
                "event_type": "AGENT_STATE_CHANGED",
                "payload": {"agent_state": "LISTENING"},
            },
        )
        assert evt1_dup.status_code == 200
        assert evt1_dup.json()["deduplicated"] is True

        bad_evt = await client.post(
            f"/api/v1/internal/calls/{call_id}/events",
            headers=valid_headers,
            json={"event_type": "NONEXISTENT_EVENT", "payload": {}},
        )
        assert bad_evt.status_code == 422

        # 4. Tool execution ingestion sanitizes raw phones/secrets and upserts lifecycle.
        t_start = await client.post(
            f"/api/v1/internal/calls/{call_id}/tool-executions",
            headers=valid_headers,
            json={
                "tool_call_id": "tc-100",
                "tool_name": "book_appointment",
                "status": "STARTED",
                "input_summary": {
                    "caller_phone": "+919876543210",
                    "api_key": "super-secret",
                    "slot_id": "slot-1",
                },
            },
        )
        assert t_start.status_code == 200
        assert t_start.json()["request_summary"]["caller_phone"] == "+91 ••••••3210"
        assert t_start.json()["request_summary"]["api_key"] == "[REDACTED]"

        t_done = await client.post(
            f"/api/v1/internal/calls/{call_id}/tool-executions",
            headers=valid_headers,
            json={
                "tool_call_id": "tc-100",
                "tool_name": "book_appointment",
                "status": "SUCCEEDED",
                "result_summary": {"confirmation_code": "MC-123456"},
                "duration_ms": 42.5,
            },
        )
        assert t_done.status_code == 200
        assert t_done.json()["status"] == "SUCCEEDED"
        assert t_done.json()["completed_at"] is not None

        async with app.state.session_factory() as db:
            log_count = (
                await db.execute(
                    select(func.count(ToolExecutionLog.id)).where(
                        ToolExecutionLog.call_session_id == call_id
                    )
                )
            ).scalar_one()
            assert log_count == 1

        # 5. Tool activity & Overview metrics & System Health/Readiness.
        activity = await client.get(
            "/api/v1/activity/tools",
            params={"tool_name": "book_appointment", "status": "SUCCEEDED", "call_id": call_id},
        )
        assert activity.status_code == 200
        assert activity.json()["pagination"]["total"] == 1
        assert "9876543210" not in activity.text
        assert "super-secret" not in activity.text

        metrics = await client.get("/api/v1/overview/metrics")
        assert metrics.status_code == 200
        m_data = metrics.json()
        assert m_data["total_appointments"] == 5
        assert m_data["confirmed_appointments"] == 3
        assert m_data["cancelled_appointments"] == 2
        assert m_data["active_calls"] >= 1

        sys_health = await client.get("/api/v1/system/health")
        assert sys_health.status_code == 200
        assert sys_health.json()["status"] == "ok"

        sys_ready = await client.get("/api/v1/system/readiness")
        assert sys_ready.status_code == 200
        assert sys_ready.json()["status"] == "ready"
        assert db_settings.internal_service_token not in sys_ready.text


async def test_internal_auth_fails_safely_when_unconfigured(db_settings: Settings) -> None:
    await asyncio.to_thread(run_alembic_upgrade, db_settings.database_url)
    unconfigured = Settings(
        app_env="production",
        database_url=db_settings.database_url,
        internal_service_token="",
    )
    app = create_app(unconfigured)
    async with (
        app.router.lifespan_context(app),
        AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client,
    ):
        res = await client.post(
            "/api/v1/internal/calls/any-id/events",
            headers={"X-Internal-Token": ""},
            json={"event_type": "CALL_COMPLETED", "payload": {}},
        )
        assert res.status_code == 503
        assert res.json()["error"]["code"] == "INTERNAL_AUTH_NOT_CONFIGURED"


async def test_system_readiness_returns_503_when_database_fails(
    db_settings: Settings,
) -> None:
    from unittest.mock import patch

    await asyncio.to_thread(run_alembic_upgrade, db_settings.database_url)
    app = create_app(db_settings)
    async with app.router.lifespan_context(app):
        with patch(
            "medicall_api.api.v1.health.check_database_health",
            side_effect=RuntimeError("db unreachable"),
        ):
            async with AsyncClient(
                transport=ASGITransport(app=app), base_url="http://test"
            ) as client:
                liveness = await client.get("/api/v1/system/health")
                assert liveness.status_code == 200
                assert liveness.json()["status"] == "ok"

                readiness = await client.get("/api/v1/system/readiness")
                assert readiness.status_code == 503
                assert readiness.json()["status"] == "not_ready"
                assert readiness.json()["database"]["connected"] is False
