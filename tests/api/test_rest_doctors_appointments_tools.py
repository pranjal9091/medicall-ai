"""ASGI integration tests for Doctor, Appointment, Tool, and OpenAPI REST contracts."""

from __future__ import annotations

import asyncio
from datetime import date, timedelta
from zoneinfo import ZoneInfo

import pytest
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient

from medicall_api.config import Settings
from medicall_api.db.base import utc_now
from medicall_api.db.models import PhoneVerificationState
from medicall_api.db.seed import seed_database
from medicall_api.db.session import create_db_engine, create_session_factory
from medicall_api.main import create_app
from tests.api.conftest import run_alembic_upgrade

IST = ZoneInfo("Asia/Kolkata")


async def _setup_seeded_app(db_settings: Settings) -> tuple[FastAPI, date]:
    await asyncio.to_thread(run_alembic_upgrade, db_settings.database_url)
    engine = create_db_engine(db_settings)
    factory = create_session_factory(engine)
    anchor = (utc_now().astimezone(IST) + timedelta(days=2)).date()
    await seed_database(factory, anchor_date_local=anchor, days_ahead=5)
    await engine.dispose()

    app = create_app(db_settings)
    return app, anchor


async def test_doctors_listing_filters_pagination_detail_and_availability(
    db_settings: Settings,
) -> None:
    app, anchor = await _setup_seeded_app(db_settings)
    async with (
        app.router.lifespan_context(app),
        AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client,
    ):
        # OpenAPI schema generation works cleanly.
        openapi = (await client.get("/openapi.json")).json()
        assert "/api/v1/doctors" in openapi["paths"]
        assert "/api/v1/tools/book-appointment" in openapi["paths"]

        # List doctors with pagination + Request-ID header propagation.
        res = await client.get(
            "/api/v1/doctors",
            params={"limit": 3, "offset": 0},
            headers={"X-Request-ID": "req-doc-1"},
        )
        assert res.status_code == 200
        assert res.headers["X-Request-ID"] == "req-doc-1"
        body = res.json()
        assert body["pagination"]["total"] == 8
        assert len(body["items"]) == 3

        # Search by name & filter by specialty & availability date.
        filtered = await client.get(
            "/api/v1/doctors",
            params={
                "name": "Aarav",
                "specialty": "Cardiology",
                "available_date": anchor.isoformat(),
            },
        )
        assert filtered.status_code == 200
        items = filtered.json()["items"]
        assert len(items) == 1
        doc_id = items[0]["id"]

        # Doctor detail endpoint.
        detail = await client.get(f"/api/v1/doctors/{doc_id}")
        assert detail.status_code == 200
        assert detail.json()["full_name"] == "Dr. Aarav Sharma"
        assert len(detail.json()["upcoming_available_slots"]) > 0

        # Availability endpoint for doctor.
        avail = await client.get(
            f"/api/v1/doctors/{doc_id}/availability",
            params={"preferred_date": anchor.isoformat(), "time_of_day": "morning"},
        )
        assert avail.status_code == 200
        assert avail.json()["status"] == "AVAILABLE"
        assert len(avail.json()["available_slots"]) >= 1

        # Missing doctor returns structured 404.
        missing = await client.get("/api/v1/doctors/nonexistent-id")
        assert missing.status_code == 404
        assert missing.json()["error"]["code"] == "DOCTOR_NOT_FOUND"

        # Pagination validation boundaries.
        bad_page = await client.get("/api/v1/doctors", params={"limit": 500})
        assert bad_page.status_code == 422
        assert bad_page.json()["error"]["code"] == "INVALID_REQUEST"


async def test_tools_booking_lookup_and_cancellation_end_to_end_http(
    db_settings: Settings,
) -> None:
    app, anchor = await _setup_seeded_app(db_settings)
    headers = {"X-Internal-Token": db_settings.internal_service_token}

    async with (
        app.router.lifespan_context(app),
        AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client,
    ):
        # 1. Check availability via mandatory tool endpoint.
        avail_res = await client.post(
            "/api/v1/tools/check-doctor-availability",
            json={
                "specialty": "Dermatology",
                "preferred_date": anchor.isoformat(),
                "time_of_day": "morning",
                "limit": 3,
            },
        )
        assert avail_res.status_code == 200
        avail_data = avail_res.json()
        assert avail_data["status"] == "AVAILABLE"
        slot = avail_data["available_slots"][0]

        # 2. Create call session and verify phone confirmation enforcement.
        call_res = await client.post("/api/v1/calls", json={"pc_id": "pc-http-1"})
        assert call_res.status_code == 201
        call_id = call_res.json()["id"]

        # Attempt booking BEFORE phone verification -> 403 PHONE_CONFIRMATION_REQUIRED.
        unverified_book = await client.post(
            "/api/v1/tools/book-appointment",
            headers={"Idempotency-Key": "http-book-unverified"},
            json={
                "caller_phone": "9876543210",
                "doctor_id": slot["doctor_id"],
                "slot_id": slot["slot_id"],
                "call_session_id": call_id,
            },
        )
        assert unverified_book.status_code == 403
        assert unverified_book.json()["error"]["code"] == "PHONE_CONFIRMATION_REQUIRED"

        # Attempt caller lookup BEFORE phone verification -> 403.
        unverified_lookup = await client.get(
            "/api/v1/appointments/lookup",
            params={"caller_phone": "9876543210", "call_session_id": call_id},
        )
        assert unverified_lookup.status_code == 403
        assert unverified_lookup.json()["error"]["code"] == "PHONE_CONFIRMATION_REQUIRED"

        # Complete deterministic 3-step phone verification via internal endpoint.
        await client.patch(
            f"/api/v1/internal/calls/{call_id}/phone-verification",
            headers=headers,
            json={"action": "SUBMIT_NUMBER", "raw_phone": "98765 43210"},
        )
        await client.patch(
            f"/api/v1/internal/calls/{call_id}/phone-verification",
            headers=headers,
            json={
                "action": "VERIFY_REPETITION",
                "agent_spoken_text": "Repeating +91 98765 43210, is that right?",
            },
        )
        verify_res = await client.patch(
            f"/api/v1/internal/calls/{call_id}/phone-verification",
            headers=headers,
            json={"action": "CONFIRM_CALLER", "caller_utterance": "Yes, correct"},
        )
        assert verify_res.status_code == 200
        assert verify_res.json()["verification_status"] == PhoneVerificationState.VERIFIED.value
        assert verify_res.json()["phone_confirmed"] is True

        # Missing Idempotency-Key fails validation.
        no_idem = await client.post(
            "/api/v1/tools/book-appointment",
            json={
                "caller_phone": "9876543210",
                "doctor_id": slot["doctor_id"],
                "slot_id": slot["slot_id"],
                "call_session_id": call_id,
            },
        )
        assert no_idem.status_code == 422

        # 3. Book appointment via tool endpoint -> 201 Created.
        book_res = await client.post(
            "/api/v1/tools/book-appointment",
            headers={"Idempotency-Key": "http-book-1"},
            json={
                "caller_phone": "+91 98765 43210",
                "doctor_id": slot["doctor_id"],
                "slot_id": slot["slot_id"],
                "call_session_id": call_id,
                "patient_name": "Anika Sen",
            },
        )
        assert book_res.status_code == 201
        booked = book_res.json()
        assert booked["status"] == "BOOKED"
        assert booked["idempotent_replay"] is False
        appt_id = booked["appointment"]["id"]
        assert booked["appointment"]["caller_phone_masked"] == "+91 ••••••3210"

        # Identical retry returns 200 with idempotent_replay=True.
        replay_res = await client.post(
            "/api/v1/tools/book-appointment",
            headers={"Idempotency-Key": "http-book-1"},
            json={
                "caller_phone": "9876543210",
                "doctor_id": slot["doctor_id"],
                "slot_id": slot["slot_id"],
                "call_session_id": call_id,
                "patient_name": "Anika Sen",
            },
        )
        assert replay_res.status_code == 200
        assert replay_res.json()["idempotent_replay"] is True
        assert replay_res.json()["appointment"]["id"] == appt_id

        # 4. Caller appointment lookup returns confirmed appointment with masked phone.
        lookup_res = await client.get(
            "/api/v1/appointments/lookup",
            params={"caller_phone": "9876543210", "call_session_id": call_id},
        )
        assert lookup_res.status_code == 200
        assert len(lookup_res.json()["appointments"]) == 1
        assert lookup_res.json()["appointments"][0]["id"] == appt_id

        # 5. Dashboard listing & detail endpoints mask phone numbers.
        list_res = await client.get(
            "/api/v1/appointments",
            params={"status": "CONFIRMED", "doctor_id": slot["doctor_id"], "limit": 10},
        )
        assert list_res.status_code == 200
        assert any(item["id"] == appt_id for item in list_res.json()["items"])
        assert "9876543210" not in list_res.text

        detail_res = await client.get(f"/api/v1/appointments/{appt_id}")
        assert detail_res.status_code == 200
        assert detail_res.json()["id"] == appt_id

        # 6. Ownership rejection when a different verified caller tries to cancel.
        stranger_call = (await client.post("/api/v1/calls", json={"pc_id": "pc-http-2"})).json()[
            "id"
        ]
        await client.patch(
            f"/api/v1/internal/calls/{stranger_call}/phone-verification",
            headers=headers,
            json={"action": "SUBMIT_NUMBER", "raw_phone": "9811122334"},
        )
        await client.patch(
            f"/api/v1/internal/calls/{stranger_call}/phone-verification",
            headers=headers,
            json={
                "action": "VERIFY_REPETITION",
                "agent_spoken_text": "Confirming 98111 22334",
            },
        )
        await client.patch(
            f"/api/v1/internal/calls/{stranger_call}/phone-verification",
            headers=headers,
            json={"action": "CONFIRM_CALLER", "caller_utterance": "yes"},
        )

        stranger_cancel = await client.post(
            "/api/v1/tools/cancel-appointment",
            headers={"Idempotency-Key": "http-cancel-stranger"},
            json={
                "caller_phone": "9811122334",
                "call_session_id": stranger_call,
                "appointment_id": appt_id,
            },
        )
        assert stranger_cancel.status_code == 403
        assert stranger_cancel.json()["error"]["code"] == "APPOINTMENT_OWNERSHIP_MISMATCH"

        # 7. Owner cancels via tool endpoint successfully.
        owner_cancel = await client.post(
            "/api/v1/tools/cancel-appointment",
            headers={"Idempotency-Key": "http-cancel-owner"},
            json={
                "caller_phone": "9876543210",
                "call_session_id": call_id,
                "appointment_id": appt_id,
                "cancellation_reason": "Schedule changed",
            },
        )
        assert owner_cancel.status_code == 200
        assert owner_cancel.json()["status"] == "CANCELLED"
        assert owner_cancel.json()["cancelled_appointment"]["status"] == "CANCELLED"


@pytest.mark.asyncio
async def test_admin_appointment_cancellation_endpoint(
    db_settings: Settings,
) -> None:
    """Verify administrative cancellation endpoint releases slot and transitions status."""
    app, _anchor = await _setup_seeded_app(db_settings)

    async with (
        app.router.lifespan_context(app),
        AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client,
    ):
        # 1. Fetch confirmed appointment from seeded database
        appts_res = await client.get("/api/v1/appointments?status=CONFIRMED&limit=1")
        assert appts_res.status_code == 200
        items = appts_res.json()["items"]
        assert len(items) >= 1
        target_appt = items[0]
        appt_id = target_appt["id"]

        # 2. Cancel appointment via administrative endpoint
        cancel_res = await client.post(
            f"/api/v1/appointments/{appt_id}/cancel",
            json={"cancellation_reason": "Administrative staff cancellation"},
        )
        assert cancel_res.status_code == 200
        data = cancel_res.json()
        assert data["id"] == appt_id
        assert data["status"] == "CANCELLED"
        assert data["cancellation_reason"] == "Administrative staff cancellation"

        # 3. Repeated cancellation fails with 409 APPOINTMENT_ALREADY_CANCELLED
        repeat_res = await client.post(
            f"/api/v1/appointments/{appt_id}/cancel",
            json={"cancellation_reason": "Second attempt"},
        )
        assert repeat_res.status_code == 409
        assert repeat_res.json()["error"]["code"] == "APPOINTMENT_ALREADY_CANCELLED"
