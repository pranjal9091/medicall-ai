# MediCall AI — Project Summary

## Architecture & Core Capabilities
- **Control-Plane API (`services/api`):** FastAPI + SQLAlchemy 2.x async SQLite WAL (`PRAGMA journal_mode=wal`, FKs enabled), Alembic migrations (`7` tables, `uq_appointments_active_slot`), seed (`8` doctors, `240` slots), ACID booking/cancellation, idempotency, phone verification state machine, and `/ws/v1/events`.
- **Voice Worker (`services/voice-worker`):** Pipecat 1.17.0 `SmallWebRTCTransport` (`aiortc`), `ResilientElevenLabsRealtimeSTTService` (`scribe_v2_realtime`), Silero VAD + LocalSmartTurn v3, configurable Gemini LLM (`thinking_level` for Gemini 3+, `thinking_budget` for `gemini-2.5*`), ElevenLabs TTS (`eleven_flash_v2_5`), `PhoneVerificationGateProcessor`, `AgentStateObserver`, and RTVI v2 (`chat` DataChannel).
- **Web Dashboard (`apps/web`):** React 18, TypeScript, Vite, Tailwind CSS, TanStack Query across 5 routes (`/`, `/voice`, `/appointments`, `/doctors`, `/calls`), safe `parseJsonResponse` HTML/error handling, dynamic worker model labels, and Vercel SPA config (`apps/web/vercel.json`).

## Production Repair & Verification Status
- **Deployed Publicly:** Frontend deployed at `https://medicall-ai.vercel.app` (`HTTP/2 200` on SPA routes & bundle) and repo published at `https://github.com/pranjal9091/medicall-ai` (`.env` & `data/*.db` excluded).
- **Root Fixes Completed:**
  - Hardened frontend API/WebRTC parsing against HTML/405 responses (`ApiClientError`), added `OverviewPage`/`DoctorsPage`/`Layout` error & health indicators, buffered trickle ICE with `VITE_VOICE_WORKER_URL`, and fixed false `"Missing Live API Keys"` when worker is unreachable.
  - Hardened phone extraction & verification: partitions concatenated repeated numbers without dropping noise, rejects unrelated affirmatives (`"Yes, tomorrow morning works"`) from confirming the phone number, supports multi-word confirmations and one-digit correction resets, and blocks premature book/cancel calls.
  - Added single-container reverse-proxied backend packaging (`Dockerfile.backend`, `deploy/*`, `render.yaml`) verified via Docker (`APP_ENV=production`, readiness/CORS/WS/migrations).
- **Live Verification Evidence (`http://localhost:15173`):** Real `aiortc` + ElevenLabs STT/TTS + `gemini-3.1-flash-lite` + FastAPI/SQLite call `80dbba86-1e56-4d56-a5b6-7d55c843568d` verified greeting, availability, unrelated-affirmative pre-book rejection (`PHONE_CONFIRMATION_REQUIRED`), explicit confirmation, live DB booking (`MC-6KCJGU`), and cancellation (`CANCELLED`).
- **Manual Steps Remaining:** Deploy `Dockerfile.backend` (`render.yaml`) to a public HTTPS host, set `VITE_API_BASE_URL` / `VITE_WS_BASE_URL` / `VITE_VOICE_WORKER_URL` in Vercel + redeploy, rotate exposed keys, and test physical mic in Chrome.
- **Docs:** See [docs/DEPLOYMENT.md](docs/DEPLOYMENT.md) and [docs/LIVE_E2E_RESULTS.md](docs/LIVE_E2E_RESULTS.md).
