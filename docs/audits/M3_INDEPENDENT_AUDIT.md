# MediCall AI — Milestone 3 Independent Engineering & Reliability Audit

- **Audit Date:** 2026-11-26
- **Scope:** `services/voice-worker/` (`medicall-voice`), `tests/voice/`, `docs/voice-worker.md`, `SUMMARY.md`, and integration contracts with `services/api/` (`medicall-api`).
- **Pipecat Version Verified:** `pipecat-ai==1.17.0` on Python `3.13.14` (macOS).
- **Executive Verdict:** **FAIL** — M3 has strong modular structure and passes all offline unit/pipeline checks (`106` tests, `ruff`, `mypy --strict`), **but cannot be approved as production-ready or safe for end-to-end M4 browser calling integration** until a reproduced **CRITICAL** cancel-then-rebook data-integrity defect, **5 HIGH** defects (sync race, spoken `"for"` phone-extraction drop & number-swap deadlock, `loguru`/interim PII leaks, macOS `.pth` import breakage, unverified WebRTC DTLS/RTP media), and live provider validation are resolved.

---

## 1. Execution Path Trace & Architecture Assessment

Traced runtime path end-to-end from source files (`routes.py` -> `session_manager.py` -> `builder.py` -> Pipecat `1.17.0` runtime -> `backend_client.py` / `services/api`):

1. **Ingress (`routes.py`):** `POST /webrtc/offer` validates `_OfferPayload` -> `VoiceSessionManager.handle_webrtc_offer` checks config completeness (`ELEVENLABS_API_KEY`, `ELEVENLABS_VOICE_ID`, `GEMINI_API_KEY`/`GOOGLE_API_KEY`, `INTERNAL_SERVICE_TOKEN`, `BACKEND_API_BASE_URL`) and `max_concurrent_sessions`.
2. **Session & Peer Creation (`session_manager.py`):** `SmallWebRTCRequestHandler.handle_web_request` creates `SmallWebRTCConnection`, initializes SDP answer, invokes `_on_new_connection` -> `POST /api/v1/calls` (`status="CONNECTING"`) -> `build_voice_pipeline(...)` -> starts `CallSessionRunner` (`WorkerRunner` + `PipelineWorker`).
3. **Audio & Pipeline Chain (`builder.py`):**
   `transport.input()` -> `RTVIProcessor` -> `ElevenLabsRealtimeSTTService` (`CommitStrategy.MANUAL`) -> `LLMUserAggregator` (`SileroVADAnalyzer` + `LocalSmartTurnAnalyzerV3`) -> `GoogleLLMService` (`tools=[check_doctor_availability, book_appointment, cancel_appointment]`) -> `ElevenLabsTTSService` -> `transport.output()` -> `LLMAssistantAggregator`.
4. **Pipecat 1.17.0 Alignment (`VERIFIED`):** Avoids deprecated `PipelineTask`, `PipelineRunner`, `InputParams`, and `adapters.schemas`. Verified in Pipecat source that `LLMUserAggregator._on_vad_speech_stopped` broadcasts `VADUserStoppedSpeakingFrame` both downstream and upstream, so `ElevenLabsRealtimeSTTService` receives `VADUserStoppedSpeakingFrame` upstream and issues manual WS `commit: true` when connected. Verified `ElevenLabsTTSService._handle_interruption` drops active TTS audio contexts cleanly on `InterruptionFrame`. Verified `LLMAssistantAggregator._is_deferred` + `async_tool_messages` handle `cancel_on_interruption=False` cleanly without breaking sync tool updates.

---

## 2. Commands & Verification Results Observed

| Check | Exact Command | Outcome | Scope / Notes |
|---|---|---|---|
| Full Test Suite | `uv run --no-sync pytest -v` | **106 passed** (0 warnings, 4.86s) | `79` M1/M2 API tests + `27` M3 tests using mocked/scripted STT/LLM/TTS & ASGI DB |
| Lint | `uv run --no-sync ruff check services/api services/voice-worker tests` | **Passed** (0 errors) | Full workspace source and tests |
| Format Check | `uv run --no-sync ruff format --check services/api services/voice-worker tests` | **Passed** (84 files formatted) | All Python files |
| Strict Typecheck | `uv run --no-sync mypy services/api/src services/voice-worker/src` | **Passed** (64 source files) | Strict Pydantic + Python 3.13 typing |
| Env / Import Check | `uv run --no-sync python -c "from medicall_voice..."` | **FAILED (`ModuleNotFoundError`)** | `_editable_impl_medicall_voice.pth` had BSD `hidden` flag; passes only with `PYTHONPATH` |
| Live Provider Keys | `os.getenv(...)` check | **UNSET** | `ELEVENLABS_API_KEY`, `ELEVENLABS_VOICE_ID`, `GEMINI_API_KEY`, `GOOGLE_API_KEY` all `False` |
| Empirical Repros | Non-modifying Python probe against `medicall_api` & `extractor` | **Reproduced 5 defects** | Confirmed Findings #1, #3, #4, #5, #8 below |

---

## 3. Detailed Audit Findings

### [F-01] CRITICAL — Re-booking a cancelled slot in the same call replays the cancelled appointment as `"BOOKED"` (**DEFECT**)

- **Location:** `services/voice-worker/src/medicall_voice/tools/handlers.py:268-307`, `handlers.py:584-595`; interacts with `services/api/src/medicall_api/services/booking_service.py:99-107`, `booking_service.py:234-243`.
- **Issue:** `AppointmentToolExecutor` caches `Idempotency-Key` under `logical_sig = ("book", parsed.doctor_id, parsed.slot_id, verified_e164)` in `_active_idempotency_keys` (`handlers.py:268-269`) and clears keys only when an exception occurs (`handlers.py:330-331`). A committed `201 BOOKED` response (`handlers.py:284-307`) leaves the key cached for the remainder of the call. Similarly, a successful `CANCELLED` call (`handlers.py:440-476`) retains its cancel key unless `SELECTION_REQUIRED`.
- **Why It Matters:** If a caller books a slot, cancels it in the same call (releasing the slot back to `AVAILABLE` and marking the appointment `CANCELLED`), and later re-books that slot, `book_appointment` reuses the old `Idempotency-Key`. `BookingService` replays the stale `BOOKED` response (`idempotent_replay=True`), **telling the agent and patient the slot is booked when the DB appointment is `CANCELLED` and the slot remains open**.
- **Empirical Evidence:** Executed probe against real seeded `medicall_api` SQLite app:
  `REPRO 1 (Cancel then rebook): b2 returned status= BOOKED replay= True id= b55abf3f-047d-4393-8e7d-49fed98af8c2 | ACTUAL DB STATUS= CANCELLED`
- **Recommended Fix:** Clear completed `Idempotency-Key` entries once a confirmed success settles into context (or scope attempt keys per user turn / invalidate `"book"` keys for the slot inside `execute_cancel_appointment`), retaining keys strictly across uncertain/timeout retries or intra-turn duplicate calls.

---

### [F-02] HIGH — Phone verification sync races ahead of `wait_until_synced()` on confirmation turn (**DEFECT**)

- **Location:** `services/voice-worker/src/medicall_voice/pipeline/builder.py:246-250`; `services/voice-worker/src/medicall_voice/pipeline/observers.py:189-221`, `observers.py:318-336`; `services/voice-worker/src/medicall_voice/tools/handlers.py:226-227`, `handlers.py:375`; Pipecat `LLMUserAggregator._maybe_emit_user_turn_stopped` & `BaseObject._call_event_handler`.
- **Issue:** `observers.py` does not trigger `PhoneVerificationCoordinator` on `TranscriptionFrame` (`lines 318-336`), waiting instead for `user_aggregator`'s `on_user_turn_stopped` handler (`builder.py:250`). In Pipecat `1.17.0`, `LLMUserAggregator` pushes `LLMContextFrame` downstream to Gemini **first**, then fires `on_user_turn_stopped` via `asyncio.create_task` (`BaseObject._call_event_handler`). When Gemini immediately issues `book_appointment`, `await self._phone.wait_until_synced()` (`handlers.py:227`) checks `if not self._pending_tasks: return` (`coordinator.py:77`) and returns immediately if the `on_user_turn_stopped` task has not scheduled `schedule_caller_utterance` yet.
- **Why It Matters:** A caller who explicitly confirms their number (`"Yes, book it now"`) can still trigger a spurious `PHONE_CONFIRMATION_REQUIRED` failure because `CONFIRM_CALLER` was not yet in `_pending_tasks`.
- **Recommended Fix:** Schedule/track a turn-verification barrier synchronously when `LLMContextFrame` passes `AgentStateObserver` (or schedule caller verification as soon as `TranscriptionFrame` completes in turn order before LLM invocation).

---

### [F-03] HIGH — Common English words `"for"` / `"won"` / `"ate"` corrupt spoken phone extraction & `VERIFIED` state deadlocks on number change (**DEFECT**)

- **Location:** `services/voice-worker/src/medicall_voice/phone/extractor.py:12-34`, `extractor.py:83-86`, `extractor.py:257-297`; `services/voice-worker/src/medicall_voice/phone/coordinator.py:151-158`.
- **Issue:**
  1. `_SPOKEN_DIGIT_WORDS` maps `"for": "4"`, `"won": "1"`, `"ate": "8"`, `"o": "0"`, and `_extract_digit_runs` absorbs them unconditionally next to numbers. Normal utterances containing `"for"` next to a 10-digit mobile number concatenate `"4"` onto the number (making 11 digits) and drop it completely.
  2. When `state == "VERIFIED"` (`coordinator.py:151-158`), `handle_caller_utterance` ignores a newly spoken different 10-digit number unless `_CORRECTION_HINT_PATTERNS` matches (`wrong|change|actually|instead...`). Asking `"Please book under 9811122233"` leaves `coordinator` stuck on the first verified number and rejects subsequent tool calls even if the agent repeats the new number.
- **Empirical Evidence:**
  - `extract_phone_candidates('Can you check for 9876543210')` -> `candidates=[]`
  - `extract_phone_candidates('My number is 9876543210 for booking with Dr Sharma')` -> `candidates=[]`
  - `coord.handle_caller_utterance('Please book under 9811122233')` while `VERIFIED` -> remained `VERIFIED (+919876543210)`.
- **Recommended Fix:** Restrict homophone word mapping (`for`, `won`, `ate`) strictly to multi-word spoken-digit runs (never adjacent to standalone digit tokens), and trigger `_reset_and_submit` in `VERIFIED` state whenever a distinct valid 10-digit candidate appears alongside booking/number phrasing.

---

### [F-04] HIGH — Three PII leakage gaps bypass worker log and transcript redaction (**DEFECT**)

- **Location:** `services/voice-worker/src/medicall_voice/logging_utils.py:39-44`, `logging_utils.py:147-176`; `services/voice-worker/src/medicall_voice/pipeline/observers.py:295-336`; `services/voice-worker/src/medicall_voice/clients/backend_client.py:194-201`.
- **Issue:**
  1. `configure_logging()` attaches `PIIRedactingFilter` only to stdlib `logging.getLogger("medicall_voice")`. Pipecat emits logs via `loguru.logger` (default level `DEBUG`), where `LLMService._run_function_call` logs full tool arguments `{'caller_phone': '+919876543210'}` unredacted to stderr.
  2. `_INDIAN_PHONE_REGEX` (`[\s.-]?\d`) misses commas (`"98765, 43210"`), 9-digit interim chunks (`"987654321"` in `InterimTranscriptionFrame`), and spoken-word numbers (`"nine eight seven six five four three two one zero"`), sending raw digits into persisted `CallTranscriptTurn` rows and `WS /ws/v1/events` (`TRANSCRIPT_UPDATED`).
- **Empirical Evidence:** Direct run printed unredacted `loguru` tool args (`+919876543210`) and `sanitize_text` left `'987654321'`, `'98765, 43210'`, and `'nine eight seven six five four three two one zero'` untouched.
- **Recommended Fix:** Install a Loguru sink filter/patcher applying `sanitize_text`; add `,` to `_INDIAN_PHONE_REGEX`, mask 6–9 digit interim prefixes starting with `[6-9]`, and mask 10-token spoken digit sequences before ingesting transcripts.

---

### [F-05] HIGH — macOS `uv` `.pth` `UF_HIDDEN` attribute breaks standalone `medicall_voice` import (**DEFECT**)

- **Location:** `Makefile:3-4,27-28`; `.venv/lib/python3.13/site-packages/_editable_impl_medicall_voice.pth`.
- **Issue:** `ls -laO` confirms `_editable_impl_medicall_voice.pth` still has the BSD `hidden` flag set, causing Python 3.13 `site.py` to skip adding `services/voice-worker/src` to `sys.path`. Only `pytest` and `mypy` bypassed this via `pyproject.toml` `pythonpath` / `mypy_path`.
- **Empirical Evidence:** `uv run --no-sync python -c "from medicall_voice.phone.extractor import extract_phone_candidates"` exited `1` (`ModuleNotFoundError: No module named 'medicall_voice'`).
- **Recommended Fix:** Ensure `make sync` / `make run-voice` unhide `.pth` files reliably (or use non-hidden wheel installs / explicit `--app-dir services/voice-worker/src`) and verify bare `python -c "import medicall_voice"` without `PYTHONPATH` in `Makefile`.

---

### [F-06] HIGH — Existing WebRTC test stops at SDP answer creation and does not test media, ICE connectivity, or live callbacks (**PARTIALLY VERIFIED / GAP**)

- **Location:** `tests/voice/test_pipeline_and_webrtc.py:355-450`.
- **Issue:** `test_webrtc_offer_negotiation_limits_and_clean_teardown` monkeypatches `build_voice_pipeline` with `_PassThroughProcessor` for STT/LLM/TTS (`lines 365-374`), omits `peer.setRemoteDescription(answer)`, and never exchanges live ICE/DTLS packets. Consequently, `on_client_connected`, `ACTIVE` status transition, opening LLM greeting, `SmallWebRTCInputTransport.read_audio_frame` (including `48kHz -> 16kHz` resampling), `SmallWebRTCOutputTransport.write_audio_frame`, and `on_client_disconnected` are untested in WebRTC execution.
- **Recommended Fix:** Add a loopback WebRTC integration test where `peer.setRemoteDescription(RTCSessionDescription(**answer))` completes DTLS/ICE connection against `SmallWebRTCConnection`, verifies `CALL_SESSION -> ACTIVE` + opening greeting trigger + audio frame flow + peer-initiated close -> `DISCONNECTED`.

---

### [F-07] MEDIUM — `interruption_count` counts polite turns as interruptions, and interrupted phone repetition/tool state tracking desyncs (**DEFECT**)

- **Location:** `services/voice-worker/src/medicall_voice/pipeline/observers.py:280-293`; Pipecat `LLMUserAggregator._on_user_turn_started`.
- **Issue:**
  1. `VADUserTurnStartStrategy(enable_interruptions=True)` emits `InterruptionFrame` at the start of **every** user utterance, even while the bot is silent. `observers.py:281` increments `self.interruption_count += 1` unconditionally, inflating interruption counts.
  2. When `InterruptionFrame` interrupts `_assistant_chunks` right after the bot spoke all 10 digits (`line 282-289`), `observers.py` finalizes the interrupted transcript without calling `self._phone.schedule_agent_utterance(partial)`, so an immediate caller `"yes!"` stays stuck in `AWAITING_REPETITION`.
  3. Line `291` sets `self._tool_in_progress = False` unconditionally on `InterruptionFrame`, even while `cancel_on_interruption=False` writes (`book_appointment`, `cancel_appointment`) continue executing.
- **Recommended Fix:** Count `interruption_count` only when `_agent_currently_speaking` (or active LLM streaming) is true; invoke `schedule_agent_utterance(partial)` when finalizing interrupted agent chunks; track non-cancellable tool tasks separately in `AppointmentToolExecutor`.

---

### [F-08] MEDIUM — `book_appointment` `logical_sig` omits `patient_name` & `reason_for_visit`, causing `409 IDEMPOTENCY_CONFLICT` (**DEFECT**)

- **Location:** `services/voice-worker/src/medicall_voice/tools/handlers.py:268-269`; `services/api/src/medicall_api/services/booking_service.py:88-95`.
- **Issue:** `handlers.py` derives `logical_sig` without `patient_name` or `reason_for_visit`, whereas `BookingService` hashes both fields into its idempotency payload check. Calling `book_appointment` again with added `patient_name` triggers HTTP `409 IDEMPOTENCY_CONFLICT`.
- **Empirical Evidence:** `REPRO 2`: `{'ok': False, 'error_code': 'IDEMPOTENCY_CONFLICT', 'message': 'Idempotency key was already used with a different request payload.', 'retryable': False}`.
- **Recommended Fix:** Include normalized `patient_name` and `reason_for_visit` inside `logical_sig` alongside Fixing `[F-01]`.

---

### [F-09] MEDIUM — WebRTC route validation gaps (`500` on malformed SDP/ICE), `restart_pc` key desync, and silent disconnect hang (**DEFECT**)

- **Location:** `services/voice-worker/src/medicall_voice/api/routes.py:156-185,211`; `services/voice-worker/src/medicall_voice/pipeline/session_manager.py:142-153,321-356`.
- **Issue:**
  1. Malformed SDP (`setRemoteDescription` `ValueError`), malformed ICE candidates (`candidate_from_sdp` `ValueError` at `routes.py:211`), and `ConnectionMode.SINGLE` `HTTPException(409)` are unhandled in `routes.py` (`handle_webrtc_offer` only catches 4 worker errors; `handle_webrtc_patch` has no runtime error handling around `handle_webrtc_patch`), resulting in raw `500` responses for malformed payloads.
  2. `SmallWebRTCConnection.renegotiate(restart_pc=True)` allocates a new `pc_id` (`connection.py:341,484`), while `VoiceSessionManager._sessions` remains keyed on the old `pc_id`.
  3. Sudden client network loss (`ICE` `"disconnected"`/`"failed"`) leaves `SmallWebRTCClient` tracks cleared without firing `on_client_disconnected` until `pipeline_idle_timeout_secs` (`300s`).
- **Recommended Fix:** Catch SDP/ICE parse `ValueError`/`HTTPException` in `routes.py`; re-key or reject `restart_pc=True` cleanly; monitor peer `is_connected()` / ICE failure in `CallSessionRunner` with a short grace window (`15-30s`).

---

### [F-10] MEDIUM — Tool outer timeout truncates `_resolve_uncertain_booking`; `cancel_appointment` lacks uncertain-outcome lookup; sequential agent turns can overwrite `_pending_agent_text` (**DEFECT / RISK**)

- **Location:** `services/voice-worker/src/medicall_voice/tools/handlers.py:272-283,308-325` & `config.py:38-41`; `backend_client.py:410-429`; `observers.py:376-382`.
- **Issue:**
  1. Inner `backend_request_timeout_secs` is `10.0s`, while outer `tool_call_timeout_secs` is `15.0s`, leaving insufficient headroom for `_resolve_uncertain_booking` (and its read retries) after an `httpx` timeout before `asyncio.wait_for` raises `TimeoutError` (`handlers.py:308`). Furthermore, outer `TimeoutError` skips lookup verification, and `cancel_appointment` (`backend_client.py:418-428`) never checks `lookup_appointments` on uncertain timeouts.
  2. In `observers.py:380`, `_pending_agent_text = assembled` overwrites an un-flushed preliminary LLM text turn (e.g., `"Let me check..."` before a tool call) if a second `LLMFullResponseEndFrame` completes before `BotStoppedSpeakingFrame`.
- **Recommended Fix:** Run `_resolve_uncertain_*` outside the primary mutation `wait_for` budget using a dedicated lookup timeout; queue/append pending agent segments cleanly as distinct turns if a new `LLMFullResponseStartFrame` arrives before TTS completes.

---

### [F-11] LOW — Unauthenticated `/sessions`, greedy partial-number concatenation, and dropped `alternative_slots` details

- **Location:** `services/voice-worker/src/medicall_voice/api/routes.py:120-127`; `services/voice-worker/src/medicall_voice/phone/extractor.py:146-157`; `services/voice-worker/src/medicall_voice/clients/backend_client.py:550-555`.
- **Details:** `GET /sessions` lacks `X-Internal-Token` or auth guard; `extractor.py:151-156` concatenates arbitrary 4–9 digit fragments across prose words (`"from 8000 to 123456"` -> `"+918000123456"`); `BackendApiClient._parse_response` drops `error.details.alternative_slots` on `SlotAlreadyBookedError` (`409`).

---

## 4. Verification Matrix

| Area | Classification | Evidence & What Remains Unproven |
|---|---|---|
| Config, validation, & typed errors | **VERIFIED** | Unit tests validate missing/placeholder env vars, ICE STUN/TURN generation, and non-secret `/health` + `503`/`200` `/readiness`. |
| Phone normalization & extractor | **PARTIALLY VERIFIED / DEFECT** | Digit/group/`double`/`triple`/`oh` happy paths pass; `"for"` preemption/suffix failure (`F-03`), partial concatenation (`F-11`), and `VERIFIED` swap deadlock (`F-03`) proven broken. |
| Phone verification state gate | **PARTIALLY VERIFIED / DEFECT** | End-to-end backend gate tested via HTTP ASGI; async turn-end sync race (`F-02`), interrupted repetition sync (`F-07`), and `VERIFIED` replacement (`F-03`) broken/unproven in live STT. |
| Appointment tools & idempotency | **PARTIALLY VERIFIED / DEFECT** | Single-shot booking, idempotent replay, timeout lookup recovery, and ownership cancel pass; cancel-then-rebook stale `"BOOKED"` replay (`F-01`) and `patient_name` `409` (`F-08`) reproduced. |
| Observability, PII, & telemetry | **PARTIALLY VERIFIED / DEFECT** | Ordered queue, dedupe, zero-turn `None` latencies pass; Loguru raw phone leak (`F-04`), interim/spoken PII leaks (`F-04`), and inflated `interruption_count` (`F-07`) proven. |
| Pipecat pipeline & turn behavior | **TESTED WITH MOCKS** | Tested with real `SileroVADAnalyzer`, `LocalSmartTurnAnalyzerV3`, `LLMContextAggregatorPair`, and `WorkerRunner`, but using `_PassThroughProcessor`/`_ScriptedLLMProcessor`/`_ScriptedTTSProcessor`. |
| WebRTC SDP negotiation & limits | **PARTIALLY VERIFIED** | Real `aiortc` SDP offer -> 200 answer, 422 empty-SDP, and 503 session cap tested; DTLS/ICE connected state, audio track RTP frames, and `on_client_connected` callback **UNVERIFIED**. |
| ElevenLabs STT/TTS & Gemini live sockets | **UNVERIFIED** | Constructor-only instantiation verified offline; `ELEVENLABS_API_KEY`, `ELEVENLABS_VOICE_ID`, and `GEMINI_API_KEY` absent -> no live WS/gRPC audio streaming or Gemini tool calling executed. |
| Real browser mic-to-speaker E2E | **UNVERIFIED** | M4 frontend absent; no real browser WebRTC audio + barge-in test performed. |

---

## 5. Production-Readiness Assessment & Prioritized Remediation Plan

M3 is **not yet safe for production deployment or final M4 E2E calling acceptance**. Fix these items before moving to M4 voice calling verification:

1. **P0 (`F-01`, `F-08`):** Scope idempotency keys in `tools/handlers.py` per attempt/turn (including `patient_name` and `reason_for_visit`), invalidate booking keys upon cancellation, and never reuse completed terminal keys across subsequent booking attempts.
2. **P0 (`F-04`):** Add a Loguru PII/secret redaction filter alongside stdlib `logging`, plus comma/interim-prefix/spoken-digit scrubbing in `logging_utils.py`.
3. **P1 (`F-02`, `F-03`, `F-07`):** Synchronize `PhoneVerificationCoordinator` before LLM tool execution on `LLMContextFrame`/`TranscriptionFrame`; isolate `"for"`/`"won"`/`"ate"` from numeric contexts and unlock `VERIFIED` phone replacement; count `interruption_count` only during active bot speech and schedule repetition verification on interrupted agent turns.
4. **P1 (`F-05`):** Make `medicall_voice` import reliably under `uv run` on macOS without needing `PYTHONPATH`.
5. **P2 (`F-06`, `F-09`, `F-10`):** Add SDP/ICE `422` validation and WebRTC watchdog/reconnect handling; give `_resolve_uncertain_booking` (and cancel lookup) a dedicated timeout budget; add a real ICE-connected `aiortc` WebRTC audio loopback test.
6. **P2 (`Live Providers`):** Run an interactive live key smoke test with real ElevenLabs (`scribe_v2_realtime`, `eleven_flash_v2_5`) and Gemini (`gemini-2.5-flash`) before final release.
