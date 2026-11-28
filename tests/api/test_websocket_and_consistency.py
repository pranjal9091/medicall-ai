"""WebSocket hub reliability tests and post-commit domain event consistency tests."""

from __future__ import annotations

import asyncio
from datetime import timedelta
from unittest.mock import AsyncMock
from zoneinfo import ZoneInfo

import pytest
from starlette.testclient import TestClient

from medicall_api.config import Settings
from medicall_api.db.base import utc_now
from medicall_api.db.models import PhoneVerificationState
from medicall_api.db.seed import seed_database
from medicall_api.db.session import create_db_engine, create_session_factory
from medicall_api.errors import PhoneConfirmationRequiredError, SlotAlreadyBookedError
from medicall_api.main import create_app
from medicall_api.schemas import (
    AvailabilityQuery,
    BookAppointmentCommand,
    CancelAppointmentCommand,
    RealtimeEventEnvelope,
    RealtimeEventType,
)
from medicall_api.services.availability_service import AvailabilityService
from medicall_api.services.booking_service import BookingService
from medicall_api.services.cancellation_service import CancellationService
from medicall_api.services.event_hub import InMemoryWebSocketEventHub
from tests.api.conftest import run_alembic_upgrade

IST = ZoneInfo("Asia/Kolkata")


def test_websocket_multiple_clients_ping_malformed_and_snapshot_recovery(
    db_settings: Settings,
) -> None:
    run_alembic_upgrade(db_settings.database_url)
    anchor = (utc_now().astimezone(IST) + timedelta(days=2)).date()

    async def _seed() -> None:
        engine = create_db_engine(db_settings)
        await seed_database(create_session_factory(engine), anchor_date_local=anchor, days_ahead=5)
        await engine.dispose()

    asyncio.run(_seed())

    app = create_app(db_settings)
    headers = {"X-Internal-Token": db_settings.internal_service_token}

    with TestClient(app) as client:
        with (
            client.websocket_connect("/ws/v1/events") as ws1,
            client.websocket_connect("/ws/v1/events") as ws2,
        ):
            # Ping / Pong & malformed frame safety.
            ws1.send_json({"type": "ping"})
            pong = ws1.receive_json()
            assert pong["type"] == "pong"

            ws1.send_text("not-valid-json")
            err = ws1.receive_json()
            assert err["type"] == "error"
            assert err["code"] == "INVALID_WS_MESSAGE"

            # Create call -> verify both clients receive sanitized CALL_STARTED envelope.
            call_res = client.post("/api/v1/calls", json={"pc_id": "pc-ws-1"})
            assert call_res.status_code == 201
            call_id = call_res.json()["id"]

            ev1 = ws1.receive_json()
            ev2 = ws2.receive_json()
            for ev in (ev1, ev2):
                assert ev["event_type"] == "CALL_STARTED"
                assert ev["call_id"] == call_id
                assert "event_id" in ev
                assert "timestamp" in ev

            # Verify phone, book appointment, and observe sanitized APPOINTMENT_BOOKED.
            client.patch(
                f"/api/v1/internal/calls/{call_id}/phone-verification",
                headers=headers,
                json={"action": "SUBMIT_NUMBER", "raw_phone": "+91 98765 43210"},
            )
            ws1.receive_json()
            ws2.receive_json()

            client.patch(
                f"/api/v1/internal/calls/{call_id}/phone-verification",
                headers=headers,
                json={
                    "action": "VERIFY_REPETITION",
                    "agent_spoken_text": "Confirming +91 98765 43210",
                },
            )
            ws1.receive_json()
            ws2.receive_json()

            client.patch(
                f"/api/v1/internal/calls/{call_id}/phone-verification",
                headers=headers,
                json={"action": "CONFIRM_CALLER", "caller_utterance": "yes"},
            )
            pv1 = ws1.receive_json()
            pv2 = ws2.receive_json()
            assert pv1["event_type"] == "PHONE_VERIFICATION_UPDATED"
            assert "9876543210" not in str(pv1)
            assert pv2["data"]["caller_phone_masked"] == "+91 ••••••3210"

            avail = client.post(
                "/api/v1/tools/check-doctor-availability",
                json={"specialty": "Neurology", "preferred_date": anchor.isoformat()},
            ).json()
            slot = avail["available_slots"][0]

            book_res = client.post(
                "/api/v1/tools/book-appointment",
                headers={"Idempotency-Key": "ws-book-1"},
                json={
                    "caller_phone": "9876543210",
                    "doctor_id": slot["doctor_id"],
                    "slot_id": slot["slot_id"],
                    "call_session_id": call_id,
                },
            )
            assert book_res.status_code == 201
            booked_ev1 = ws1.receive_json()
            booked_ev2 = ws2.receive_json()
            assert booked_ev1["event_type"] == "APPOINTMENT_BOOKED"
            assert booked_ev2["event_type"] == "APPOINTMENT_BOOKED"
            assert "9876543210" not in str(booked_ev1)

            # Drain DOCTOR_AVAILABILITY_UPDATED event.
            avail_ev = ws1.receive_json()
            assert avail_ev["event_type"] == "DOCTOR_AVAILABILITY_UPDATED"

        # After clients disconnect, hub cleans up and a reconnecting client recovers via REST.
        readiness = client.get("/api/v1/system/readiness").json()
        assert readiness["websocket_connections"] == 0

        # Reconnect and recover authoritative state from REST snapshot.
        with client.websocket_connect("/ws/v1/events") as ws_reconnected:
            snapshot = client.get("/api/v1/overview/metrics").json()
            assert snapshot["confirmed_appointments"] == 4
            ws_reconnected.send_json({"type": "ping"})
            assert ws_reconnected.receive_json()["type"] == "pong"


def test_websocket_heartbeat_fires_on_idle_timeout(db_settings: Settings) -> None:
    run_alembic_upgrade(db_settings.database_url)
    fast_hb_settings = db_settings.model_copy(update={"ws_heartbeat_interval_secs": 0.05})
    app = create_app(fast_hb_settings)
    with TestClient(app) as client, client.websocket_connect("/ws/v1/events") as ws:
        hb = ws.receive_json()
        assert hb["event_type"] == "HEARTBEAT"
        assert hb["data"]["status"] == "alive"


async def test_slow_websocket_client_evicted_without_blocking_healthy_clients() -> None:
    hub = InMemoryWebSocketEventHub(
        max_queue_size=2,
        send_timeout_secs=0.05,
        heartbeat_interval_secs=5.0,
    )

    slow_ws = AsyncMock()
    slow_gate = asyncio.Event()

    async def slow_send(_text: str) -> None:
        await slow_gate.wait()

    slow_ws.send_text.side_effect = slow_send

    fast_received: list[str] = []
    fast_ws = AsyncMock()
    fast_ws.send_text.side_effect = lambda txt: fast_received.append(txt)

    slow_id = await hub.connect(slow_ws)
    fast_id = await hub.connect(fast_ws)
    assert hub.connection_count == 2

    # First event goes into slow_ws sender (which blocks inside slow_send), next 2 overflow queue.
    for idx in range(4):
        await hub.publish(
            RealtimeEventEnvelope(
                event_type=RealtimeEventType.SYSTEM_STATUS_UPDATED,
                data={"seq": idx},
            )
        )
        await asyncio.sleep(0.01)

    await asyncio.sleep(0.08)
    assert len(fast_received) == 4
    # Slow client was disconnected cleanly and healthy client remained connected.
    assert hub.connection_count == 1
    assert fast_id in hub._clients
    assert slow_id not in hub._clients
    slow_gate.set()
    await hub.close_all()


async def test_event_consistency_commits_before_broadcast_and_never_emits_on_failure(
    session_factory,
    db_settings: Settings,
    create_doctor_with_slots,
    create_call_session,
) -> None:
    doc, slots = await create_doctor_with_slots(slot_offsets_hours=(24,))
    slot = slots[0]

    published_events: list[RealtimeEventEnvelope] = []

    class RecordingPublisher:
        async def publish(self, event: RealtimeEventEnvelope) -> None:
            # At publish time, the booking/cancellation MUST already be committed!
            async with session_factory() as verify_session:
                avail = await AvailabilityService(
                    session_factory, db_settings
                ).check_doctor_availability(AvailabilityQuery(doctor_id=doc.id))
                if event.event_type == RealtimeEventType.APPOINTMENT_BOOKED:
                    assert all(s.slot_id != slot.id for s in avail.available_slots)
                elif event.event_type == RealtimeEventType.APPOINTMENT_CANCELLED:
                    assert any(s.slot_id == slot.id for s in avail.available_slots)
                assert verify_session is not None
            published_events.append(event)

    publisher = RecordingPublisher()
    booking_svc = BookingService(session_factory, db_settings, event_publisher=publisher)
    cancel_svc = CancellationService(session_factory, db_settings, event_publisher=publisher)

    # 1. Unverified booking fails -> 0 events published.
    unverified_cs = await create_call_session(
        phone="9876543210",
        verification_state=PhoneVerificationState.AWAITING_REPETITION,
    )
    with pytest.raises(PhoneConfirmationRequiredError):
        await booking_svc.book_appointment(
            BookAppointmentCommand(
                caller_phone="9876543210",
                doctor_id=doc.id,
                slot_id=slot.id,
                call_session_id=unverified_cs.id,
                idempotency_key="cons-fail-1",
            )
        )
    assert published_events == []

    # 2. Successful booking -> commits BEFORE APPOINTMENT_BOOKED publishes.
    cs = await create_call_session(phone="9876543210")
    booked = await booking_svc.book_appointment(
        BookAppointmentCommand(
            caller_phone="9876543210",
            doctor_id=doc.id,
            slot_id=slot.id,
            call_session_id=cs.id,
            idempotency_key="cons-ok-1",
        )
    )
    assert [e.event_type for e in published_events] == [
        RealtimeEventType.APPOINTMENT_BOOKED,
        RealtimeEventType.DOCTOR_AVAILABILITY_UPDATED,
    ]

    # 3. Failed second booking on occupied slot -> no extra events!
    cs2 = await create_call_session(phone="9811122334")
    with pytest.raises(SlotAlreadyBookedError):
        await booking_svc.book_appointment(
            BookAppointmentCommand(
                caller_phone="9811122334",
                doctor_id=doc.id,
                slot_id=slot.id,
                call_session_id=cs2.id,
                idempotency_key="cons-fail-2",
            )
        )
    assert len(published_events) == 2

    # 4. Successful cancellation -> commits BEFORE APPOINTMENT_CANCELLED publishes.
    await cancel_svc.cancel_appointment(
        CancelAppointmentCommand(
            caller_phone="9876543210",
            call_session_id=cs.id,
            appointment_id=booked.appointment.id,
            idempotency_key="cons-cancel-1",
        )
    )
    assert [e.event_type for e in published_events] == [
        RealtimeEventType.APPOINTMENT_BOOKED,
        RealtimeEventType.DOCTOR_AVAILABILITY_UPDATED,
        RealtimeEventType.APPOINTMENT_CANCELLED,
        RealtimeEventType.DOCTOR_AVAILABILITY_UPDATED,
    ]
