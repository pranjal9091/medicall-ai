# MediCall AI — REST & Internal API Contracts (Implemented in M1–M2)

> **Status:** Implemented and verified via ASGI tests (`services/api`).
> **Headers:** Every HTTP response includes `X-Request-ID` (propagated from incoming `X-Request-ID` or generated UUIDv4).

---

## 1. Authentication & Security Boundaries

- **Caller Identification:** No login, OTP, or caller-ID headers exist for patients. Callers are identified strictly via spoken Indian phone numbers normalized (`+91XXXXXXXXXX`) and verified through `PhoneVerificationStateMachine`.
- **Internal Voice-Worker Endpoints (`/api/v1/internal/calls/*`):**
  - Require `X-Internal-Token` validated with constant-time `hmac.compare_digest`.
  - Missing or invalid token returns `401 UNAUTHORIZED_INTERNAL_CALL` (token is never logged).
  - If `INTERNAL_SERVICE_TOKEN` is empty, placeholder, or left as the dev default in `staging`/`production`, requests fail safely with `503 INTERNAL_AUTH_NOT_CONFIGURED`.
- **Dashboard Endpoints:** Development/local operational routes have no end-user auth implemented in M2; **do not expose publicly without adding an operational auth proxy/gateway**. All caller phone numbers in dashboard/activity payloads are masked (`+91 ••••••3210`).

---

## 2. Error Envelope & Codes

All domain, validation, and internal errors return:
```json
{
  "error": {
    "code": "PHONE_CONFIRMATION_REQUIRED",
    "message": "Caller phone number must be repeated and explicitly confirmed before booking.",
    "details": {}
  }
}
```

| ErrorCode | HTTP Status | Meaning |
|---|---|---|
| `DOCTOR_NOT_FOUND` | `404` | Doctor missing, inactive, or specialty mismatch |
| `AMBIGUOUS_DOCTOR` | `409` | Multiple active doctors match partial name (`details.candidates`) |
| `SLOT_NOT_FOUND` | `404` | Slot ID does not exist |
| `SLOT_UNAVAILABLE` | `409` | Slot blocked or unavailable (`details.alternative_slots`) |
| `SLOT_ALREADY_BOOKED` | `409` | Slot already claimed (`details.alternative_slots`) |
| `SLOT_DOCTOR_MISMATCH` | `422` | Slot does not belong to specified doctor |
| `SLOT_IN_PAST` | `422` | Slot is past or inside `min_booking_lead_minutes` |
| `PHONE_CONFIRMATION_REQUIRED` | `403` | Missing/unverified `call_session_id` or phone mismatch |
| `INVALID_PHONE_NUMBER` | `422` | Invalid Indian phone length, prefix, or single-digit repeat |
| `AMBIGUOUS_PHONE_NUMBER` | `422` | Ambiguous spoken transcript (uncertainty/compound words) |
| `APPOINTMENT_NOT_FOUND` | `404` | Appointment not found |
| `APPOINTMENT_OWNERSHIP_MISMATCH` | `403` | Confirmed caller phone does not own the appointment |
| `APPOINTMENT_ALREADY_CANCELLED` | `409` | Appointment was already cancelled |
| `DUPLICATE_BOOKING` | `409` | Overlapping time slot or same-doctor same-day confirmed booking |
| `IDEMPOTENCY_CONFLICT` | `409` | Same `Idempotency-Key` reused with a different payload |
| `INVALID_STATE_TRANSITION` | `409` | Illegal call/appointment/tool/transcript/phone transition |
| `INVALID_DATE_RANGE` | `422` | Past date or `date_to < date_from` |
| `INVALID_REQUEST` | `422` | Schema, pagination, or header validation error |
| `CALL_SESSION_NOT_FOUND` | `404` | Call session ID does not exist |
| `UNAUTHORIZED_INTERNAL_CALL` | `401` | Missing or invalid `X-Internal-Token` |
| `INTERNAL_AUTH_NOT_CONFIGURED` | `503` | Internal token missing or unsafe in current environment |
| `DATABASE_BUSY` | `503` | SQLite lock contention exceeded bounded retries |
| `INTERNAL_ERROR` | `500` | Unhandled server exception (details redacted) |

---

## 3. Public & Operational REST Routes (`/api/v1`)

### System & Health
- `GET /api/v1/system/health` -> `200` `ProcessHealthResponse` (`status: "ok"`, `service`, `version`, `timestamp_utc`). Process liveness only (does not touch DB).
- `GET /api/v1/system/readiness` -> `200` (`status: "ready"`) or `503` (`status: "not_ready"`). Verifies DB `SELECT 1`, SQLite WAL/FK pragmas, `websocket_connections`, and non-secret `config` flags.
- `GET /api/v1/health` -> Legacy M1 DB health check preserved for compatibility.

### Doctors
- `GET /api/v1/doctors` — Query params: `name`, `specialty`, `available_date` (`YYYY-MM-DD`, rejects past date), `is_active` (default `true`), `limit` (`1..100`, default `20`), `offset` (`>=0`). Returns `DoctorListResponse` (`items`, `pagination`).
- `GET /api/v1/doctors/{doctor_id}` -> `DoctorDetailResponse` (doctor metadata + up to 20 `upcoming_available_slots`). `404 DOCTOR_NOT_FOUND` if missing.
- `GET /api/v1/doctors/{doctor_id}/availability` — Query params: `preferred_date`, `time_of_day` (`morning|afternoon|evening|any`), `limit` (`1..20`, default `5`). Returns `AvailabilityResult`.

### Appointments
- `GET /api/v1/appointments/lookup` *(Caller-verified lookup)* — Query params: `caller_phone` (required), `call_session_id` (required), `include_past` (default `false`). Enforces `PhoneVerificationState.VERIFIED` matching `caller_phone`; returns `AppointmentLookupResponse` via `CancellationService.find_caller_appointments`.
- `GET /api/v1/appointments` — Query params: `status`, `doctor_id`, `date_from`, `date_to`, `sort_by` (`slot_start|created_at`), `sort_order` (`asc|desc`), `limit` (`1..100`), `offset` (`>=0`). Returns `AppointmentListResponse` with masked phones (`caller_phone_masked`).
- `GET /api/v1/appointments/{appointment_id}` -> `AppointmentDTO` (`404 APPOINTMENT_NOT_FOUND` if missing).

### Mandatory Voice Tool Endpoints
- `POST /api/v1/tools/check-doctor-availability` — Body: `AvailabilityQuery` -> `200` `AvailabilityResult`.
- `POST /api/v1/tools/book-appointment` — Header `Idempotency-Key` (or `idempotency_key` in body; must match if both provided). Body: `BookAppointmentToolRequest` (`caller_phone`, `doctor_id`, `slot_id`, `call_session_id`, optional `patient_name`, `reason_for_visit`). Enforces verified `call_session_id`, atomic slot claim, duplicate protection, and idempotency. Returns `201` on fresh booking (`BookAppointmentResult`), `200` with `idempotent_replay=true` on replay.
- `POST /api/v1/tools/cancel-appointment` — Header `Idempotency-Key` (or `idempotency_key` in body). Body: `CancelAppointmentToolRequest` (`caller_phone`, `call_session_id`, optional `appointment_id`, `confirmation_code`, `cancellation_reason`). Enforces verified phone + ownership + non-guessing multi-match (`status="SELECTION_REQUIRED"`). Returns `200` `CancelAppointmentResult`.

### Call Sessions
- `POST /api/v1/calls` -> `201` `CallSummaryDTO`. Body: `{pc_id?, initial_status: "INITIALIZING"|"CONNECTING"|"ACTIVE"}`.
- `GET /api/v1/calls` — Query params: `status`, `limit` (`1..100`), `offset` (`>=0`) -> `CallListResponse` (most recent first).
- `GET /api/v1/calls/{call_id}` -> `CallDetailResponse` (includes ordered `transcript_turns` and `tool_executions`).
- `PATCH /api/v1/calls/{call_id}/status` — Body: `CallStatusUpdateRequest` (`status`, `disconnect_reason?`, `summary_text?`). Enforces valid lifecycle transitions; terminal states (`COMPLETED`, `FAILED`, `DISCONNECTED`, `TIMED_OUT`) cannot transition back to active states.

### Overview & Tool Activity
- `GET /api/v1/overview/metrics` -> `OverviewMetricsResponse` (`total_appointments`, `confirmed_appointments`, `cancelled_appointments`, `todays_appointments`, `active_calls`, `completed_calls`, `failed_calls`, `generated_at_utc`).
- `GET /api/v1/activity/tools` — Query params: `tool_name`, `status`, `call_id`, `sort_order` (`asc|desc`), `limit` (`1..100`), `offset` (`>=0`) -> `ToolExecutionListResponse` with sanitized summaries.

---

## 4. Internal Voice Worker Endpoints (`/api/v1/internal/calls/{call_id}/*`)

All require valid `X-Internal-Token`.

- `POST /events` — Body: `InternalCallEventRequest` (`event_id?`, `event_type`, `timestamp_utc?`, `payload`). Supports: `CALL_STATE_CHANGED`, `AGENT_STATE_CHANGED`, `TRANSCRIPT_UPDATED`, `TOOL_STARTED`, `TOOL_COMPLETED`, `TOOL_FAILED`, `PHONE_VERIFICATION_UPDATED`, `CALL_COMPLETED`, `CALL_FAILED`. Deduplicates when `event_id` is supplied.
- `POST /transcript` — Body: `TranscriptIngestRequest` (`turn_index`, `speaker`, `text`, `is_final`, `was_interrupted`, optional `stt_latency_ms`, `llm_ttfb_ms`, `tts_ttfb_ms`). Upserts interim updates in place at `(call_id, turn_index)`, deduplicates identical final deliveries, and rejects conflicting overwrites of finalized turns (`409`).
- `POST /tool-executions` — Body: `ToolExecutionIngestRequest` (`tool_call_id`, `tool_name`, `status`, `idempotency_key?`, `input_summary`, `result_summary`, `error_code?`, `started_at_utc?`, `completed_at_utc?`, `duration_ms?`). Sanitizes phones/secrets before persistence and upserts by `(call_id, tool_call_id)`.
- `PATCH /phone-verification` — Body: `PhoneVerificationUpdateRequest` (`action`: `SUBMIT_NUMBER` | `VERIFY_REPETITION` | `CONFIRM_CALLER` | `REJECT_CALLER` | `RESET`, plus action-specific text). Runs M1 `PhoneVerificationStateMachine` server-side so the worker/LLM cannot bypass repetition or explicit caller confirmation.
