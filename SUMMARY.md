# MediCall AI — Project Summary

## Platform Architecture
- **Control-Plane API (`services/api`):** Python 3.13 + FastAPI + SQLAlchemy 2.x async engine on SQLite WAL (`PRAGMA journal_mode=wal`, foreign keys enabled).
- **Schema & Seed:** Alembic (`0001_initial_schema`, `0002_m2_lifecycle_tools`) manages 7 tables including `uq_appointments_active_slot`; deterministic seed loads 8 doctors, 240 slots, 5 appointments, and 1 call session.
- **Domain Guarantees:** Deterministic availability lookup, ACID slot booking with idempotency keys, ownership-guarded cancellation (`403 APPOINTMENT_OWNERSHIP_MISMATCH`), 3-step Indian phone verification, and `/ws/v1/events`.
- **Voice Worker (`services/voice-worker`):** Pipecat 1.17.0 `SmallWebRTCTransport` (`aiortc`) integrating `ResilientElevenLabsRealtimeSTTService` (`scribe_v2_realtime`), Silero VAD + LocalSmartTurn v3, configurable Google Gemini tools (`thinking_budget` scoped to `gemini-2.5*`, `thinking_level` defaults for Gemini 3+), ElevenLabs Flash TTS (`eleven_flash_v2_5`), `PhoneVerificationGateProcessor`, `AgentStateObserver`, and RTVI v2 (`chat` DataChannel).
- **M3 Closure:** All canonical audit findings (`F-01` through `F-11`) remain verified fixed via unit, `aiortc` loopback, and interruption/concurrency suites.
- **Clinic Dashboard (`apps/web`):** React 18.3, TypeScript 5.7, Vite 7.3, Tailwind CSS 3.4, React Router 6.29, and TanStack Query 5.67 across 5 routes (`/`, `/voice`, `/appointments`, `/doctors`, `/calls`) with multiplexed `RealtimeEventsProvider` WebSocket state and `/client` bundle parity.

## Milestone 6 Integration, Security & Packaging
- **Contract & RTVI v2 Fixes:** Aligned `AppointmentDTO` timestamps (`start_at_utc`/`end_at_utc`) and `TranscriptTurnDTO` speakers (`CALLER`/`AGENT`/`SYSTEM`); added `chat` `RTCDataChannel`, RTVI `client-ready`/`ping`/`disconnect-bot`, real RTVI frame parsing, and `RTVIObserverParams(function_call_report_level=NAME)`, removing fabricated connect greetings.
- **Runtime & Static Serving:** Added `NoDecode` comma-separated + JSON `CORS_ORIGINS` parsing in `services/api`, mounted `/assets` on voice-worker for compiled `/client`, synced Vite `preview` proxy config, and normalized `your_*`/`replace-with-*` key placeholders to `None`.
- **Security Controls (`APP_ENV` Aware):**
  - `verify_admin_token` guards `POST /api/v1/appointments/{id}/cancel` (`X-Admin-Token`/Bearer); `verify_worker_boundary_in_prod` guards `/api/v1/calls*` and book/cancel tools in `staging`/`production`; `/api/v1/internal/*` and `/sessions` always require `X-Internal-Token`.
  - Production mode (`APP_ENV=production`) disables `/docs`, `/redoc`, `/openapi.json` (`404`) and fails closed (`503`) on missing/placeholder tokens.
  - `/ws/v1/events` validates `Origin` (`1008` policy close); CORS enforces explicit methods/headers; Indian phone numbers mask to `+91 ••••••3210` in logs and `ingest_transcript`.
  - **Production Limitation:** Dashboard read routes (`GET /api/v1/appointments`, `/api/v1/calls`, `/api/v1/activity/tools`, `/ws/v1/events`) require an upstream authenticating gateway outside local dev.
- **Deployment & Docs:** Added `Dockerfile`s (`api`, `voice-worker`, `web` Nginx), `docker-compose.yml` (`./data:/app/data`), `README.md`, `docs/ARCHITECTURE.md`, `docs/DEMO_SCRIPT.md`, and `docs/SUBMISSION_CHECKLIST.md`.

## Live STT Investigation & Verification
- **Root Causes Fixed:**
  1. Transient `ws_send_timeout` closes (`no close frame received or sent`) on `api.elevenlabs.io` emitted `fatal=False` `ErrorFrame`s during `run_stt` while auto-reconnecting cleanly; `ResilientElevenLabsRealtimeSTTService` now delegates recoverable drops to the receive loop (`ws_send_timeout=8.0`), `CallSessionRunner.on_pipeline_error` only fails sessions on permanent/fatal errors, and UI notices clear once assistant replies resume.
  2. Sending `thinking_budget=0` to Gemini 3+ stalled/errored `GoogleLLMService`; `builder.py` now scopes `thinking_budget` to `gemini-2.5*` so Pipecat applies `thinking_level` defaults on Gemini 3+. Live `gemini-3.6-flash` currently hits Google AI Studio's 20 req/day Free Tier limit (`429 RESOURCE_EXHAUSTED`), so `.env` runs `gemini-3.1-flash-lite` while `/health` and `LiveVoicePage.tsx` render configured models dynamically.
  3. Fixed repeated-phone concatenation in `extractor.py` (`"+918123457094. +918123457094."`) and removed the 5-token confirmation ceiling in `phone_service.py` blocking multi-word confirmations.
- **Verification Evidence:**
  - **Backend (`make check`):** Verified `pytest` (`tests/`), `ruff check`, `ruff format --check`, and `mypy` (`65` files); **Frontend:** Verified `tsc --noEmit`, `eslint`, Vitest (`5` files, `6` tests), and production `vite build`.
  - **Live Provider WebRTC E2E (`aiortc` + live ElevenLabs STT/TTS + `gemini-3.1-flash-lite` + API DB):** Call `8db75a17-6b8c-4ae2-80b0-35e0298ee8e7` completed greeting, `check_doctor_availability`, `VERIFIED` phone gate, live booking (`MC-KPQAZD`), and cancellation (`CANCELLED`), receiving `2293` remote audio frames (`stt=327ms`, `llm=2117ms`, `tts=5.8ms`, `rtvi_errors=[]`) on isolated ports `:18000`/`:18001`/`:15173`.
  - **Manual Browser Mic Caveat:** Chrome DevTools `DevToolsActivePort` was unavailable on this host, so physical browser mic capture in UI awaits manual confirmation at `http://localhost:15173/voice`.
