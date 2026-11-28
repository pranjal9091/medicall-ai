# MediCall AI — M3 Remediation Round 2 Independent Audit Report

**Audit Date:** 2026-11-27  
**Auditor Role:** Independent Principal Systems & Voice AI Reliability Auditor  
**Audit Scope:** Strict adversarial verification of M3 Remediation Round 2 targeting the three `F-02` defects (A, B, C) reported in [`M3_ROUND_1_INDEPENDENT_VERIFICATION.md`](M3_ROUND_1_INDEPENDENT_VERIFICATION.md), verification of `F-01` non-regression, and evaluation of static/runtime quality gates.

---

## 1. Executive Verdict

### Remediation Round 2 Verdict: **PASS**
All three `F-02` defects identified in Round 1 verification have been rigorously and deterministically resolved:
- **Defect A (Interruption Safety):** **VERIFIED FIXED** (Severity: HIGH)
- **Defect B (Turn Correlation & Duplicate STT):** **VERIFIED FIXED** (Severity: MEDIUM)
- **Defect C (Speculative Frames):** **VERIFIED FIXED** (Severity: MEDIUM / LATENT)
- **F-01 Booking Idempotency Integrity:** **VERIFIED UNCHANGED & PASSING** (Severity: CRITICAL)

### Overall Milestone 3 Verdict: **PARTIAL PASS / INCOMPLETE**
While the two critical conversational safety barriers (`F-01` booking idempotency and `F-02` phone verification synchronization gate) are now verified reliable under adversarial concurrency, M3 as a whole cannot be certified complete until findings `F-03` through `F-11` (e.g., bare workspace package installation, WebRTC rate limits, and live provider credential tests) are addressed. **M4 must not start until M3 packaging and live credential verification are completed.**

---

## 2. Independent Verification Summary by Defect

### A. F-02 Defect A: Interruption Safety & State Poisoning
- **Pre-Fix Failure Mode:** When an ordinary caller turn (e.g. asking for doctor availability) was interrupted by barge-in after phone verification was already `VERIFIED`, Pipecat's `FrameProcessor._start_interruption()` cancelled the gate processor's active task (`asyncio.CancelledError`). The coordinator's `_run_ordered_turn` treated `CancelledError` as an unhandled sync failure (`_sync_stale=True`), permanently poisoning the coordinator and causing subsequent `book_appointment` calls to fail closed with `PHONE_VERIFICATION_SYNC_FAILED`.
- **Source Code Verification:**
  - In [`phone_gate.py`](file:///Users/pranjalsingh/Desktop/nexovAI/services/voice-worker/src/medicall_voice/pipeline/phone_gate.py#L50-L57): `PhoneVerificationGateProcessor.process_frame` intercepts `InterruptionFrame` prior to downstream cancellation and calls `self._phone.mark_turn_interrupted(token, pipeline_interrupted=True)`. In addition, line 108 catches `asyncio.CancelledError` in `_sync_turn` and marks the turn interrupted if the interruption counter advanced.
  - In [`coordinator.py`](file:///Users/pranjalsingh/Desktop/nexovAI/services/voice-worker/src/medicall_voice/phone/coordinator.py#L260-L287): `PhoneVerificationCoordinator._run_ordered_turn` discriminates cancellation causes:
    1. If `self._closed`: Sets non-retryable `PhoneVerificationSyncError`.
    2. If `token in self._pipeline_interrupted_tokens and token not in self._mutating_tokens`: Treats non-mutating barge-ins as clean completions (`success=True, failure=None`). The contiguous sequence counter `_synced_turn_seq` advances so `wait_until_synced` does not hang, while any pre-existing `_failed_tokens` from earlier real backend failures are preserved.
    3. If `token in self._mutating_tokens`: Interruption during an active phone state mutation is marked failed (`_unsettled_interrupted_mutations.add(token)`, `_sync_stale=True`), and raises retryable `PhoneVerificationSyncError`, leaving unconfirmed phone states fail-closed.
    4. Unexpected external cancellations without pipeline interruption fail closed with `_sync_stale=True`.
  - In [`coordinator.py`](file:///Users/pranjalsingh/Desktop/nexovAI/services/voice-worker/src/medicall_voice/phone/coordinator.py#L747-L788): `_recover_confirm_after_unsettled_mutation` and `_recover_repetition_after_unsettled_mutation` reconcile severed HTTP requests. If the server committed `VERIFIED` on the database before the network disconnected, follow-up confirmation catches `409 INVALID_STATE_TRANSITION`, calls `await self._backend.get_call(self._call_id)`, and uses `_matches_candidate_mask` to verify that the backend's masked number matches the expected candidate.
  - In [`coordinator.py`](file:///Users/pranjalsingh/Desktop/nexovAI/services/voice-worker/src/medicall_voice/phone/coordinator.py#L807-L835): If the caller instead follows an interrupted confirmation with rejection (`"No, that is wrong"`), `_reject_caller` catches the conflict and calls `_reset_backend`, cleanly reverting to `NOT_PROVIDED`.
  - In [`coordinator.py`](file:///Users/pranjalsingh/Desktop/nexovAI/services/voice-worker/src/medicall_voice/phone/coordinator.py#L134-L141,L837-L870): `_is_obsolete_turn(token)` and monotonic `_min_valid_turn_token` prevent late-finishing older requests from overwriting newer user decisions.
- **Empirical Adversarial Test:**
  - Executed custom adversarial scenario: Caller submits number A (`+919876543210`), confirms A, barge-in occurs mid-flight. Caller then changes number to B (`+919123456789`) and confirms B. A's delayed request is subsequently allowed to complete late.
  - Result: Late request A failed with `PhoneVerificationSyncError`, `_is_obsolete_turn` rejected applying A's result, and the session remained verified on Number B (`+919123456789`, masked `+91 ••••••6789`).
- **Verdict:** **VERIFIED FIXED**

---

### B. F-02 Defect B: Turn Correlation & Duplicate STT Collapsing
- **Pre-Fix Failure Mode:** Consecutive identical STT `TranscriptionFrame`s caused `LLMUserAggregator` to assemble `"my number is 9876543210 my number is 9876543210"` on `LLMContextUserTurnFrame` while `AgentStateObserver` collapsed its buffer to `"my number is 9876543210"`. `_consume_gate_synced_turn` failed on exact equality, leaving `_gate_synced_turns` jammed at index `0` and causing double verification scheduling across subsequent turns.
- **Source Code Verification:**
  - In [`builder.py`](file:///Users/pranjalsingh/Desktop/nexovAI/services/voice-worker/src/medicall_voice/pipeline/builder.py#L252-L257): `on_user_turn_stopped` forwards `turn_timestamp=timestamp` from `UserTurnStoppedMessage.timestamp` to `observer.mark_user_turn_stopped`.
  - In [`observers.py`](file:///Users/pranjalsingh/Desktop/nexovAI/services/voice-worker/src/medicall_voice/pipeline/observers.py#L56-L141): Added `_GateSyncedTurn(normalized_text, timestamp, turn_seq)` and `_tokens_expand_chunk_sequence` / `_gate_text_matches_final` to match aggregated STT adjacent duplicate chunk expansions against collapsed observer transcript chunks.
  - In [`observers.py`](file:///Users/pranjalsingh/Desktop/nexovAI/services/voice-worker/src/medicall_voice/pipeline/observers.py#L345-L422): `_consume_gate_synced_turn` prunes stale older timestamped entries (`entry.timestamp < ts_clean`), correlates matching timestamps first, and supports scan-ahead matching past stale unmatched entries without crossing timestamp boundaries.
  - In [`observers.py`](file:///Users/pranjalsingh/Desktop/nexovAI/services/voice-worker/src/medicall_voice/pipeline/observers.py#L446-L462): Timestamped callbacks deduplicate by `ts_clean` via `_finalized_caller_timestamps` and `_finalized_caller_turns`, ensuring separate legitimate turns with identical text (e.g. repeated `"Yes"` turns) are not dropped.
  - In [`phone_gate.py`](file:///Users/pranjalsingh/Desktop/nexovAI/services/voice-worker/src/medicall_voice/pipeline/phone_gate.py#L83-L91): `PhoneVerificationGateProcessor._sync_turn` checks `observer.was_turn_finalized_by_stop(text, timestamp=timestamp)`. When `LLMUserAggregator` emits `on_user_turn_stopped` before the gate dequeues `LLMContextUserTurnFrame`, the gate waits on `_await_pending_sync()` without launching a duplicate sync or leaving an orphan queue entry.
  - In [`observers.py`](file:///Users/pranjalsingh/Desktop/nexovAI/services/voice-worker/src/medicall_voice/pipeline/observers.py#L509-L514): `flush_pending_turns` runs `_consume_gate_synced_turn` before scheduling, preventing duplicate verification on teardown.
- **Verdict:** **VERIFIED FIXED**

---

### C. F-02 Defect C: Speculative Frame Filtering
- **Pre-Fix Failure Mode:** `PhoneVerificationGateProcessor` processed `LLMContextUserTurnFrame` and `LLMContextFrame` unconditionally, triggering backend mutations on provisional `speculation=True` frames emitted by `LLMUserAggregator` before the user finished speaking.
- **Source Code Verification:**
  - In [`phone_gate.py`](file:///Users/pranjalsingh/Desktop/nexovAI/services/voice-worker/src/medicall_voice/pipeline/phone_gate.py#L63-L73): `process_frame` extracts `is_speculation = bool(getattr(frame, "speculation", False))`.
  - For `LLMContextUserTurnFrame`: `_sync_turn` is only invoked when `not is_speculation`.
  - For `LLMContextFrame`: `_await_pending_sync` is only invoked when `not is_speculation`.
  - Line 73 pushes all frames (both speculative and non-speculative) downstream so LLM speculative processing is uninterrupted.
  - Verified that `AgentStateObserver.on_push_frame` does not trigger phone verification on `LLMContextUserTurnFrame` or `LLMContextFrame`, ensuring no indirect mutations occur.
- **Verdict:** **VERIFIED FIXED**

---

## 3. F-01 Booking Idempotency Integrity Verification

- Inspected [`services/voice-worker/src/medicall_voice/tools/handlers.py`](file:///Users/pranjalsingh/Desktop/nexovAI/services/voice-worker/src/medicall_voice/tools/handlers.py#L731-L850).
- Confirmed lines 731–830 implementing `_get_or_create_idempotency_key`, `_clear_idempotency_key`, `_record_booking_outcome`, `_invalidate_booking_keys_after_cancel`, and `_should_rebook_after_stale_replay` were **NOT modified** during Round 2.
- All 12 `F-01` tests in [`tests/voice/test_backend_client_and_tools.py`](file:///Users/pranjalsingh/Desktop/nexovAI/tests/voice/test_backend_client_and_tools.py#L320-L900) passed cleanly in the full test run:
  - `test_f01_book_cancel_rebook_same_slot_in_same_call_creates_new_appointment` PASSED
  - `test_f01_duplicate_retry_and_uncertain_timeout_recovery_preserve_idempotency` PASSED
  - `test_f01_external_cancel_forces_fresh_rebooking_instead_of_stale_replay` PASSED
  - `test_f01_distinct_payloads_and_distinct_slots_never_collide` PASSED
  - `test_f01_concurrent_same_slot_booking_attempts_enforce_single_winner` PASSED
- **Verdict:** **VERIFIED FIXED / NO REGRESSION**

---

## 4. Test Suite and Quality Gate Results

Independent execution of all quality commands produced the following exact results:

| Verification Gate | Command | Exit Code | Output Summary |
| --- | --- | :---: | --- |
| Ruff Lint | `uv run --no-sync ruff check services/api services/voice-worker tests` | `0` | `All checks passed!` |
| Ruff Format | `uv run --no-sync ruff format --check services/api services/voice-worker tests` | `0` | `85 files already formatted` |
| Mypy Typecheck | `uv run --no-sync mypy services/api/src services/voice-worker/src` | `0` | `Success: no issues found in 65 source files` |
| Bare Import Check | `uv run --no-sync python -c "import medicall_voice, medicall_api"` | `1` | `ModuleNotFoundError: No module named 'medicall_voice'` (`F-03` packaging unresolved) |
| PYTHONPATH Import Check | `PYTHONPATH=... uv run --no-sync python -c "import medicall_voice, medicall_api"` | `0` | `PYTHONPATH_IMPORT_SUCCESS` |
| Full Test Suite | `uv run --no-sync pytest -v` | `0` | **`123 passed in 7.47s`** |

### Evaluation of Round 2 Test Assertions
The 7 new regression tests in [`tests/voice/test_pipeline_and_webrtc.py`](file:///Users/pranjalsingh/Desktop/nexovAI/tests/voice/test_pipeline_and_webrtc.py#L993-L1854):
- Use genuine `PipelineWorker`, `WorkerRunner`, and `LLMContextAggregatorPair` pipelines.
- Use explicit `asyncio.Event` synchronization barriers instead of arbitrary sleeps.
- Validate end-to-end tool execution against live SQLite test databases (e.g. asserting `book_res["status"] == "BOOKED"` or `PHONE_VERIFICATION_SYNC_FAILED`) rather than merely testing mock flags.

---

## 5. Remaining Findings (`F-03` to `F-11`)

The following audit findings from `docs/audits/M3_INDEPENDENT_AUDIT.md` remain **OPEN** and were out of scope for Round 2:

| Finding ID | Severity | Description | Current Status |
| --- | :---: | --- | --- |
| **`F-03`** | HIGH | Voice worker packaging (`medicall_voice` missing from root `pyproject.toml` workspace members; bare imports fail) | **OPEN** |
| **`F-04`** | MEDIUM | WebRTC SDP negotiation & SmallWebRTC transport session teardown edge cases | **OPEN** |
| **`F-05`** | MEDIUM | Production entrypoint CLI flags & run script configuration mismatch | **OPEN** |
| **`F-06`** | MEDIUM | Missing rate limiting & concurrency quotas on voice worker WebRTC endpoint | **OPEN** |
| **`F-07`** | LOW | STT interim transcription ordering & latency edge cases | **OPEN** |
| **`F-08`** | MEDIUM | ElevenLabs TTS streaming buffer overflow / chunk starvation | **OPEN** |
| **`F-09`** | LOW | Gemini tool definition schema drift / validation discrepancies | **OPEN** |
| **`F-10`** | LOW | Realtime WebSocket event hub subscriber backlog backpressure | **OPEN** |
| **`F-11`** | HIGH | End-to-end live provider integration verification with actual API keys | **UNVERIFIED** |

---

## 6. Recommended Next Actions

1. **Remediation Round 3:** Fix `F-03` (root workspace configuration so `medicall_voice` installs in editable mode and bare imports succeed without `PYTHONPATH`) and `F-05` (CLI entrypoints).
2. **Provider Key Integration Testing (`F-11`):** Run a live audio verification session with real ElevenLabs and Gemini API keys to validate real-world audio transport and STT/TTS latency under actual network conditions.
3. **Do not start M4** until `F-03` and `F-11` are resolved.
