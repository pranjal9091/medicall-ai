# MediCall AI — Doctor Appointment Voice Assistant & Clinic Operations Dashboard

MediCall AI is a full-stack Voice AI doctor appointment assistant and real-time clinic operations dashboard built with **FastAPI**, **SQLAlchemy (async + SQLite WAL)**, **Pipecat 1.17.0 (`SmallWebRTCTransport`)**, **ElevenLabs Realtime STT & Flash TTS**, **Google Gemini LLM**, and a **React + TypeScript** clinic console.

---

## Architecture Overview

| Component | Stack & Port | Responsibilities |
|---|---|---|
| **Control-Plane API** (`services/api`) | Python 3.13, FastAPI, SQLAlchemy 2.x Async, Alembic, SQLite WAL (`:8000`) | Deterministic availability lookup, transactional double-booking prevention, booking idempotency, 3-step Indian phone normalization & confirmation gate, ownership-guarded cancellation, staff admin API, and `/ws/v1/events` WebSocket hub. |
| **Voice Worker** (`services/voice-worker`) | Pipecat 1.17.0, `aiortc` SmallWebRTC, Silero VAD, LocalSmartTurn v3 (`:8001`) | WebRTC SDP signaling (`/webrtc/offer`), SCTP `chat` DataChannel (`RTVIProcessor` / `RTVIObserver` v2 envelopes), streaming STT/LLM/TTS orchestration, `PhoneVerificationGateProcessor`, interruption handling, and `BackendApiClient` tool calls. |
| **Clinic Console** (`apps/web`) | React 18.3, TypeScript 5.7, Vite 7.3, Tailwind CSS 3.4, TanStack Query 5.67 (`:5173`) | Five operational routes: Overview (`/`), Live Voice (`/voice`), Appointments (`/appointments`), Doctors (`/doctors`), and Call History (`/calls`), synchronized over WebSocket `/ws/v1/events`. |

Further architecture and contract details:
- [docs/ARCHITECTURE.md](docs/ARCHITECTURE.md)
- [docs/api-contracts.md](docs/api-contracts.md)
- [docs/realtime-events.md](docs/realtime-events.md)
- [docs/voice-worker.md](docs/voice-worker.md)
- [docs/DEMO_SCRIPT.md](docs/DEMO_SCRIPT.md)
- [docs/SUBMISSION_CHECKLIST.md](docs/SUBMISSION_CHECKLIST.md)

---

## Local Quickstart

### Prerequisites
- Python `3.12` or `3.13` (`uv` package manager)
- Node.js `20+` and `npm`

### 1. Configure Environment
```bash
cp .env.example .env
```
To run **live** ElevenLabs + Gemini voice calls, set valid server-side credentials in `.env`:
```env
ELEVENLABS_API_KEY=<your-elevenlabs-api-key>
ELEVENLABS_VOICE_ID=EXAVITQu4vr4xnSDxMaL
GEMINI_API_KEY=<your-gemini-api-key>
INTERNAL_SERVICE_TOKEN=<random-32-char-shared-secret>
ADMIN_API_TOKEN=<random-32-char-admin-secret>
```
> **Note on Missing Provider Keys:** If `ELEVENLABS_API_KEY`, `ELEVENLABS_VOICE_ID`, or `GEMINI_API_KEY` are unset or placeholders, the backend API and dashboard still operate cleanly, `/health` reports `live_pipeline_configured: false`, `/readiness` returns `503 not_ready`, `/webrtc/offer` fails safely with `503 CONFIGURATION_ERROR`, and `/voice` clearly displays **Provider Sandbox**.

### 2. Install Dependencies, Migrate, and Seed SQLite WAL Database
```bash
make sync
make migrate
make seed
cd apps/web && npm ci && npm run build && cd ../..
```

### 3. Start All Three Services (Three Terminals)
```bash
# Terminal 1 — FastAPI Control Plane (:8000)
make run-api

# Terminal 2 — Pipecat SmallWebRTC Voice Worker (:8001)
make run-voice

# Terminal 3 — React Frontend (:5173 dev, or `npm run preview` for compiled dist bundle)
cd apps/web && npm run dev
```
Open `http://127.0.0.1:5173/` (or `http://127.0.0.1:8001/client` to access the worker-hosted production bundle directly).

---

## Docker Compose Deployment

A three-container stack (`api`, `voice-worker`, `web` Nginx reverse proxy) is defined in `docker-compose.yml`:
```bash
docker compose build
docker compose up -d
```
- Persists SQLite database on host via `./data:/app/data`.
- Runs `alembic upgrade head` and idempotent seeding on `api` startup (`AUTO_SEED_DB=true`).
- Exposes the Nginx SPA + reverse proxy at `http://localhost:5173` (`/api`, `/ws`, `/webrtc`, `/health`, `/readiness`).
- **Docker WebRTC Note:** `aiortc` allocates ephemeral UDP media ports; Linux deployments can use `network_mode: host` or TURN relay (`WEBRTC_TURN_URL`). On macOS Docker Desktop bridge networking without TURN, run `services/voice-worker` natively (`make run-voice`) for live microphone WebRTC media tests.

---

## Security & Privacy Controls

- **Local Development vs Production Posture (`APP_ENV`):**
  - In `development`/`test` without `ADMIN_API_TOKEN`, staff UI actions (`POST /api/v1/appointments/{id}/cancel`) remain ergonomic for local testing.
  - Setting `ADMIN_API_TOKEN` enables mandatory `X-Admin-Token` / `Authorization: Bearer` validation on staff appointment cancellation (supported via `sessionStorage` runtime token in `apps/web`).
  - In `staging` / `production`: `/docs`, `/redoc`, and `/openapi.json` are disabled (`404`); `ADMIN_API_TOKEN` fails closed (`503` if unset); placeholder `INTERNAL_SERVICE_TOKEN` defaults fail closed (`503`); and worker mutation/call routes (`/api/v1/calls*`, `/api/v1/tools/book-appointment`, `/api/v1/tools/cancel-appointment`) enforce `X-Internal-Token` (`401`).
- **WebSocket & CORS:** Exact origin allowlist (`CORS_ORIGINS`), explicit HTTP methods/headers, and WebSocket `Origin` validation on `/ws/v1/events` (`1008` policy close on mismatch).
- **PII Redaction:** Raw, hyphenated, space-separated, and spoken-word Indian mobile numbers are masked (`+91 ••••••3210`) in logs and before saving `CallTranscriptTurn` rows; zero API secrets are embedded in `apps/web/dist`.
- **Production Read-Route Limitation:** Dashboard read endpoints (`GET /api/v1/appointments`, `GET /api/v1/calls`, `GET /api/v1/activity/tools`, and `/ws/v1/events`) do not include built-in user login/RBAC. Production deployments exposing these routes off localhost **must** place an authenticating reverse proxy (OIDC / SSO / IAP) in front of the stack.

---

## Verification & Quality Gates

```bash
make check               # bare-import-check, ruff lint, ruff format --check, mypy strict, pytest
cd apps/web && npm run typecheck && npm run build && npm run lint && npm run test
```
