# MediCall AI — 3-Minute Live Demo Script

**Target Duration:** ~3 minutes  
**Pre-Demo Check:** Ensure ports `8000`, `8001`, and `5173` are available (or override ports cleanly), confirm `make migrate && make seed` completed, `services/api` (`:8000`), `services/voice-worker` (`:8001`), and `apps/web` (`:5173`) are running, and inspect `ELEVENLABS_API_KEY` / `GEMINI_API_KEY` readiness honestly before starting.

---

## 0:00 – 0:45 | Clinic Control Plane & Deterministic Seed State
1. Open `http://127.0.0.1:5173/` (**Practice Overview**).
2. Point out the WebSocket connection indicator (`Live` connected via `/ws/v1/events`), live KPI cards (total appointments, confirmed/cancelled split, active/completed calls), and recent appointments showing real formatted slot timestamps.
3. Open **Doctors Directory (`/doctors`)**, filter or click a clinician (e.g., *Dr. Aarav Sharma*, Cardiology), and open the schedule modal to demonstrate deterministic 30-minute upcoming slots stored in SQLite WAL (`PRAGMA journal_mode=wal`, foreign keys enabled).

## 0:45 – 1:45 | Voice Assistant Architecture, Safety Gate & Provider Readiness
1. Navigate to **Live Voice Assistant (`/voice`)**.
2. Explain the Pipecat 1.17.0 SmallWebRTC pipeline (`ElevenLabsRealtimeSTTService` -> `SileroVADAnalyzer` + `LocalSmartTurnAnalyzerV3` -> `GoogleLLMService` -> `PhoneVerificationGateProcessor` -> `ElevenLabsTTSService` + RTVI v2 DataChannel).
3. Show the real-time diagnostic banner:
   - **If `ELEVENLABS_API_KEY`, `ELEVENLABS_VOICE_ID`, and `GEMINI_API_KEY` are configured:** Click **Start Voice Call**, speak naturally (*"Book an appointment with Dr. Aarav Sharma tomorrow morning"*), give your Indian mobile number, verify the assistant repeats every digit aloud for your `"Yes"` confirmation before allowing booking, and interrupt mid-sentence to demonstrate barge-in cancellation.
   - **If external API keys are not supplied in `.env`:** Note that live audio conversation is **BLOCKED** pending keys, show cleanly how the UI surfaces **Provider Sandbox** without fabricating a conversation, and inspect `GET /readiness` (`503 not_ready` listing missing env vars) plus `POST /webrtc/offer` (`503 CONFIGURATION_ERROR` fail-safe). Deterministic backend/Pipecat coverage can be demonstrated via `uv run pytest -v` (`tests/api/` and `tests/voice/`).

## 1:45 – 2:30 | Operational Synchronization, PII Masking & Admin Cancel
1. Open **Appointments (`/appointments`)** to show persisted appointments with confirmation codes (`MC-...`), masked phones (`+91 98765 *****` / `+91 ••••••3210`), and real slot dates/times.
2. Cancel a confirmed booking from the UI modal (`POST /api/v1/appointments/{id}/cancel`), highlighting the instant status update (`CANCELLED`), released doctor slot (`AVAILABLE`), and WebSocket event refresh across views.
3. Open **Call History (`/calls`)** to review call sessions (seeded initial session plus any completed calls); after a live call runs, click **Inspect** to view turn-by-turn redacted transcripts (`Caller` / `Doctor Assistant` labels with spoken/chunked mobile digits masked as `+91 ••••••3210`), barge-in flags, and tool execution telemetry.

## 2:30 – 3:00 | Reliability, Security Posture & Closing
1. Highlight verified production guarantees:
   - Partial unique SQLite index (`uq_appointments_active_slot`) prevents concurrent double-booking under race conditions.
   - 3-step `PhoneVerificationGateProcessor` + backend `PhoneConfirmationRequiredError` (`403`) enforces verified mobile numbers before commits.
   - `APP_ENV=production` disables OpenAPI docs, rejects placeholder internal secrets, requires `X-Admin-Token` / `X-Internal-Token` boundaries, enforces WebSocket `Origin` checks, and redacts raw phone PII.
2. Explicitly state remaining live-voice dependency: live microphone speech-to-speech execution requires valid `ELEVENLABS_API_KEY` and `GEMINI_API_KEY` credentials in `.env` (and an upstream SSO/OIDC proxy before exposing clinical read routes beyond localhost).
