# MediCall AI — Milestone 6 Submission Readiness Checklist

## 1. Functional Requirements Verification

| Requirement Area | Verification Evidence | Status |
|---|---|---|
| **Database Schema & Migrations** | Alembic `0001_initial_schema` + `0002_m2_lifecycle_tools` create all 7 tables (`doctors`, `doctor_slots`, `appointments`, `call_sessions`, `call_transcript_turns`, `tool_execution_logs`, `idempotency_records`) in SQLite WAL with FK enforcement and `uq_appointments_active_slot`. | Verified |
| **Deterministic Clinic Seed** | `medicall_api.db.seed` idempotently populates 8 doctors, 240 slots, 5 appointments, and initial call session. | Verified |
| **Doctor Availability Tool** | `POST /api/v1/tools/check-doctor-availability` handles doctor name/specialty/date/time-of-day queries plus deterministic fallback slots. | Verified |
| **Transactional Double-Booking Protection** | Partial unique index + atomic write transaction (`409 SLOT_ALREADY_BOOKED` on race) verified in unit concurrency tests and live HTTP workflow C/D. | Verified |
| **Idempotent Booking & Cancellation** | Repeated `idempotency_key` returns exact original confirmation code (`idempotent_replay=true`, no duplicate rows). | Verified |
| **Phone Verification Gate (`F-01`..`F-11`)** | 3-step state machine (`SUBMIT_NUMBER` -> `VERIFY_REPETITION` -> `CONFIRM_CALLER`) + `PhoneVerificationGateProcessor` blocks unverified bookings (`403 PHONE_CONFIRMATION_REQUIRED`) and prevents wrong-caller cancellation (`403 APPOINTMENT_OWNERSHIP_MISMATCH`). | Verified |
| **WebRTC + Pipecat 1.17.0 Worker** | `SmallWebRTCRequestHandler`, `aiortc` loopback media/DataChannel signaling tests, RTVI v2 (`chat` DataChannel, `ping` keepalives, `function_call_report_level=NAME`), barge-in interruption, and session cleanup verified in pytest; live `/webrtc/offer` missing-key `503 CONFIGURATION_ERROR` verified against running `:18001`. | Verified (Local Audio Path Requires Live Keys) |
| **React Operations Dashboard** | React 18.3 + TypeScript 5.7 + Vite 7.3 SPA across 5 routes (`/`, `/voice`, `/appointments`, `/doctors`, `/calls`) with fixed `AppointmentDTO` timestamps (`start_at_utc`), fixed `CALLER`/`AGENT`/`SYSTEM` transcript speaker rendering, single multiplexed WS `RealtimeEventsProvider`, and compiled `/client` bundle on voice worker. | Verified via Build + Vitest + HTTP |
| **Live External STT/LLM/TTS Call** | `ELEVENLABS_API_KEY` and `GEMINI_API_KEY` are not configured in the workspace environment; end-to-end live audio call with external cloud providers is unexecuted. | **BLOCKED (WAITING_ON_API_KEYS)** |

---

## 2. Security, Privacy & Configuration Verification

| Security Control | Implementation & Test Coverage | Status |
|---|---|---|
| **Staff Admin Auth** | `verify_admin_token` (`X-Admin-Token` / Bearer) protects `POST /api/v1/appointments/{id}/cancel` whenever `ADMIN_API_TOKEN` is set or in `staging`/`production` (fails closed `503` if unset in prod). Tested in `tests/api/test_security_and_hardening.py` + live workflow F. | Verified |
| **Worker Route Boundary** | `verify_worker_boundary_in_prod` enforces `X-Internal-Token` on `/api/v1/calls*`, `/api/v1/tools/book-appointment`, `/api/v1/tools/cancel-appointment` in `staging`/`production` (and all `/api/v1/internal/*` routes always). Tested in pytest. | Verified |
| **Production Fail-Closed Secrets** | Placeholder tokens (`dev-internal-token-change-me`, `replace-with-*`, `your_*`) rejected in prod (`503`) across both services; OpenAPI `/docs`, `/redoc`, `/openapi.json` return `404` when `app_env="production"`. Tested in pytest. | Verified |
| **WebSocket & CORS Hardening** | Strict method/header lists (`disable allow_credentials` if wildcard), comma-separated + JSON `CORS_ORIGINS` env parsing (`NoDecode`), and WebSocket `Origin` validation (`1008` policy close on unauthorized origin). Tested in pytest. | Verified |
| **PII Phone Masking & Bundle Hygiene** | Numeric, chunked/spaced, hyphenated, and spoken Indian phone numbers masked as `+91 ••••••3210` in logs and on transcript ingest (`CallSessionService.ingest_transcript`); frontend bundle contains zero embedded secrets. | Verified |
| **Dashboard Read-Route Auth** | `GET /api/v1/appointments`, `GET /api/v1/calls`, `GET /api/v1/activity/tools`, and `/ws/v1/events` contain masked patient/call data without built-in OIDC/login. **Must** sit behind an authenticating gateway in production. | Documented Limitation |

---

## 3. Deployment & Documentation Artifacts

- `services/api/Dockerfile`, `services/voice-worker/Dockerfile`, `apps/web/Dockerfile`, `apps/web/nginx.conf`, `docker-compose.yml` created and `docker compose config` validated.
- Root `README.md`, `docs/ARCHITECTURE.md`, `docs/DEMO_SCRIPT.md`, `docs/SUBMISSION_CHECKLIST.md`, and concise `SUMMARY.md` authored from verified implementation facts.
