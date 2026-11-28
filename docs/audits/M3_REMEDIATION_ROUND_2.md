# MediCall AI — M3 Remediation Round 2 Report

**Scope:** Pipecat Verification Gate Reliability (`F-02` follow-up defects A, B, and C identified in [`M3_ROUND_1_INDEPENDENT_VERIFICATION.md`](M3_ROUND_1_INDEPENDENT_VERIFICATION.md)).
**Out of Scope / Unchanged:** Verified `F-01` booking idempotency logic in `services/voice-worker/src/medicall_voice/tools/handlers.py` was not modified; audit findings `F-03`–`F-11` remain unaddressed and M4 has not started.

---

## 1. Pre-Fix Reproduction Evidence

Before modifying code, all three defects from Round 1 verification were reproduced locally against the real seeded `medicall_api` FastAPI application and Pipecat `1.17.0` frame types:

- **Defect A (HIGH):** Interrupting `PhoneVerificationGateProcessor._sync_turn` with `InterruptionFrame` on a non-phone utterance after phone verification already reached `VERIFIED` caused `FrameProcessor._start_interruption()` to cancel `__process_frame_task` (`asyncio.CancelledError`), which `PhoneVerificationCoordinator._run_ordered_turn` treated identically to a backend sync failure (`has_sync_failure=True`, `sync_error=CancelledError()`), blocking `book_appointment` with `PHONE_VERIFICATION_SYNC_FAILED`.
- **Defect B (MEDIUM):** Consecutive identical STT `TranscriptionFrame`s caused `LLMUserAggregator` to emit `"my number is 9876543210 my number is 9876543210"` on `LLMContextUserTurnFrame` while `AgentStateObserver` collapsed its buffer to `"my number is 9876543210"`. `_consume_gate_synced_turn` failed on exact equality, leaving `_gate_synced_turns` jammed at index `0` across subsequent turns (`redundant_schedule_calls` repeated Turn 1 and Turn 2).
- **Defect C (MEDIUM):** `LLMContextUserTurnFrame(text="Yes, confirm it", ..., speculation=True)` executed `_sync_turn`, advancing backend state to `VERIFIED` (`phone_confirmed=True`) and mutating `_gate_synced_turns` on provisional speculative input.

---

## 2. Implemented Changes

### Defect A — Interruption Discrimination, Fail-Closed Mutation Guard, Recovery & Stale Turn Protection

1. **Interruption propagation in [`phone_gate.py`](file:///Users/pranjalsingh/Desktop/nexovAI/services/voice-worker/src/medicall_voice/pipeline/phone_gate.py):**
   - `PhoneVerificationGateProcessor` tracks `_interruption_seq` and `_active_turn_token`.
   - When an `InterruptionFrame` arrives (before `super().process_frame` cancels `__process_frame_task`), and in `_sync_turn`'s `except asyncio.CancelledError:` handler, it invokes `self._phone.mark_turn_interrupted(token, pipeline_interrupted=True)`.

2. **Cancellation discrimination & contiguous turn accounting in [`coordinator.py`](file:///Users/pranjalsingh/Desktop/nexovAI/services/voice-worker/src/medicall_voice/phone/coordinator.py):**
   - Tracks `_interrupted_tokens`, `_pipeline_interrupted_tokens`, `_mutating_tokens`, `_unsettled_interrupted_mutations`, `_completed_tokens`, `_failed_tokens`, and `_min_valid_turn_token`.
   - **`self._closed` cancellation:** Records non-retryable `PhoneVerificationSyncError` (`_sync_stale=True`, `retryable=False`).
   - **Pipeline interruption on non-mutating turn** (`token in _pipeline_interrupted_tokens` and `token not in _mutating_tokens`): No backend write started; marks `token` completed so contiguous `_synced_turn_seq` catches up without setting `_sync_stale=True`, while preserving any pre-existing `_failed_tokens` / `_sync_stale` / `_sync_error` from earlier failed turns (e.g. HTTP 500 or unsettled mutations).
   - **Pipeline interruption on mutating turn** (`token in _mutating_tokens`): Records `token` in `_unsettled_interrupted_mutations` and `_failed_tokens`, sets `_sync_stale=True` and retryable `PhoneVerificationSyncError`, leaving verification fail-closed (`book_appointment` returns `PHONE_VERIFICATION_SYNC_FAILED`). `_reset_backend` also clears local `phone_confirmed` / `verified_phone_e164` before issuing `RESET`.
   - **Unexpected external cancellation:** Fails closed with `_sync_stale=True` and preserves `CancelledError` as `_sync_error`.

3. **Backend reconciliation after interrupted confirmation/rejection/submission ([`backend_client.py`](file:///Users/pranjalsingh/Desktop/nexovAI/services/voice-worker/src/medicall_voice/clients/backend_client.py), [`coordinator.py`](file:///Users/pranjalsingh/Desktop/nexovAI/services/voice-worker/src/medicall_voice/phone/coordinator.py)):**
   - Added `BackendApiClient.get_call(call_id)` (`GET /api/v1/calls/{call_id}`, `retry_safe=True`).
   - Added `_recover_confirm_after_unsettled_mutation` and `_recover_repetition_after_unsettled_mutation`: when a follow-up explicit confirmation encounters `BackendConflictError` (`409 INVALID_STATE_TRANSITION`) or `BackendValidationError` because the interrupted request already committed server-side `VERIFIED`, `coordinator` fetches authoritative state via `get_call`, verifies `phone_verification_status`, `phone_confirmed`, and `_matches_candidate_mask` (accommodating both API `•` masking and worker `X` masking), reconciles local state, and clears stale error state cleanly.
   - If the caller instead follows an interrupted server-committed confirmation with rejection (`"No, that is wrong"`), `_reject_caller` detects the state conflict and executes `_reset_backend` so rejection cleanly unconfirms the session.

4. **Obsolete / late turn protection in [`coordinator.py`](file:///Users/pranjalsingh/Desktop/nexovAI/services/voice-worker/src/medicall_voice/phone/coordinator.py):**
   - `_is_obsolete_turn(turn_token)` and monotonic `_min_valid_turn_token` ensure interrupted or strictly older turn tokens abort before issuing backend mutations and cannot overwrite newer decisions inside `_apply_backend_result`.

### Defect B — Observer/Gate Turn Correlation, STT Duplicate Tolerance, and Stop-vs-Gate Race Handling

1. **Timestamp propagation & duplicate tolerance ([`builder.py`](file:///Users/pranjalsingh/Desktop/nexovAI/services/voice-worker/src/medicall_voice/pipeline/builder.py), [`observers.py`](file:///Users/pranjalsingh/Desktop/nexovAI/services/voice-worker/src/medicall_voice/pipeline/observers.py)):**
   - `on_user_turn_stopped` passes `turn_timestamp` from Pipecat's `UserTurnStoppedMessage.timestamp` to `AgentStateObserver.mark_user_turn_stopped`.
   - Replaced string-only `_gate_synced_turns` with `_GateSyncedTurn(normalized_text, timestamp, turn_seq)`.
   - `_consume_gate_synced_turn` prunes stale older timestamped entries (`entry.timestamp < ts_clean`), correlates matching timestamps first, supports scan-ahead matching past stale unmatched entries, and uses `_gate_text_matches_final` / `_tokens_expand_chunk_sequence` to match `UserAggregator` adjacent-duplicate text (`"X X"`) against STT-deduplicated observer chunks (`"X"`).
   - `flush_pending_turns` checks `_consume_gate_synced_turn` before scheduling background verification so already-synced turns are not double-scheduled at shutdown.

2. **Separate identical utterances, duplicate delivery, and stop-vs-gate ordering ([`observers.py`](file:///Users/pranjalsingh/Desktop/nexovAI/services/voice-worker/src/medicall_voice/pipeline/observers.py), [`phone_gate.py`](file:///Users/pranjalsingh/Desktop/nexovAI/services/voice-worker/src/medicall_voice/pipeline/phone_gate.py)):**
   - Timestamped `mark_user_turn_stopped` callbacks deduplicate by `ts_clean` via `_finalized_caller_timestamps` and `_finalized_caller_turns` instead of dropping distinct turns with identical text.
   - `PhoneVerificationGateProcessor` deduplicates duplicate `(timestamp, normalized_text)` frames via `_synced_frame_keys` when `timestamp` is non-empty, and checks `observer.was_turn_finalized_by_stop(text, timestamp=timestamp)` so when `LLMUserAggregator` fires `on_user_turn_stopped` before the gate dequeues `LLMContextUserTurnFrame`, the gate waits on `_await_pending_sync()` without duplicating `sync_caller_utterance` or leaving an orphan `_gate_synced_turns` entry.

### Defect C — Ignoring Speculative Pipecat Frames

- In [`phone_gate.py`](file:///Users/pranjalsingh/Desktop/nexovAI/services/voice-worker/src/medicall_voice/pipeline/phone_gate.py), `PhoneVerificationGateProcessor.process_frame` inspects `bool(getattr(frame, "speculation", False))` on downstream `LLMContextUserTurnFrame` and `LLMContextFrame`:
  - `speculation=True` bypasses `_sync_turn`, `_await_pending_sync`, backend verification updates, and observer `_gate_synced_turns` recording while forwarding frames downstream untouched.
  - `speculation=False` executes committed verification barrier semantics unchanged.

---

## 3. Regression Tests Added

Added 7 deterministic async integration tests (using explicit `asyncio.Event` barriers, real `PipelineWorker`/`WorkerRunner`/`LLMContextAggregatorPair`/`PhoneVerificationGateProcessor`, and live in-process `medicall_api`) in [`tests/voice/test_pipeline_and_webrtc.py`](file:///Users/pranjalsingh/Desktop/nexovAI/tests/voice/test_pipeline_and_webrtc.py):

- `test_f02_r2_defect_a_verified_caller_interrupted_on_non_phone_turn_books`
- `test_f02_r2_defect_a_interrupted_confirm_blocks_booking_and_followup_recovers`
- `test_f02_r2_defect_a_backend_http_500_stays_fail_closed_even_after_interruption`
- `test_f02_r2_defect_a_older_interrupted_turn_cannot_overwrite_newer_decision`
- `test_f02_r2_defect_a_reject_recovery_and_close_fails_closed`
- `test_f02_r2_defect_b_duplicate_stt_frames_no_jam_and_rapid_identical_turns`
- `test_f02_r2_defect_c_speculation_frames_ignored_while_committed_turn_syncs`

---

## 4. Verification Results (Post-Final Edit)

| Check | Command | Observed Outcome |
| --- | --- | --- |
| Formatting | `uv run --no-sync ruff format --check services/api services/voice-worker tests` | Exit 0 (`85 files already formatted`) |
| Linting | `uv run --no-sync ruff check services/api services/voice-worker tests` | Exit 0 (`All checks passed!`) |
| Type Checking | `uv run --no-sync mypy services/api/src services/voice-worker/src` | Exit 0 (`Success: no issues found in 65 source files`) |
| Imports (`PYTHONPATH`) | `PYTHONPATH=services/voice-worker/src:services/api/src uv run --no-sync python -c "import medicall_voice, medicall_api; print('PYTHONPATH_IMPORTS_OK')"` | Exit 0 (`PYTHONPATH_IMPORTS_OK`) |
| Bare `.venv` Import | `uv run --no-sync python -c "import medicall_voice, medicall_api; print('BARE_IMPORTS_OK')"` | Exit 1 (`ModuleNotFoundError: No module named 'medicall_voice'`; `F-03` packaging out of scope) |
| Full Test Suite | `uv run --no-sync pytest -v` | Exit 0 (`123 passed in 12.45s`, including all `tests/api` and `tests/voice` `F-01`, `F-02`, and Round 2 suites) |
