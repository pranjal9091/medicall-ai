# MediCall AI — Milestone 4: Real Provider + Browser Voice Integration Report

**Date:** 2026-11-27  
**Role:** Principal Voice AI Engineer & Backend Reliability Architect  
**Milestone:** Milestone 4 (Real Provider & Browser Voice Integration)  
**Status:** COMPLETE (Providers Verified; Live Provider Network Calls BLOCKED on API Keys; All 166 Tests Passing)

---

## 1. Executive Summary

Milestone 4 moves MediCall AI from the audited M3 voice-worker baseline to a verified, browser-ready voice assistant. All M1–M3 canonical guarantees (F-01 through F-11) remain intact with zero regressions.

Key achievements:
1. **Real Provider Compatibility Verification:** Verified runtime instantiation of ElevenLabs Realtime STT (`scribe_v2_realtime`), Google Gemini LLM (`gemini-2.5-flash`) with function calling, and ElevenLabs Flash TTS (`eleven_flash_v2_5`). Provider credentials safety verified: missing keys trigger safe `WorkerConfigurationError` (HTTP 503 `CONFIG_MISSING`) without crashing or exposing secrets.
2. **Browser WebRTC Client Slice:** Created standalone HTML5 + Vanilla JS browser client (`apps/web/index.html`) served directly via `GET /client`. Features real microphone capture, audio waveform visualizer, SmallWebRTC SDP negotiation, remote audio playback, live conversation transcript bubbles, tool execution badges, and clean call teardown.
3. **Mandatory Acceptance Test Suite:** Authored `tests/voice/test_m4_acceptance.py` providing end-to-end automated coverage for Scenarios A through J, the Web client endpoint, and observability telemetry.
4. **Quality Gates:** 166/166 tests passing across the workspace; 100% clean ruff check, ruff format, mypy, and bare-import validation.

---

## 2. Provider Integration & Credential Audit

### 2.1 Provider Architecture
- **Speech-to-Text (STT):** `ElevenLabsRealtimeSTTService` using model `scribe_v2_realtime` at 16kHz PCM mono via WebSockets. Configured with `CommitStrategy.MANUAL` aligned with Silero VAD turn boundaries.
- **Large Language Model (LLM):** `GoogleLLMService` via `pipecat-ai 1.17.0` and `google-genai 3.6.1` targeting `gemini-2.5-flash` with temperature `0.2` and thinking budget `0`.
- **Function / Tool Calling:** Registered standard Gemini function declarations for all three mandatory tools:
  - `check_doctor_availability`
  - `book_appointment` (`cancel_on_interruption=False`)
  - `cancel_appointment` (`cancel_on_interruption=False`)
- **Text-to-Speech (TTS):** `ElevenLabsTTSService` using model `eleven_flash_v2_5` at 24kHz PCM mono via WebSockets.
- **VAD & Turn Detection:** `SileroVADAnalyzer` (confidence 0.7) paired with `LocalSmartTurnAnalyzerV3` (1 vCPU).

### 2.2 Live Credential Status & Safe Configuration Procedure
An environment audit confirmed that `ELEVENLABS_API_KEY` and `GEMINI_API_KEY` / `GOOGLE_API_KEY` are not set in the current execution environment.

Per engineering standards:
- **Live Provider Verification Status:** `BLOCKED (WAITING_ON_API_KEYS)`
- No synthetic or fabricated provider responses were used to simulate live network connectivity.
- When started without credentials, `services/voice-worker` reports `live_pipeline_configured: false` on `GET /health` and rejects WebRTC offers with HTTP 503 `CONFIG_MISSING`.

#### Safe Configuration Procedure:
To activate live speech and LLM network services:
1. Copy `.env.example` to `.env` or set environment variables:
   ```bash
   export ELEVENLABS_API_KEY="sk_..."
   export ELEVENLABS_VOICE_ID="21m00Tcm4TlvDq8ikWAM"   # Rachel or chosen clinic voice
   export GEMINI_API_KEY="AIza..."
   export INTERNAL_SERVICE_TOKEN="secure-token-here"
   export BACKEND_API_BASE_URL="http://127.0.0.1:8000"
   ```
2. Verify readiness via:
   ```bash
   curl -s http://127.0.0.1:8001/readiness
   ```
   Status returns `ready` with HTTP 200 once backend and provider credentials are valid.

---

## 3. Browser WebRTC Vertical Slice (`apps/web/index.html`)

The standalone browser client is located at `apps/web/index.html` and served at `http://127.0.0.1:8001/client`.

### Features:
- **Audio Capture:** Requests `navigator.mediaDevices.getUserMedia({ audio: { sampleRate: 16000, channelCount: 1, echoCancellation: true, noiseSuppression: true, autoGainControl: true } })`.
- **Live Visualizer:** Real-time Web Audio API `AudioContext` and `AnalyserNode` rendering microphone audio waveforms on an HTML5 canvas.
- **WebRTC Handshake:** Uses `RTCPeerConnection` configured with Google STUN (`stun:stun.l.google.com:19302`), generates standard SDP offers, exchanges SDP answers with `POST /webrtc/offer`, and streams trickle ICE candidates via `PATCH /webrtc/offer`.
- **Audio Playback:** Automatically mounts worker TTS audio stream to `<audio id="remoteAudio" autoplay playsinline>` for browser speaker output.
- **Transcript & Tool Badges:** Renders real-time caller/assistant chat bubbles and highlights inline tool execution badges.
- **Teardown:** Clean disconnect button closes peer connection, releases microphone tracks, cancels audio contexts, and notifies the worker.

---

## 4. Conversation Acceptance Test Results (Scenarios A–J)

Automated acceptance suite: `tests/voice/test_m4_acceptance.py` (12/12 passing):

| Scenario | Objective | Verified Result | Status |
| :--- | :--- | :--- | :--- |
| **Scenario A** | Doctor availability inquiry | Queried `Cardiology`; returned Dr. Aarav Sharma and available slots; telemetry recorded | **PASSED** |
| **Scenario B** | Doctor-specific available slots | Queried `Dr. Aarav Sharma`; returned exact slot IDs, UTC timestamps, and doctor metadata | **PASSED** |
| **Scenario C** | Spoken phone extraction & confirmation | Extracted `9876543210` -> `AWAITING_REPETITION` -> repeated with spacing -> confirmed `VERIFIED` | **PASSED** |
| **Scenario D** | Incomplete phone clarification | Incomplete 4-digit input handled without deadlock; subsequent 10-digit input confirmed cleanly | **PASSED** |
| **Scenario E** | Booking committed in DB | Confirmed phone gate unlocked booking; `Appointment` and `DoctorSlot` committed in SQLite DB | **PASSED** |
| **Scenario F** | Cancellation releases slot | Cancelled appointment; verified appt `CANCELLED` and slot returned to `AVAILABLE` in DB | **PASSED** |
| **Scenario G** | Interruption barge-in during speech | Pushed `InterruptionFrame`; observer moved to `LISTENING`; verified phone status preserved | **PASSED** |
| **Scenario H** | Disconnect session cleanup | `runner.shutdown()` cleanly terminated pipeline worker in < 2.0s without leaks | **PASSED** |
| **Scenario I** | Unconfirmed booking rejected (403) | Unverified caller booking rejected with `PHONE_CONFIRMATION_REQUIRED`; zero DB mutation | **PASSED** |
| **Scenario J** | Slot conflict rejection (409) | Double booking on same slot returned HTTP 409 `SLOT_ALREADY_BOOKED` and `alternative_slots` | **PASSED** |
| **Client Route** | `GET /client` endpoint | Voice worker serves `apps/web/index.html` with HTTP 200 `text/html` | **PASSED** |
| **Observability**| Latency summary & metrics | Verified `LatencySummary` averages for STT TTFB, LLM TTFB, TTS TTFB, and E2E turn latency | **PASSED** |

---

## 5. Observability & Telemetry

1. **WebRTC Latency:** `apps/web/index.html` measures client-side handshake latency from offer generation to `connected` peer connection state using `performance.now()`.
2. **Turn Latency Breakdown (`LatencySummary`):**
   - STT TTFB and final transcript latency samples (`stt_final_samples_ms`)
   - LLM TTFB samples (`llm_ttfb_samples_ms`)
   - TTS TTFB audio generation samples (`tts_ttfb_samples_ms`)
   - End-to-end caller turn to first audio byte latency (`e2e_turn_samples_ms`)
   - SmartTurn probability and local inference duration (`smart_turn_inference_samples_ms`)
3. **Tool Execution Latency:** `AppointmentToolExecutor` tracks monotonic execution duration (`duration_ms = round((time.monotonic() - started_monotonic) * 1000.0, 2)`) and transmits telemetry to backend on tool completion.

---

## 6. Quality Gate Verification

All quality gates passed with zero errors or warnings:
- **Pytest:** `166 passed` in 9.28s (`uv run --no-sync pytest -q`)
- **Ruff Check:** Clean (`uv run --no-sync ruff check services/api services/voice-worker tests`)
- **Ruff Format:** Clean (`88 files already formatted`)
- **Mypy Type Checking:** Clean (`Success: no issues found in 65 source files`)
- **Bare Package Imports:** Clean (`BARE_IMPORTS_OK`)
