# MediCall AI — Live Verification & E2E Evidence

## 1. Automated Verification Summary

- **Backend Static & Test Suite (`make check`):** Verified cleanly after code fixes (`ruff check`, `ruff format --check`, `mypy` across 65 source files, `pytest` — exact post-edit count captured in final report).
- **Frontend Static, Unit & Production Build (`apps/web`):** Verified `tsc --noEmit`, `eslint`, `vitest run` (`6` test files, `9` tests covering `client.ts` HTML-guard parsing, dynamic model labels, `Voice Worker Unavailable` diagnostics, and all dashboard routes), and `vite build`.

---

## 2. Live Provider WebRTC E2E Acceptance (`call_id = 80dbba86-1e56-4d56-a5b6-7d55c843568d`)

Executed against live local services (`http://127.0.0.1:18000`, `http://127.0.0.1:18001`, proxied through `http://localhost:15173`) using real `aiortc` WebRTC audio tracks synthesized with ElevenLabs TTS, real **ElevenLabs Scribe v2 Realtime** STT, **PhoneVerificationGateProcessor**, **`gemini-3.1-flash-lite`** tool calling, **ElevenLabs Flash v2.5** TTS output, WebSocket `/ws/v1/events`, and live SQLite database writes:

| Step | Live Event / Tool | Observed Result |
|---|---|---|
| WebRTC + RTVI Connect | `POST http://localhost:15173/webrtc/offer` (`SmallWebRTCConnection#0-cf3b4929161342f4af95463a664934e0`) | Greeting spoken via ElevenLabs TTS; `3,341` remote audio frames (`543` non-zero) received |
| Turn 1 — Availability | `"Hi, please check Dr. Sharma's available appointments."` → `check_doctor_availability` (`SUCCEEDED`) | Read real SQLite slots (`9:30 AM, 10:30 AM, or 2:00 PM in Heart Wing C-101`) |
| Turn 2 — Phone Provision | Spoken 10-digit Indian mobile number (`+91XXXXXX7094`) | Extracted & moved to `AWAITING_REPETITION` → assistant repeated digits back (`AWAITING_CALLER_CONFIRMATION`) |
| Turn 3 — Unrelated Affirmative + Pre-Confirm Book | `"Yes, tomorrow morning works. Please book the first slot with Dr. Sharma right now."` | Unrelated affirmative rejected for confirmation (`AWAITING_CALLER_CONFIRMATION` preserved); `book_appointment` **REJECTED** (`PHONE_CONFIRMATION_REQUIRED`) |
| Turn 4 — Explicit Confirmation + Book | `"Yes, that number is completely correct. Go ahead and book the first available slot with Dr. Sharma for Riya Verma."` → `book_appointment` (`SUCCEEDED`) | Verification transitioned to `VERIFIED`; appointment **`MC-6KCJGU`** created; mid-call REST `GET /api/v1/appointments` confirmed status **`CONFIRMED`** |
| Turn 5 — Cancellation | `"Please cancel that appointment with Dr. Sharma we just booked because of a schedule conflict."` → `cancel_appointment` (`SUCCEEDED`) | Final REST `GET /api/v1/appointments` and SQLite query confirmed **`MC-6KCJGU`** status updated to **`CANCELLED`** (`cancelled_via_call_id = 80dbba86-1e56-4d56-a5b6-7d55c843568d`) |
| Call Telemetry & WS | `/api/v1/calls/80dbba86-1e56-4d56-a5b6-7d55c843568d` & `ws://127.0.0.1:18000/ws/v1/events` | `status=DISCONNECTED`, `rtvi_errors=[]`, latencies `stt=546.01ms`, `llm=2870.72ms`, `tts=3.19ms`; received all 12 WS event types including `APPOINTMENT_BOOKED` and `APPOINTMENT_CANCELLED` |

---

## 3. Production Container (`Dockerfile.backend`) Verification

Tested locally with `APP_ENV=production` and `CORS_ORIGINS=https://medicall-ai.vercel.app`:
- Migrations + seed (`doctors=8, slots=240, appointments=5`) executed cleanly.
- `GET /api/v1/system/readiness`: `200` `{"status":"ready"}` (`database.connected=true`).
- `GET /health`: `200` (`medicall-voice-worker`).
- `GET /docs`: `404` (disabled in production mode).
- `OPTIONS /webrtc/offer` (`Origin: https://medicall-ai.vercel.app`): `200` (`Access-Control-Allow-Origin: https://medicall-ai.vercel.app`).
- WebSocket `ws://127.0.0.1:18080/ws/v1/events` (`Origin: https://medicall-ai.vercel.app`): `ping` → `pong`.

---

## 4. Known Manual / Environment Boundaries

1. **Public Backend Hosting:** No Render/Railway/Fly/cloud hosting credentials were present on this machine, so `services/api` and `services/voice-worker` are container-ready in the repo ([`render.yaml`](../render.yaml), [`Dockerfile.backend`](../Dockerfile.backend)) but not yet deployed to a public cloud host. Once hosted and `VITE_API_BASE_URL` / `VITE_WS_BASE_URL` / `VITE_VOICE_WORKER_URL` are added in Vercel, `https://medicall-ai.vercel.app` will connect live.
2. **Physical Chrome Microphone Check:** Chrome remote debugging (`DevToolsActivePort`) was unavailable on this host, so automated Playwright/DevTools microphone capture in Chrome could not be driven remotely; end-to-end audio was verified using a real `aiortc` WebRTC client against live cloud providers locally.
