# MediCall AI — Real-Time WebSocket & Event Consistency Specification

> **Endpoint:** `WS /ws/v1/events`
> **Implementation:** `InMemoryWebSocketEventHub` (`services/api/src/medicall_api/services/event_hub.py`) + `api/v1/ws.py`.

---

## 1. WebSocket Connection & Frame Contract

### Outbound Event Envelope
Every domain or telemetry broadcast uses:
```json
{
  "event_id": "550e8400-e29b-41d4-a716-446655440000",
  "event_type": "APPOINTMENT_BOOKED",
  "timestamp": "2026-11-26T04:15:00.123456+00:00",
  "call_id": "2c9b...",
  "data": {}
}
```

### Supported `RealtimeEventType` Values

| `event_type` | Trigger | Sanitized `data` Fields |
|---|---|---|
| `CALL_STARTED` | `POST /api/v1/calls` committed | `call_id`, `pc_id`, `status`, `started_at` |
| `CALL_STATE_CHANGED` | Lifecycle transition committed | `previous_status`, `current_status` |
| `CALL_ENDED` | Call enters terminal state | `status`, `ended_at`, `duration_seconds`, `disconnect_reason` |
| `AGENT_STATE_CHANGED` | `AGENT_STATE_CHANGED` internal event | `previous_state`, `current_state` (`IDLE\|LISTENING\|PROCESSING\|EXECUTING_TOOL\|SPEAKING`) |
| `TRANSCRIPT_UPDATED` | Interim upsert or newly finalized turn | `turn_id`, `turn_index`, `speaker`, `text`, `is_final`, `was_interrupted` |
| `TOOL_EXECUTION_STARTED` | Tool `STARTED` persisted | `execution_id`, `tool_call_id`, `tool_name`, `status`, `request_summary` |
| `TOOL_EXECUTION_COMPLETED` | Tool `SUCCEEDED` persisted | `execution_id`, `tool_call_id`, `tool_name`, `status`, `duration_ms`, `request_summary`, `response_summary` |
| `TOOL_EXECUTION_FAILED` | Tool `FAILED` / `REJECTED` persisted | `execution_id`, `tool_call_id`, `tool_name`, `status`, `error_code`, `duration_ms` |
| `PHONE_VERIFICATION_UPDATED` | Phone state machine updated | `verification_status`, `phone_confirmed`, `caller_phone_masked`, `ambiguous` |
| `APPOINTMENT_BOOKED` | `book_appointment` committed (non-replay) | `appointment_id`, `confirmation_code`, `doctor_id`, `doctor_name`, `specialty`, `slot_id`, `start_at_utc`, `caller_phone_masked`, `status` |
| `APPOINTMENT_CANCELLED` | `cancel_appointment` committed (non-replay) | `appointment_id`, `confirmation_code`, `doctor_id`, `doctor_name`, `slot_id`, `caller_phone_masked`, `status`, `cancellation_reason` |
| `DOCTOR_AVAILABILITY_UPDATED` | Slot claimed or released post-commit | `doctor_id`, `slot_id`, `slot_status` (`BOOKED\|AVAILABLE`) |
| `SYSTEM_STATUS_UPDATED` | System status broadcast | Operational status payload |
| `HEARTBEAT` | Idle interval elapsed (`ws_heartbeat_interval_secs`) | `{"status": "alive"}` |

### Inbound Client Frames
- Client heartbeat: `{"type": "ping"}` -> server queues `{"type": "pong", "timestamp": "<ISO-8601 UTC>"}`.
- Malformed JSON / non-object / unsupported commands -> server queues `{"type": "error", "code": "INVALID_WS_MESSAGE"|"UNSUPPORTED_WS_COMMAND", "message": "..."}` without dropping healthy connections.

---

## 2. PII & Secret Sanitization

Before serialization, `sanitize_event_payload` recursively:
- Redacts keys matching `token`, `secret`, `password`, `api_key`, `apikey`, `authorization`, `credential` -> `"[REDACTED]"`.
- Masks keys `caller_phone_e164`, `caller_phone`, `phone`, `raw_phone` -> `"+91 ••••••XXXX"`.
- Masks inline Indian phone patterns inside strings via `mask_phone_in_text`.

---

## 3. Post-Commit Event Consistency & Outbox Readiness

1. Write services (`BookingService`, `CancellationService`, `CallSessionService`) run database mutations inside `run_in_write_transaction` (`BEGIN IMMEDIATE` on SQLite).
2. The transaction commits completely before `run_in_write_transaction` returns.
3. Only after commit succeeds (and `not result.idempotent_replay`) does the service invoke `DomainEventPublisher.publish(...)`.
4. Failures, validation rejections, ownership mismatches, concurrency conflicts, and DB rollbacks raise exceptions before `publish()` is invoked—preventing false success broadcasts.
5. `DomainEventPublisher` is a `Protocol` decoupled from routes and domain logic so an outbox table + relay worker or Redis Pub/Sub broker can replace `InMemoryWebSocketEventHub` without modifying domain services.

---

## 4. Connection Management, Slow Clients & Reconnection Recovery

- **Single-Writer Queue Per Client:** Each connection gets a bounded `asyncio.Queue(maxsize=ws_max_queue_size)` (default `100`) drained by one dedicated sender task with `ws_send_timeout_secs` (default `2.0s`).
- **Slow-Client Protection:** If a stalled client's outbound queue fills up or `send_text` times out, the hub disconnects that slow client (`close(code=1008/1001)`) without blocking healthy clients or growing unbounded memory.
- **Reconnection Recovery Strategy:** Because WebSocket broadcasts are best-effort, dashboard clients must fetch authoritative snapshots on initial connect and after every WebSocket reconnect using:
  - `GET /api/v1/overview/metrics`
  - `GET /api/v1/calls?limit=...` (and `GET /api/v1/calls/{call_id}` for active call view)
  - `GET /api/v1/appointments?limit=...`
  - `GET /api/v1/activity/tools?limit=...`
  - `GET /api/v1/doctors`

---

## 5. Known Delivery Guarantees & Limitations

- **Single-Process In-Memory Hub:** Events are delivered best-effort to connections attached to the same `services/api` process. Multi-worker horizontal scaling (`uvicorn --workers > 1`) is **not supported** until `DomainEventPublisher` is backed by a distributed broker or transactional outbox.
- **Ephemeral In-Flight Queue:** Events buffered in-memory are lost if the API process restarts or a client disconnects mid-stream (mitigated by REST snapshot recovery).
