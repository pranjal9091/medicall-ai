# MediCall AI — System Architecture & Engineering Blueprint

> **Document Status:** Milestone 0 (Architecture & Planning)
> **Workspace:** `/Users/pranjalsingh/Desktop/nexovAI`
> **Note on Verification:** Package versions and Pipecat 1.17.0 APIs referenced below were verified against PyPI, npm, and official Pipecat documentation during Milestone 0. No application runtime code has been installed or executed yet.

---

## A. Architecture Blueprint

### 1. Overall System Architecture

MediCall AI separates **real-time media/AI orchestration**, **deterministic business logic & persistence**, and the **browser clinical operations interface** into three decoupled runtime boundaries:

```mermaid
flowchart LR
    subgraph Browser["Browser Client (React + TypeScript + Vite)"]
        UI["Operational Dashboard\n(7 Modules)"]
        SDK["@pipecat-ai/client-js + client-react\nSmallWebRTCTransport (Opus + RTVI DataChannel)"]
    end

    subgraph VoiceWorker["Voice Worker (services/voice-worker :8001)"]
        Signaling["FastAPI WebRTC Signaling\nPOST/PATCH /webrtc/offer"]
        SessionMgr["Isolated CallSessionRuntime\n(1 SmallWebRTCConnection + 1 PipelineTask / call)"]
        Pipeline["Pipecat Pipeline\nSmallWebRTC -> RTVI -> ElevenLabs STT\n-> Silero VAD + SmartTurn -> Gemini LLM\n-> ElevenLabs TTS -> SmallWebRTC"]
        PhoneGate["Deterministic Phone Confirmation Gate\n(Observes real STT + TTS frames)"]
        Telemetry["AgentStateObserver + MetricsObserver"]
    end

    subgraph BackendAPI["Backend API & Control Plane (services/api :8000)"]
        RestAPI["FastAPI REST API (/api/v1/*)"]
        Domain["Deterministic Domain Services\nAvailability / Booking / Cancellation / CallSessions"]
        EventHub["WebSocket Event Hub (/ws/v1/events)"]
        DB[("SQLite (WAL Mode)\nSQLAlchemy Async + Alembic\n(PostgreSQL-ready)")]
    end

    subgraph External["External Voice & LLM Providers"]
        EL_STT["ElevenLabs Realtime STT (WebSocket)"]
        Gemini["Google Gemini API (GoogleLLMService)"]
        EL_TTS["ElevenLabs Streaming TTS (WebSocket)"]
    end

    SDK <-->|"WebRTC Opus Audio + RTVI DataChannel"| Pipeline
    SDK <-->|"SDP Offer + Trickle ICE"| Signaling
    Pipeline <--> EL_STT
    Pipeline <--> Gemini
    Pipeline <--> EL_TTS
    SessionMgr --> PhoneGate
    SessionMgr -->|"Tool Calls & Verified Session State (HTTP + Idempotency-Key)"| RestAPI
    Telemetry -->|"Internal Event Push (X-Internal-Token)"| RestAPI
    UI <-->|"REST Queries & Mutations"| RestAPI
    UI <-->|"Live Dashboard Telemetry"| EventHub
    RestAPI --> Domain --> DB
    RestAPI --> EventHub
```

**Why Three Logical Boundaries (and Single DB Writer)?**
1. **CPU/Event-Loop Isolation:** `aiortc` Opus media handling, resampling, `SileroVADAnalyzer` ONNX inference, and `LocalSmartTurnAnalyzerV3` (~65 ms CPU inference) execute in `services/voice-worker`, keeping `services/api` REST and WebSocket responsiveness unaffected by active voice calls.
2. **Single SQLite Writer:** Only `services/api` connects to SQLite (`WAL` mode + `busy_timeout`). The voice worker never writes directly to business tables; every tool call crosses a typed HTTP boundary with explicit `call_session_id` verification and `Idempotency-Key` headers.
3. **Independent Testability:** Backend booking, concurrency locking, idempotency, and ownership rules can be verified deterministically with `pytest` and `httpx` without spinning up WebRTC peers or live audio.

---

### 2. Voice Pipeline Architecture (Pipecat 1.17.0)

Every inbound browser call creates an isolated `CallSessionRuntime` bound to a single `SmallWebRTCConnection` (`pc_id`). No mutable conversational or verification state is shared across calls.

**Verified Pipecat Frame Pipeline Order:**

```text
transport.input()                       # SmallWebRTCTransport audio (16kHz PCM) + DataChannel
  -> rtvi_processor                     # RTVIProcessor: client-ready handshake & RTVI actions
  -> stt_service                        # ElevenLabsRealtimeSTTService (WebSocket, CommitStrategy.MANUAL)
  -> user_aggregator                    # LLMContextAggregatorPair.user() + SileroVADAnalyzer + LocalSmartTurnAnalyzerV3
  -> llm_service                        # GoogleLLMService (gemini-2.5-flash, temperature=0.2, thinking_budget=0)
  -> tts_service                        # ElevenLabsTTSService (WebSocket, eleven_flash_v2_5)
  -> transport.output()                 # SmallWebRTCTransport audio out (24kHz -> Opus) + RTVI DataChannel
  -> assistant_aggregator               # LLMContextAggregatorPair.assistant() (persists assistant + tool history)
```

**Pipeline Task & Observers:**
- `PipelineParams(audio_in_sample_rate=16000, audio_out_sample_rate=24000, enable_metrics=True, enable_usage_metrics=True)`
- **Observers attached to `PipelineTask`:**
  1. `RTVIObserver(rtvi_processor)`: Translates speaking state, interim/final transcripts, `llm-function-call-started` / `in-progress` / `stopped`, and metrics to browser RTVI messages over the WebRTC DataChannel.
  2. `AgentStateObserver(BaseObserver)`: Derives the canonical 5-state machine (`LISTENING -> PROCESSING -> EXECUTING_TOOL -> SPEAKING -> LISTENING`), feeds `SessionPhoneTracker`, and ships masked call telemetry/metrics (`TTFBMetricsData`, `ProcessingMetricsData`) to `services/api`.
  3. `MetricsLogObserver`: Structured local latency diagnostics.

**Turn-Taking, Barge-In & Phone-Digit Pause Handling:**
- In Pipecat 1.0+, `allow_interruptions` was removed from `PipelineParams`/`TransportParams`; interruptions are controlled via `LLMUserAggregatorParams` and user turn start/stop strategies.
- `SileroVADAnalyzer` (`confidence=0.7`, `start_secs=0.2`, `stop_secs=0.5`, `min_volume=0.6`) pairs with `TurnAnalyzerUserTurnStopStrategy(turn_analyzer=LocalSmartTurnAnalyzerV3())` so callers pausing briefly mid-phone-number ("555 ... 019 ... 2345") are not prematurely interrupted.
- When a caller speaks during TTS output, the turn-start strategy emits an `InterruptionFrame`, canceling active Gemini generation, resetting the ElevenLabs TTS WebSocket context, and flushing buffered audio from `SmallWebRTCTransport`.
- During active booking/cancellation mutations, `FunctionCallInProgressFrame` runs with `interruptible=False` (Pipecat default) so database commits are never aborted mid-flight.

---

### 3. Backend Architecture (`services/api`)

Layered FastAPI architecture:
1. **Transport / Router Layer (`app/api/v1/`)**: Request parsing (Pydantic v2), response serialization, `Idempotency-Key` extraction, internal token validation (`X-Internal-Token`), and WebSocket subscription (`/ws/v1/events`).
2. **Domain Service Layer (`app/services/`)**:
   - `AvailabilityService`: Normalizes date/specialty/doctor filters, computes eligible future slots respecting clinic lead times.
   - `BookingService`: Independently verifies `call_session.phone_confirmed`, executes atomic slot claim (`UPDATE ... WHERE status='AVAILABLE' AND version=:v`), checks duplicate/overlapping caller bookings, creates `appointments` + confirmation code, and records `idempotency_records`.
   - `CancellationService`: Independently verifies `call_session.phone_confirmed`, enforces appointment ownership (`appointment.caller_phone_e164 == confirmed_phone_e164`), enforces valid state transitions (`CONFIRMED -> CANCELLED`), and atomically releases the `doctor_slots` row.
   - `CallSessionService`: Persists call lifecycles, masked phone state, transcript turns, tool logs, and latency aggregates, and publishes real-time events to `EventHub`.
3. **Persistence Layer (`app/db/` + `app/repositories/`)**: SQLAlchemy 2.x async engine + Alembic migrations; database-agnostic repository interfaces tested against SQLite WAL (with explicit transaction boundaries ready for PostgreSQL).

---

### 4. Frontend Architecture & Product Design System (`apps/web`)

#### Technical Architecture
- **Stack:** React 18.3, TypeScript 5.7, Vite 7.3, Tailwind CSS 3.4, React Router 6.29, and TanStack Query 5.67.
- **State Separation:**
  - `RealtimeEventsProvider` (`src/hooks/useRealtimeEvents.ts`): Owns a single multiplexed `/ws/v1/events` WebSocket connection (ping heartbeat + reconnect backoff + TanStack Query cache invalidation).
  - `LiveVoicePage` (`src/pages/LiveVoicePage.tsx`): Owns native `RTCPeerConnection` + `'chat'` `RTCDataChannel` (RTVI v2 `client-ready`, `1000ms` `"ping"` keepalives, `disconnect-bot`, real RTVI transcript/bot/function-call envelopes), Web Audio `AnalyserNode` microphone/remote stream amplitude visualization, and honest `Provider Sandbox` diagnostics when server keys are missing.
  - Typed REST `api` client (`src/api/client.ts`): Queries Overview metrics, Doctors, Appointments, Call History, Tool Activity, and Voice Worker `/health`, plus optional runtime `sessionStorage` `X-Admin-Token` support for staff cancellations.
- **Implemented 5 Operational Routes:**
  1. **Overview (`/`)**: Practice KPIs, recent appointments (`start_at_utc`/`end_at_utc`), live tool activity feed, and on-duty doctor snapshot.
  2. **Live Voice (`/voice`)**: SmallWebRTC audio console (`/webrtc/offer`), real-time mic waveform visualizer, verified phone indicator, and real RTVI transcript feed.
  3. **Appointments (`/appointments`)**: Searchable/filterable table, detail inspection modal, and staff cancellation modal (`POST /api/v1/appointments/{id}/cancel`).
  4. **Doctors (`/doctors`)**: Physician roster cards and schedule availability modal.
  5. **Call History (`/calls`)**: Call session audit table (`CALLER`/`AGENT`/`SYSTEM` masked transcripts, barge-in flags, STT/LLM/TTS latencies, and tool execution JSON modal).

---

### 5. Real-Time Communication Strategy & Session Management

- **Browser <-> Voice Worker:** WebRTC (`SmallWebRTCTransport`) over `/webrtc/offer` (`POST` SDP offer, `PATCH` trickle ICE). Audio streams over Opus SRTP; control/RTVI events stream over WebRTC DataChannel.
- **Voice Worker <-> Backend API:** Keep-alive `httpx.AsyncClient` for synchronous tool calls + non-blocking async event batching/forwarding to `POST /api/v1/internal/calls/events` (with bounded queue + retry so telemetry never stalls audio frames).
- **Backend API <-> Dashboard UI:** Single multiplexed WebSocket `/ws/v1/events` broadcasting typed JSON envelopes with heartbeat ping/pong (`20s`) and client resync via REST on reconnect.
- **Session Lifecycle & Cleanup:**
  - `on_client_disconnected` / WebRTC `failed` or `closed` ICE state triggers `PipelineTask.cancel()`, closes ElevenLabs STT/TTS WebSockets, cancels pending timers, and marks `call_sessions.status = 'DISCONNECTED'` with `ended_at`.
  - Orphaned `ACTIVE` sessions exceeding `MAX_CALL_DURATION_SECS` (e.g., 15 min) or missing worker heartbeats are reaped cleanly on startup and periodic background sweeps.

---

### 6. Security Boundaries (Implemented M6 Posture)

1. **Zero Secrets in Browser:** `ELEVENLABS_API_KEY`, `GEMINI_API_KEY`, and `INTERNAL_SERVICE_TOKEN` remain strictly server-side; production JS bundles are verified clean of secrets.
2. **Never Trust the LLM:** Tool arguments from Gemini are treated as untrusted inputs. Confirmation state (`phone_confirmed`), slot availability, duplicate checks, ownership checks, and state transitions are enforced deterministically by backend domain logic and SQLite partial unique constraints.
3. **Deterministic Phone Verification Gate:** `PhoneVerificationCoordinator` and `PhoneVerificationGateProcessor` require finalized STT extraction + spoken agent repetition (`VERIFY_REPETITION`) + caller confirmation (`CONFIRM_CALLER`) before booking/cancelling tools are permitted (`403 PHONE_CONFIRMATION_REQUIRED`).
4. **PII Minimization & Masking:** Normalized E.164 phone numbers enable deterministic ownership matching in SQLite, while logs, tool activity payloads, dashboard tables, and `CallSessionService.ingest_transcript` redact numeric, spaced/hyphenated, and spoken Indian phone digits to `+91 ••••••3210` / `+91 98765 *****`.
5. **Authentication, CORS, WebSocket Origin & Prod Fail-Closed Posture:**
   - `/api/v1/internal/*` and voice worker `/sessions` strictly validate `X-Internal-Token` (`401`/`503`).
   - `verify_admin_token` (`X-Admin-Token` / `Authorization: Bearer`) protects `POST /api/v1/appointments/{id}/cancel` when `ADMIN_API_TOKEN` is set or in `staging`/`production` (failing closed `503` if unconfigured in prod); `verify_worker_boundary_in_prod` protects `/api/v1/calls*` and `/api/v1/tools/(book|cancel)-appointment` in `staging`/`production`.
   - `APP_ENV=production` disables `/docs`, `/redoc`, and `/openapi.json` (`404`) and rejects placeholder tokens (`dev-internal-token-change-me`, `replace-with-*`, `your_*`).
   - WebSocket `/ws/v1/events` enforces `Origin` matching against `cors_origins` (`1008` policy close on violation).
   - **Production Limitation:** Dashboard read routes (`GET /api/v1/appointments`, `/api/v1/calls`, `/api/v1/activity/tools`, `/ws/v1/events`) must be fronted by an authenticating reverse proxy / OIDC gateway outside trusted localhost development.

---

## B. Architecture Decisions (ADRs)

| ID | Decision | Alternatives Considered | Rationale & Compatibility Notes | Trade-offs |
|---|---|---|---|---|
| **ADR-001** | **Decoupled 2-service Python architecture (`services/api` + `services/voice-worker`) + React SPA** | Single monolithic FastAPI process hosting REST + Pipecat + SQLite | Isolates `aiortc` Opus encoding & Silero/SmartTurn ONNX CPU work from REST/WS serving; preserves single-writer SQLite safety; enables independent testing of domain logic. | Slightly more local startup orchestration (solved via `Makefile` / `docker-compose.yml`); ~1–3 ms localhost HTTP hop per tool call. |
| **ADR-002** | **`SmallWebRTCTransport` (`aiortc`) for browser audio** | Daily WebRTC transport; raw WebSocket PCM streaming | Self-contained P2P WebRTC with zero external Daily/LiveKit dependency; native Opus jitter buffering, AEC/NS in browser, and DataChannel RTVI support in Pipecat 1.17.0. | Behind restrictive corporate NATs or Docker bridge networks, requires STUN/TURN + UDP port planning; 1:1 peer model per connection (each call gets an isolated `SmallWebRTCConnection`). |
| **ADR-003** | **Pin Python `>=3.12,<3.14` (e.g., `3.12.12` or `3.13.14`) via `uv` for implementation** | System default Python `3.14.6` | `pipecat-ai 1.17.0`, `aiortc 1.17.0`, `av 19.0.2`, and `onnxruntime 1.32.0` declare 3.14 support on PyPI, but `3.12`/`3.13` provide safer wheel maturity across transitive audio/ML/cloud deps and standard slim Docker base images. (`av 19.0.2` requires `>=3.12`). | Requires `.python-version` pin rather than using default Homebrew Python `3.14.6` on PATH; can widen to `<3.15` once verified with `uv sync`. |
| **ADR-004** | **`ElevenLabsRealtimeSTTService` (`CommitStrategy.MANUAL`) + `SileroVADAnalyzer` + `LocalSmartTurnAnalyzerV3`** | `ElevenLabsSTTService` (HTTP segmented); `CommitStrategy.VAD` (server-side) | Streaming WebSocket STT eliminates HTTP chunk upload latency; Pipecat VAD + Smart Turn ONNX (~65 ms) prevents cutting off callers who pause mid-phone-number while finalizing transcripts immediately on `UserStoppedSpeakingFrame`. | Requires verifying exact `scribe_v2_realtime` vs `scribe_v2` model flag in M1 against live ElevenLabs API. |
| **ADR-005** | **`GoogleLLMService` (`gemini-2.5-flash`, `thinking_budget=0`, `temperature=0.2`)** | `gemini-2.5-pro`; `gemini-3-flash-preview` | Sub-300 ms TTFB with thinking disabled for fast conversational turn-taking, strong native Gemini function calling via `LLMContext`/`ToolsSchema`, predictable instruction adherence. | `gemini-3-flash-preview` (`thinking_level="minimal"`) is a viable upgrade; final model choice benchmarked in M2/M3. |
| **ADR-006** | **`ElevenLabsTTSService` (WebSocket, `eleven_flash_v2_5`, `24kHz`)** | `ElevenLabsHttpTTSService`; `eleven_turbo_v2_5` | WebSocket streaming yields lowest time-to-first-audio, word-level timestamps, and instant context cancellation on caller barge-in (`InterruptionFrame`). | Requires persistent WebSocket lifecycle & reconnect handling on idle/error. |
| **ADR-007** | **SQLite (WAL mode) behind SQLAlchemy Async + Alembic** | Direct `sqlite3` raw SQL; mandatory Postgres in M1 | Zero-setup local development while preserving atomic transactions, `CHECK` constraints, and partial unique indexes; cleanly upgradable to PostgreSQL via `DATABASE_URL`. | SQLite does not support `SELECT ... FOR UPDATE` syntax; concurrency safety relies on single-writer process + `BEGIN IMMEDIATE` / optimistic `version` conditional updates. |
| **ADR-008** | **Strict 3 LLM Tools + Verified-Session Context Hydration for Appointment Lookup *(Pending Confirmation)*** | Adding a 4th read-only LLM tool `find_caller_appointments` | Satisfies BOTH "three appointment tools" (`check_doctor_availability`, `book_appointment`, `cancel_appointment`) AND "find existing appointments using confirmed phone" without trusting the LLM or abusing `cancel_appointment` for reads. Once `phone_confirmed=True` is verified by `SessionPhoneTracker`, `services/voice-worker` queries `GET /api/v1/appointments` and injects confirmed active appointments into `LLMContext`. | If an evaluator expects a visible 4th tool invocation in the Activity Log when checking appointments, adding `find_caller_appointments` as a 4th read-only tool is cleaner. Flagged as a pending decision before M3. |

---

## C. Repository Structure

```text
nexovAI/
├── .env.example
├── .gitignore
├── .dockerignore
├── .python-version                     # Pinned Python 3.13.14 for uv
├── Makefile                            # Unified dev, test, lint, migrate, seed commands
├── README.md                           # Setup, architecture overview, security & runbooks
├── SUMMARY.md                          # Concise M0–M6 summary and verdict
├── docker-compose.yml                  # Multi-container api + voice-worker + web (Nginx)
├── docs/
│   ├── ARCHITECTURE.md                 # System architecture blueprint (this document)
│   ├── DEMO_SCRIPT.md                  # 3-minute walkthrough script
│   ├── SUBMISSION_CHECKLIST.md         # Requirement & security verification matrix
│   ├── api-contracts.md                # REST & tool API contracts
│   ├── realtime-events.md              # WebSocket envelope specification
│   ├── voice-worker.md                 # Voice pipeline details
│   └── audits/                         # M3–M5 verification & audit logs
├── services/
│   ├── api/                            # FastAPI Backend Control Plane & Domain Logic
│   │   ├── Dockerfile
│   │   ├── pyproject.toml
│   │   ├── alembic.ini
│   │   ├── alembic/versions/
│   │   └── src/medicall_api/
│   │       ├── main.py                 # FastAPI app, lifespan, CORS, prod docs toggle
│   │       ├── config.py               # Pydantic Settings (NoDecode CORS_ORIGINS, flags)
│   │       ├── dependencies.py         # Auth dependencies (internal + admin token)
│   │       ├── errors.py               # Structured DomainError & HTTP error handlers
│   │       ├── logging_utils.py        # Numeric, spaced, and spoken phone redaction
│   │       ├── db/                     # base.py, session.py, models.py, seed.py, types.py
│   │       ├── schemas/                # appointments.py, calls.py, common.py, doctors.py, events.py
│   │       ├── repositories/           # appointment_repo.py, call_repo.py, doctor_repo.py, idempotency_repo.py
│   │       ├── services/               # phone, availability, booking, cancellation, call_session, event_hub, query
│   │       └── api/v1/                 # health, overview, doctors, appointments, tools, calls, internal_calls, ws
│   └── voice-worker/                   # Pipecat 1.17.0 SmallWebRTC Voice Worker
│       ├── Dockerfile
│       ├── pyproject.toml
│       └── src/medicall_voice/
│           ├── main.py                 # FastAPI signaling + /client static bundle assets
│           ├── config.py               # Provider settings, STUN/TURN, token safety
│           ├── api/routes.py           # /health, /readiness, /sessions, /webrtc/offer, /client
│           ├── prompts/system_prompt.py
│           ├── phone/                  # extractor.py, coordinator.py
│           ├── pipeline/               # builder.py, session_manager.py, observers.py, phone_gate.py
│           ├── tools/                  # schemas.py, handlers.py
│           └── clients/backend_client.py
├── apps/
│   └── web/                            # React 18.3 + TypeScript 5.7 + Vite 7.3 + Tailwind CSS 3.4
│       ├── Dockerfile                  # Multi-stage Vite build -> Nginx SPA + proxy
│       ├── nginx.conf
│       ├── package.json
│       ├── vite.config.ts              # Shared proxy for server & preview modes
│       ├── index.html
│       └── src/
│           ├── main.tsx, App.tsx, index.css
│           ├── api/client.ts
│           ├── lib/utils.ts
│           ├── types/api.ts
│           ├── hooks/useRealtimeEvents.ts
│           ├── components/             # Layout, EmptyState, Modal, StatCard, StatusBadge
│           ├── pages/                  # OverviewPage, LiveVoicePage, AppointmentsPage, DoctorsPage, CallHistoryPage
│           └── test/                   # Vitest component & contract suites
└── tests/                              # Cross-service verification suites
    ├── api/                            # DB, domain concurrency, REST/WS, security hardening
    └── voice/                          # Phone gate, interruption, aiortc loopback, M4 acceptance
```

---

## D. Database Blueprint

### Entity-Relationship Overview

```mermaid
erDiagram
    doctors ||--o{ doctor_slots : "has schedule"
    doctors ||--o{ appointments : "assigned to"
    doctor_slots ||--o{ appointments : "reserved by"
    call_sessions ||--o{ call_transcript_turns : "contains"
    call_sessions ||--o{ tool_execution_logs : "records"
    call_sessions ||--o{ appointments : "books / cancels"

    doctors {
        text id PK
        text slug UK
        text full_name
        text specialty
        text clinic_room
        text timezone
        int slot_duration_minutes
        bool is_active
    }
    doctor_slots {
        text id PK
        text doctor_id FK
        datetime start_at_utc
        datetime end_at_utc
        text status
        int version
    }
    appointments {
        text id PK
        text confirmation_code UK
        text doctor_id FK
        text slot_id FK
        text caller_phone_e164
        text caller_phone_masked
        text patient_name
        text reason_for_visit
        text status
        text booked_via_call_id FK
        text cancelled_via_call_id FK
        int version
    }
    call_sessions {
        text id PK
        text pc_id UK
        text status
        text agent_state
        text caller_phone_e164
        text caller_phone_masked
        bool phone_confirmed
        datetime phone_confirmed_at
        datetime started_at
        datetime ended_at
    }
    call_transcript_turns {
        text id PK
        text call_session_id FK
        int turn_index
        text speaker
        text text
        bool is_final
        bool was_interrupted
    }
    tool_execution_logs {
        text id PK
        text call_session_id FK
        text tool_call_id
        text tool_name
        text idempotency_key
        text status
        text error_code
        float duration_ms
    }
    idempotency_records {
        text idempotency_key PK
        text operation
        text request_hash
        int status_code
        text response_body_json
        datetime expires_at
    }
```

### Critical Constraints & Indexes
1. **`doctor_slots`:**
   - `UNIQUE(doctor_id, start_at_utc)` — prevents duplicate schedule generation.
   - `CHECK(status IN ('AVAILABLE', 'BOOKED', 'BLOCKED'))` and `CHECK(end_at_utc > start_at_utc)`.
   - Index `ix_slots_lookup (doctor_id, status, start_at_utc)`.
2. **`appointments`:**
   - **Partial Unique Index `uq_appointments_active_slot`:** `CREATE UNIQUE INDEX uq_appointments_active_slot ON appointments(slot_id) WHERE status = 'CONFIRMED';` — DB-level guarantee that two callers can never confirm the same slot simultaneously, even if a slot was previously booked and cancelled.
   - `UNIQUE(confirmation_code)` — human-friendly lookup reference (e.g., `MC-482910`).
   - `CHECK(status IN ('CONFIRMED', 'CANCELLED', 'COMPLETED', 'NO_SHOW'))`.
   - Index `ix_appointments_phone_status (caller_phone_e164, status, created_at)`.
3. **Concurrency & Locking Guarantees:**
   - SQLite configured on every connection via `PRAGMA journal_mode=WAL; PRAGMA foreign_keys=ON; PRAGMA busy_timeout=5000;`.
   - Booking transactions execute atomic optimistic/conditional update (`UPDATE doctor_slots SET status='BOOKED', version=version+1 WHERE id=:slot_id AND status='AVAILABLE' AND version=:v`) plus overlap check on `caller_phone_e164` for active `CONFIRMED` appointments in the same time window/same doctor same day.
4. **Idempotency:**
   - `idempotency_records` caches deterministic mutation outcomes keyed by `idempotency_key`; mismatched payload hashes return `422 IDEMPOTENCY_CONFLICT`.

---

## E. API Contract Blueprint

### 1. REST Endpoints (`services/api`, prefix `/api/v1`)

| Method & Path | Purpose | Auth / Notes |
|---|---|---|
| `GET /health` | Liveness & dependency readiness (DB, worker heartbeat, non-secret env check) | Public (redacted) |
| `GET /overview/metrics` | Dashboard KPIs (`active_calls`, `today_bookings`, `today_cancellations`, `avg_e2e_latency_ms`, `tool_success_rate`) | Public / Dashboard |
| `GET /doctors` | List doctors with optional `specialty`, `is_active` filters | Public / Dashboard |
| `GET /doctors/{doctor_id}/slots` | List slots for a doctor filtered by `date_from`, `date_to`, `status` | Public / Dashboard |
| `GET /appointments` | List appointments (`status`, `doctor_id`, `date_from`, `date_to`, or `caller_phone` + `call_session_id`) | If `call_session_id` supplied, enforces `phone_confirmed=True` |
| `POST /appointments` | Dashboard-initiated booking (shares `BookingService` core) | `source="DASHBOARD"` |
| `POST /appointments/{appointment_id}/cancel` | Dashboard-initiated cancellation (shares `CancellationService` core) | `source="DASHBOARD"` |
| `POST /tools/check-doctor-availability` | Business Operation 1 (voice worker + REST) | Validates inputs & returns ranked slots |
| `POST /tools/book-appointment` | Business Operation 2 (voice worker) | Requires `Idempotency-Key` + verified `call_session_id` |
| `POST /tools/cancel-appointment` | Business Operation 3 (voice worker) | Requires `Idempotency-Key` + verified `call_session_id` + ownership |
| `GET /calls` | Paginated call history (`status`, `limit`, `offset`) | Phone masked in summary |
| `GET /calls/{call_session_id}` | Call detail including transcript turns, latency breakdown, tool execution logs | Masked phone |
| `GET /activity/tools` | Recent tool execution audit log (`tool_name`, `status`, `call_session_id`) | Sanitized payloads |
| `POST /internal/calls/register` | Register new WebRTC call session on offer | `X-Internal-Token` |
| `POST /internal/calls/events` | Ingest phone verification transitions, transcripts, tool logs, metrics, end state | `X-Internal-Token` |

### 2. WebRTC Signaling (`services/voice-worker`)

- `POST /webrtc/offer` -> Accepts `SmallWebRTCRequest` (`sdp`, `type`, `pc_id`, `request_data`), creates/binds `CallSessionRuntime`, returns SDP answer + `call_session_id`.
- `PATCH /webrtc/offer` -> Accepts `SmallWebRTCPatchRequest` (`pc_id`, `candidates`), feeds trickle ICE into `SmallWebRTCRequestHandler`.
- `GET /health` -> Worker status, active WebRTC connections count, configured STT/TTS/LLM readiness flags.

### 3. Real-Time WebSocket Contract (`WS /ws/v1/events`)

All server-to-dashboard frames use a uniform typed envelope:
```json
{
  "event_id": "evt_01J...",
  "event_type": "call.state_changed",
  "timestamp_utc": "2026-11-25T18:20:01.120Z",
  "call_session_id": "call_01J...",
  "payload": {}
}
```
Supported `event_type` values:
- `call.started` (`pc_id`, `started_at`)
- `call.state_changed` (`previous_state`, `current_state`: `LISTENING | PROCESSING | EXECUTING_TOOL | SPEAKING | IDLE`)
- `call.phone_candidate` (`caller_phone_masked`)
- `call.phone_confirmed` (`caller_phone_masked`, `confirmed_at`)
- `call.transcript` (`turn_index`, `speaker`, `text`, `is_final`, `was_interrupted`)
- `call.tool_execution` (`tool_call_id`, `tool_name`, `status`, `error_code`, `duration_ms`)
- `call.metrics` (`stt_ttfb_ms`, `llm_ttfb_ms`, `tts_ttfb_ms`, `e2e_turn_ms`)
- `call.ended` (`status`, `duration_seconds`, `disconnect_reason`)
- `appointment.created` / `appointment.cancelled` (`appointment_id`, `confirmation_code`, `doctor_id`, `slot_id`, `status`)

### 4. Mandatory Tool Interfaces (LLM <-> Voice Worker <-> Backend)

#### Tool 1: `check_doctor_availability`
- **Input Schema:**
  - `doctor_name: str | None` (fuzzy matched server-side against active `doctors` only for lookup disambiguation)
  - `doctor_id: str | None`
  - `specialty: str | None` (e.g., `"Cardiology"`, `"Dermatology"`, `"General Practice"`)
  - `preferred_date: str | None` (`YYYY-MM-DD`, defaults to today/next 7 days)
  - `time_of_day: Literal["morning", "afternoon", "evening", "any"] = "any"`
  - `limit: int = 5` (bounded `1..10`)
- **Output Schema:**
  - `status: Literal["AVAILABLE", "NO_SLOTS", "DOCTOR_NOT_FOUND", "AMBIGUOUS_DOCTOR"]`
  - `matched_doctors: list[{doctor_id, full_name, specialty, timezone}]`
  - `recommended_slots: list[{slot_id, doctor_id, doctor_name, specialty, start_at_local, end_at_local, start_at_utc}]`
  - `fallback_suggestions: list[...]` (next nearest available slots if requested day/time is full)
- **Failure / Edge Cases:** `DOCTOR_NOT_FOUND`, `AMBIGUOUS_DOCTOR` (returns candidate doctors for caller clarification), `INVALID_DATE_RANGE` (past date rejected).

#### Tool 2: `book_appointment`
- **Input Schema:**
  - `caller_phone: str` (spoken phone number; normalized to E.164 on backend)
  - `slot_id: str`
  - `doctor_id: str`
  - `patient_name: str | None` (optional polite reference)
  - `reason_for_visit: str | None` (brief triage note, max 200 chars)
  - *(Injected by Voice Worker, NOT controlled by LLM)*: `call_session_id: str`, `idempotency_key: str`
- **Validation Rules:**
  1. Caller phone must normalize cleanly (`INVALID_PHONE_NUMBER`).
  2. Backend checks `call_sessions.phone_confirmed == True` AND `confirmed_phone_e164 == normalized_phone` (`PHONE_CONFIRMATION_REQUIRED`).
  3. Revalidate `doctor.is_active` and `slot.doctor_id == doctor_id` (`SLOT_DOCTOR_MISMATCH`).
  4. Revalidate `slot.start_at_utc > now_utc + 15 min` (`SLOT_IN_PAST`).
  5. Atomic conditional claim on `doctor_slots` (`SLOT_UNAVAILABLE` if lost race, accompanied by fresh alternatives).
  6. Prevent duplicate booking for same caller on overlapping slot or same doctor on same day (`DUPLICATE_BOOKING`).
- **Output Schema:**
  - `status: Literal["BOOKED", "REJECTED"]`
  - `appointment: {appointment_id, confirmation_code, doctor_name, specialty, start_at_local, caller_phone_masked}` (when booked)
  - `error_code: str | None`, `alternative_slots: list[...]` (when rejected for unavailability)

#### Tool 3: `cancel_appointment`
- **Input Schema:**
  - `caller_phone: str`
  - `appointment_id: str | None` (or `confirmation_code: str | None`)
  - `cancellation_reason: str | None`
  - *(Injected by Voice Worker)*: `call_session_id: str`, `idempotency_key: str`
- **Validation Rules:**
  1. Phone confirmation gate must be satisfied (`PHONE_CONFIRMATION_REQUIRED`).
  2. If `appointment_id` and `confirmation_code` are omitted, return caller's active `CONFIRMED` appointments for disambiguation (`APPOINTMENT_SELECTION_REQUIRED`) without mutating state.
  3. Ownership check: `appointment.caller_phone_e164 == confirmed_phone_e164` (`APPOINTMENT_NOT_FOUND` — avoids leaking existence of other patients' appointments).
  4. State transition guard: Only `CONFIRMED` future appointments can become `CANCELLED` (`ALREADY_CANCELLED`, `CANNOT_CANCEL_PAST_APPOINTMENT`).
  5. Atomically sets `appointments.status = 'CANCELLED'` and releases `doctor_slots.status = 'AVAILABLE'`.
- **Output Schema:**
  - `status: Literal["CANCELLED", "SELECTION_REQUIRED", "REJECTED"]`
  - `cancelled_appointment: {...} | None`, `matching_appointments: list[...]` (if disambiguation needed), `error_code: str | None`

---

## F. Voice Conversation Design

### 1. Real-Time Pipeline State Machine

```mermaid
stateDiagram-v2
    [*] --> IDLE
    IDLE --> LISTENING : WebRTC Connected + Greeting Complete
    LISTENING --> PROCESSING : UserStoppedSpeakingFrame (SmartTurn + Final STT)
    PROCESSING --> EXECUTING_TOOL : FunctionCallInProgressFrame
    EXECUTING_TOOL --> PROCESSING : FunctionCallResultFrame
    PROCESSING --> SPEAKING : TTSStartedFrame / BotStartedSpeakingFrame
    SPEAKING --> LISTENING : BotStoppedSpeakingFrame
    SPEAKING --> LISTENING : InterruptionFrame (Caller Barge-In)
    LISTENING --> [*] : Disconnect / Idle Timeout
```

### 2. Core Conversation Flows & Edge Cases

1. **Caller Identification & Explicit Confirmation Gate (Mandatory Before Booking or Cancelling):**
   - Agent greets concisely, offers help with checking availability, booking, or cancelling.
   - Whenever booking, checking existing appointments, or cancelling is needed, Agent asks for the caller's phone number **only** (never pre-populated from browser or account profiles).
   - Caller speaks digits (with natural pauses supported by `LocalSmartTurnAnalyzerV3` + `stop_secs=0.5`).
   - Agent **reads back every single digit clearly** in grouped cadence (e.g., *"I heard five-five-five, zero-one-nine, two-three-four-five. Is that completely correct?"*).
   - `SessionPhoneTracker` checks actual TTS output digits AND awaits an explicit affirmative user turn (`"yes"`, `"correct"`, `"that's right"`).
   - *Edge Case — Caller corrects a digit ("No, the last four are 2346"):* `SessionPhoneTracker` resets confirmation, agent repeats the complete updated number `"555-019-2346"` from start to finish and requires fresh confirmation.
   - *Edge Case — LLM attempts to invoke `book_appointment` / `cancel_appointment` early:* Backend returns `403 PHONE_CONFIRMATION_REQUIRED`, prompting the agent to repeat the full number and obtain explicit confirmation first.
2. **Booking Flow:**
   - Caller states specialty, doctor, or time preference -> Agent invokes `check_doctor_availability`.
   - Agent recommends 2–3 best matching slots concisely in natural speech (never long tables).
   - If phone number is not yet confirmed -> Agent collects, repeats completely, and confirms phone number.
   - Caller chooses a slot -> Agent invokes `book_appointment`.
   - On `BOOKED`: Agent reads back doctor name, local date/time, and confirmation code (`MC-...`).
   - On `SLOT_UNAVAILABLE` (race condition): Agent smoothly apologizes and immediately offers the returned `alternative_slots`.
3. **Finding & Cancelling Flow:**
   - Caller asks to check or cancel an appointment -> Agent collects, repeats completely, and confirms phone number first.
   - Upon deterministic phone confirmation, verified active appointments for that number are hydrated into context (or fetched via verified lookup).
   - If multiple active appointments exist, Agent reads them concisely and asks which one to cancel.
   - Agent asks for final confirmation of the specific appointment before invoking `cancel_appointment`, then confirms cancellation and slot release.
4. **Resilience & Recovery Policies:**
   - **Barge-In:** Any `UserStartedSpeakingFrame` during `SPEAKING` immediately interrupts TTS and flushes WebRTC audio buffer.
   - **Silence / Dead Air:** `12s` idle -> polite prompt (*"Are you still there?"*); `25s` idle -> polite closing and clean disconnect.
   - **Provider Failures:**
     - STT WebSocket drop -> automatic reconnect with exponential backoff (up to 2 attempts) + polite *"Sorry, could you repeat that?"* prompt if audio segment lost.
     - Gemini timeout (`> 6s`) or 429/5xx -> single fast retry, else calm fallback apology asking caller to hold or repeat.
     - TTS WebSocket failure -> context reset + reconnect; if unrecoverable, emit `call.error` RTVI event to browser UI.
     - Tool HTTP timeout (`> 8s`) -> retry **only** if `idempotency_key` is attached; otherwise surface safe error to agent to inform caller.

---

## G. Testing Strategy

| Layer | Framework & Location | Scope & Verification Approach |
|---|---|---|
| **Domain & Concurrency Unit Tests** | `pytest` (`tests/api/unit/`) | Phone E.164 normalization, spoken-word digit matching, `SessionPhoneTracker` state transitions, overlap detection, idempotency hash verification. |
| **Database Race & Integrity Tests** | `pytest` + `asyncio.gather` (`tests/api/db/`) | Simultaneous concurrent `book_appointment` calls on the same `slot_id` (verifying exactly 1 `BOOKED` and $N-1$ `SLOT_UNAVAILABLE`), partial unique index enforcement, cancellation -> rebook slot lifecycle. |
| **Backend REST & WebSocket Integration** | `pytest` + `httpx.AsyncClient` + FastAPI `TestClient` (`tests/api/integration/`) | End-to-end endpoint validation, `403 PHONE_CONFIRMATION_REQUIRED` when unconfirmed, ownership checks, idempotent retries, WebSocket event broadcast assertions. |
| **Voice Pipeline Simulation (Mocked Providers)** | `pytest` + Pipecat `PipelineTask` (`tests/voice/`) | Feed synthetic `TranscriptionFrame` + `UserStartedSpeakingFrame` / `UserStoppedSpeakingFrame` frames with mock LLM/TTS processors to verify: (1) phone repeat-and-confirm gate prevents premature tool commits, (2) tool execution calls backend correctly, (3) `AgentStateObserver` emits exact `LISTENING -> PROCESSING -> EXECUTING_TOOL -> SPEAKING -> LISTENING` transitions, (4) `InterruptionFrame` cancels TTS output. |
| **Frontend Component & Hook Tests** | `Vitest` + React Testing Library (`apps/web/src/test/*.test.tsx`) | Page contracts (`OverviewPage`, `AppointmentsPage`, `DoctorsPage`, `CallHistoryPage`, `LiveVoicePage`), timestamp formatting, speaker badge rendering (`Caller`/`Doctor Assistant`), cancel confirmation modal, and sandbox diagnostics without fake connect greetings. |
| **End-to-End Verification** | Live Python async E2E + `aiortc` loopback (`tests/voice/` & integrated local run) | Full Workflows A–J over live FastAPI `:8000`/`:18000`, Voice Worker `:8001`/`:18001`, Web `:5173`/`:15173`, real SQLite WAL persistence across API restart, WebSocket event broadcast, and WebRTC signaling fail-safe (`503` without keys; live audio call blocked on API keys). |

---

## H. Delivery Status Across Milestones (M0–M6)

| Milestone | Scope & Deliverables | Status |
|---|---|---|
| **M0: Architecture & Planning** | Workspace inspection, Pipecat 1.17.0 & dependency design, `docs/ARCHITECTURE.md`, `SUMMARY.md`, `.gitignore`, `.env.example`. | **Completed** |
| **M1: Toolchain Setup, Database & Core Domain** | `uv` workspace (`services/api`, `services/voice-worker`), Python 3.13, SQLAlchemy Async + Alembic migrations, seed data, Indian phone service, and availability/booking/cancellation engines. | **Completed** |
| **M2: Backend REST API & WebSocket Event Hub** | All `/api/v1/*` endpoints, `/ws/v1/events`, internal worker event ingestion, `X-Internal-Token` auth, and concurrency/idempotency tests. | **Completed** |
| **M3: Pipecat Voice Worker & Phone Gate** | `SmallWebRTCRequestHandler`, `ElevenLabsRealtimeSTTService`, `SileroVADAnalyzer` + `LocalSmartTurnAnalyzerV3`, `GoogleLLMService`, `ElevenLabsTTSService`, `RTVIObserver`, `AgentStateObserver`, `PhoneVerificationGateProcessor`, and closure of all canonical findings `F-01`–`F-11`. | **Completed** |
| **M4: Real Provider & Browser Voice Client** | Real ElevenLabs STT/TTS + Gemini function-calling integration, `/client` browser endpoint, and Scenarios A–J acceptance verification (live cloud calls awaiting user API keys). | **Completed** |
| **M5: React Operations Dashboard** | React 18.3 + TypeScript 5.7 + Vite 7.3 SPA across `/`, `/voice`, `/appointments`, `/doctors`, and `/calls` with WebSocket query synchronization. | **Completed** |
| **M6: Integration, Security & Submission Readiness** | Fixed `AppointmentDTO`/`TranscriptSpeaker`/RTVI DataChannel contracts, enforced admin/prod auth/WS-origin/PII hardening, added `Dockerfile`s + `docker-compose.yml`, authored runbooks & checklists, and verified all offline + local live E2E gates (live external audio awaiting API keys). | **Completed (Conditionally Ready)** |
