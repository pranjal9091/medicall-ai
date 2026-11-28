# MediCall AI — Voice Worker Architecture (Milestone 3)

## Overview

`services/voice-worker` is an independently runnable FastAPI + Pipecat (`pipecat-ai==1.17.0`) browser voice agent service. It owns real-time WebRTC audio transport, voice activity detection, turn detection, ElevenLabs streaming STT/TTS, Gemini LLM orchestration, tool invocation, phone-confirmation coordination, and real-time call observability. It never writes directly to SQLite and communicates with `services/api` exclusively through documented HTTP/internal contracts.

## Real-Time Call Sequence

```mermaid
sequenceDiagram
    participant Browser as Caller Browser (WebRTC + RTVI)
    participant Worker as Voice Worker (services/voice-worker)
    participant STT as ElevenLabs Realtime STT
    participant LLM as Google Gemini LLM
    participant API as Backend Control Plane (services/api)
    participant TTS as ElevenLabs Flash TTS

    Browser->>Worker: POST /webrtc/offer (SDP Offer)
    Worker->>API: POST /api/v1/calls (status=CONNECTING)
    API-->>Worker: CallSummaryDTO (call_id)
    Worker-->>Browser: SDP Answer + pc_id
    Browser<-->>Worker: Bidirectional WebRTC Audio + PATCH /webrtc/offer ICE
    Worker->>API: PATCH /api/v1/calls/{call_id}/status (ACTIVE)
    Worker->>LLM: Greet caller
    LLM-->>TTS: Opening greeting text
    TTS-->>Browser: Synthesized Audio via WebRTC
    Browser->>Worker: Caller Speech (PCM16 16kHz)
    Worker->>STT: Streaming Audio
    STT-->>Worker: Interim + Final TranscriptionFrame
    Worker->>API: POST /api/v1/internal/calls/{call_id}/transcript (PII-masked)
    Worker->>API: PATCH /phone-verification (SUBMIT_NUMBER / CONFIRM_CALLER)
    Worker->>LLM: Aggregated Context + 3 Appointment Tools
    LLM->>Worker: FunctionCall (check_doctor_availability / book / cancel)
    Worker->>API: POST /api/v1/internal/calls/{call_id}/tool-executions (STARTED)
    Worker->>API: POST /api/v1/tools/... (with Idempotency-Key for writes)
    API-->>Worker: Deterministic DB Result
    Worker->>API: POST /api/v1/internal/calls/{call_id}/tool-executions (SUCCEEDED/FAILED/REJECTED)
    Worker-->>LLM: FunctionCallResultFrame
    LLM-->>TTS: Concise Voice Response
    TTS-->>Browser: Streaming Audio (24kHz)
```

## Key Architecture Decisions (`pipecat-ai==1.17.0`)

- **Transport & Signaling:** Uses `SmallWebRTCTransport`, `SmallWebRTCRequestHandler`, `SmallWebRTCPatchRequest`, and `SmallWebRTCRequest` on `POST /webrtc/offer` and `PATCH /webrtc/offer`. Each peer connection creates one isolated `CallSessionRunner` and one backend `CallSession` (`max_concurrent_sessions` guard enforced with HTTP `503`).
- **Audio & Turn Management:** Combines `SileroVADAnalyzer` (`VADParams`) with `LocalSmartTurnAnalyzerV3` (`TurnAnalyzerUserTurnStopStrategy(wait_for_transcript=True)`) and `VADUserTurnStartStrategy(enable_interruptions=True)` inside `LLMUserAggregatorParams`. Barge-in emits `InterruptionFrame`, halting TTS and incrementing `interruption_count`.
- **Canonical Pipecat 1.17.0 APIs:** Uses `PipelineWorker` + `WorkerRunner` (`pipecat.pipeline.worker` / `pipecat.workers.runner`), `pipecat.adapters.llm.schemas`, and service `Settings` classes (`ElevenLabsRealtimeSTTSettings`, `ElevenLabsTTSSettings`, `GoogleLLMSettings`, `GoogleThinkingConfig`) rather than deprecated `PipelineTask`, `PipelineRunner`, `InputParams`, or `adapters.schemas`.
- **Authoritative Phone Gate:** `PhoneVerificationCoordinator` extracts spoken/numeric Indian mobile digits (including `double`/`triple`/`oh` and ignoring dates/times/confirmation codes), waits for agent repetition verification, and drives every state transition exclusively through `PATCH /api/v1/internal/calls/{call_id}/phone-verification`. Mutating tools (`book_appointment`, `cancel_appointment`) await any in-flight verification sync and reject execution with `PHONE_CONFIRMATION_REQUIRED` unless backend `phone_confirmed == True`.
- **Tools & Reliability:** Registers strictly 3 Gemini tools: `check_doctor_availability`, `book_appointment`, and `cancel_appointment`. Write tools attach a collision-resistant `Idempotency-Key` per logical operation. On uncertain `book_appointment` timeout/transient 5xx errors, `BackendApiClient` queries `GET /api/v1/appointments/lookup` before concluding success vs raising `UncertainToolOutcomeError`.
- **Observability & Privacy:** `AgentStateObserver` observes frames once per push (`observe_every_push=False`), measures real monotonic and `MetricsFrame` TTFB/latency samples (`None` when unmeasured), suppresses duplicate consecutive final STT turns, and dispatches sanitized telemetry through one ordered per-call async queue so audio frames never block. Raw phone digits and secrets are stripped by `PIIRedactingFilter` and `sanitize_text`/`sanitize_dict`.

## Running Locally

1. Sync packages (on macOS also clear BSD `hidden` flags on `.venv` `.pth` files): `make sync`
2. Configure environment variables (`ELEVENLABS_API_KEY`, `ELEVENLABS_VOICE_ID`, `GEMINI_API_KEY`, `INTERNAL_SERVICE_TOKEN`, `BACKEND_API_BASE_URL`). See `services/voice-worker/.env.example`.
3. Start backend API (`make run-api` on `:8000`) and voice worker (`make run-voice` on `:8001`).

## Verification Status

- **Verified:** Standalone package resolution (`uv sync --package medicall-voice`), full workspace `ruff check`, `ruff format --check`, `mypy` strict type checking across `services/api/src` and `services/voice-worker/src`, full API + voice `pytest -v` suite (`tests/api` + `tests/voice` including real `aiortc` WebRTC SDP offer/answer negotiation, Pipecat pipeline turn/barge-in/dedupe/metrics behavior, and integration against the real `medicall_api` SQLite ASGI app).
- **Unverified (no live provider keys in environment):** Live WebSocket connections to `ELEVENLABS_API_KEY` (`scribe_v2_realtime`, `eleven_flash_v2_5`) and live `GEMINI_API_KEY` streaming inference were not executed.
