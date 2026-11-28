# MediCall AI — M3 Remediation Round 1 Report

**Scope:** Targeted remediation of **F-01** (cancelled appointment replayed as `BOOKED` during same-call rebooking) and **F-02** (phone verification synchronization race and fail-open sync errors before tool execution) from `docs/audits/M3_INDEPENDENT_AUDIT.md`.

**Out of Scope:** Remaining audit findings (`F-03`–`F-11`, including `.venv` editable `.pth` `hidden` flags tracked under `F-05` and live external provider verification) and Milestone 4 frontend work were intentionally left untouched in this round.

---

## 1. Finding Status Summary

| Finding | Title | Round 1 Status |
| --- | --- | --- |
| **F-01** | Cancelled appointment replayed as `BOOKED` during same-call rebooking | **FIXED** |
| **F-02** | Phone verification synchronization race & fail-open sync behavior before tool execution | **FIXED** |

---

## 2. F-01 — Cancelled Appointment Replay on Rebooking

### Original Defect & Pre-Fix Reproduction
Before remediation, executing a book -> cancel -> rebook sequence in the same call against the real FastAPI + seeded SQLite database produced:
1. Initial `execute_book_appointment` succeeded (`status="BOOKED"`, `appointment.status="CONFIRMED"`, `idempotent_replay=False`).
2. `execute_cancel_appointment` cancelled that appointment (`status="CANCELLED"`, DB row marked `CANCELLED`, `DoctorSlot.status="AVAILABLE"`).
3. Calling `execute_book_appointment` again in the same call with identical arguments returned `ok=True`, `status="BOOKED"`, `idempotent_replay=True`, and stale `appointment.status="CONFIRMED"` from backend `IdempotencyRecord`, while the database still held only the single `CANCELLED` appointment and `DoctorSlot.status="AVAILABLE"`.
4. Retrying the rebook with a different `patient_name` (`"Priya Nair"`) failed with `IDEMPOTENCY_CONFLICT` (`409`).

### Root Cause
In `services/voice-worker/src/medicall_voice/tools/handlers.py`:
- `AppointmentToolExecutor._active_idempotency_keys` cached `"book"` keys solely under `(doctor_id, slot_id, verified_e164)` without `patient_name` or `reason_for_visit`.
- `execute_cancel_appointment` never invalidated completed `"book"` keys after `status == "CANCELLED"` (and also left empty-selector `("cancel", verified_e164, "", "")` keys cached across subsequent appointments in the same call).
- Because the backend `IdempotencyRepository` caches committed JSON payloads for 24h (`idempotency_ttl_hours`), reusing an un-invalidated key replayed a stale serialized `CONFIRMED` payload for an already-cancelled appointment.

### Implemented Fix & Safety Rationale
Updated `AppointmentToolExecutor` in `services/voice-worker/src/medicall_voice/tools/handlers.py`:
1. **Payload-Complete Logical Keys:** `logical_sig` now includes trimmed `patient_name` and `reason_for_visit` (`("book", doctor_id, slot_id, verified_e164, patient_norm, reason_norm)`), matching backend payload hashing so distinct patient details never collide with `409 IDEMPOTENCY_CONFLICT`.
2. **Epoch-Guarded Lifecycle & Cancellation Invalidation:** Added `_booking_key_meta` and `_mutation_epoch`. When `execute_cancel_appointment` returns `status == "CANCELLED"`, `_invalidate_booking_keys_after_cancel` increments `_mutation_epoch` and removes matching `"book"` keys by `appointment_id` and/or `(doctor_id, slot_id, verified_e164)`. Completed empty-selector auto-cancel keys (`("cancel", verified_e164, "", "")`) are also cleared on `CANCELLED` (and superseded on new `BOOKED` completions) so future cancellations target new bookings cleanly.
3. **Key Preservation for Retries & Timeouts:** Retries of an active confirmed booking and recovery after `UncertainToolOutcomeError` / `TimeoutError` continue reusing the active `Idempotency-Key` cleanly (`idempotent_replay=True`), while deterministic domain rejections remove only the matching key (`key=idempotency_key`).
4. **Live-DB External Cancellation Safeguard:** `_should_rebook_after_stale_replay` checks `appointment.status == "CANCELLED"` and, when `idempotent_replay=True` (and not already `recovered_after_timeout`), verifies via `lookup_appointments(include_past=True)` that the replayed appointment is still `CONFIRMED`. If cancelled externally via REST/DB outside the voice executor, the stale key is cleared and a fresh key is minted to execute a genuine booking.

---

## 3. F-02 — Phone Verification Synchronization Race & Fail-Closed Handling

### Original Defect & Pre-Fix Reproduction
Before remediation, running Pipecat `1.17.0` `LLMUserAggregator` against a real `ImmediateToolLLM` processor reproduced two failure modes:
1. **Turn Ordering Race:** `LLMUserAggregator._push_aggregation` emits `LLMContextUserTurnFrame` and `LLMContextFrame` downstream **before** `_maybe_emit_user_turn_stopped` spawns `"on_user_turn_stopped"` via `asyncio.create_task`, and `_on_user_turn_inference_triggered` can emit `LLMContextFrame` before turn stop fires. When `ImmediateToolLLM` handled `LLMContextFrame` before `AgentStateObserver.mark_user_turn_stopped` scheduled `PhoneVerificationCoordinator.schedule_caller_utterance`, `_pending_tasks` was empty (`0`), `wait_until_synced()` returned immediately, and `execute_book_appointment` rejected a confirmed caller turn with `PHONE_CONFIRMATION_REQUIRED`.
2. **Fail-Open Sync Errors / Stale Phone State:** `wait_until_synced()` gathered tasks with `return_exceptions=True` and returned `None` after logging a timeout warning. When a previously `VERIFIED` caller attempted to change their number (`"Actually no, my new number is 9988776655"`) and `update_phone_verification` failed, `wait_until_synced()` silently returned and `execute_book_appointment` returned `BOOKED` using the stale previous phone number.

### Implemented Fix & Safety Rationale
1. **Inline Pipeline Turn Barrier (`PhoneVerificationGateProcessor`):**
   - Created `services/voice-worker/src/medicall_voice/pipeline/phone_gate.py` and wired it strictly between `user_aggregator` and `llm` in `services/voice-worker/src/medicall_voice/pipeline/builder.py` (exported in `pipeline/__init__.py`).
   - Synchronously reserves a monotonic turn token via `begin_caller_turn()` upon `LLMContextUserTurnFrame`, registers the normalized turn with `observer.mark_phone_turn_synced_by_gate(...)` before awaiting network I/O, and completes `sync_caller_utterance(...)` (or awaits `wait_until_synced()` on `LLMContextFrame`) **before** forwarding `LLMContextFrame` to `llm`. `CancelFrame` and `EndFrame` bypass wait barriers immediately.
   - Sync failures are captured inside `PhoneVerificationCoordinator` without crashing the pipeline task so the assistant remains responsive while mutating tools fail closed.
2. **Non-Duplicating `AgentStateObserver` Coordination:**
   - Updated `services/voice-worker/src/medicall_voice/pipeline/observers.py` (`mark_phone_turn_synced_by_gate`, `_consume_gate_synced_turn`, `mark_user_turn_stopped`) so `on_user_turn_stopped` logs final caller transcript telemetry without double-sending phone verification transitions already synced by the inline gate, while preserving fallback scheduling when `AgentStateObserver` runs standalone.
3. **Hardened `PhoneVerificationCoordinator` & Fail-Closed Tool Gate:**
   - Added `VoiceWorkerErrorCode.PHONE_VERIFICATION_SYNC_FAILED` and `PhoneVerificationSyncError` in `services/voice-worker/src/medicall_voice/errors.py`.
   - Upgraded `services/voice-worker/src/medicall_voice/phone/coordinator.py` with monotonic turn reservation tokens (`begin_caller_turn`), deadlock-free ordered FIFO execution (`_run_ordered_turn` using `_next_exec_seq` + `_abandoned_tokens` + synchronous `Future` waiters so cancellation cleanup never drops state), `sync_stale` / `sync_error` tracking (`_maybe_clear_sync_failure` clears failure only on completed backend transitions, never on non-phone turns), background exception logging without unretrieved task warnings, strict failure propagation in `wait_until_synced()`, and deterministic task cancellation + error notification in `close()`.
   - Added shared `_await_phone_sync_or_error` in `services/voice-worker/src/medicall_voice/tools/handlers.py` so both `execute_book_appointment` and `execute_cancel_appointment` fail closed with `PHONE_VERIFICATION_SYNC_FAILED` whenever `wait_until_synced()` raises or `has_sync_failure` is `True`.

---

## 4. Files Modified / Created

- `services/voice-worker/src/medicall_voice/tools/handlers.py`
- `services/voice-worker/src/medicall_voice/phone/coordinator.py`
- `services/voice-worker/src/medicall_voice/pipeline/phone_gate.py` *(new)*
- `services/voice-worker/src/medicall_voice/pipeline/__init__.py`
- `services/voice-worker/src/medicall_voice/pipeline/builder.py`
- `services/voice-worker/src/medicall_voice/pipeline/observers.py`
- `services/voice-worker/src/medicall_voice/errors.py`
- `tests/voice/test_backend_client_and_tools.py` *(5 new F-01 regression tests)*
- `tests/voice/test_pipeline_and_webrtc.py` *(5 new F-02 deterministic concurrency/pipeline tests)*
- `docs/audits/M3_REMEDIATION_ROUND_1.md` *(this report)*
- `SUMMARY.md`

---

## 5. Verification Evidence

All verification commands passed after the final code and test edit (zero failures, zero skipped tests, zero pytest warnings):

| Check Command | Observed Result |
| --- | --- |
| `uv run --no-sync ruff check services/api services/voice-worker tests` | `All checks passed!` |
| `uv run --no-sync ruff format --check services/api services/voice-worker tests` | `85 files already formatted` |
| `uv run --no-sync mypy services/api/src services/voice-worker/src` | `Success: no issues found in 65 source files` |
| `uv run --no-sync pytest -v -k "f01 or f02"` | `10 passed, 106 deselected in 1.30s` |
| `uv run --no-sync pytest -v` | `116 passed in 5.89s` (79 API + 37 voice) |
| `PYTHONPATH=services/voice-worker/src:services/api/src uv run --no-sync python -c "import medicall_voice, medicall_api; print('IMPORTS_OK')"` | `IMPORTS_OK` |

Observed new F-01 & F-02 tests (`tests/voice/test_backend_client_and_tools.py`, `tests/voice/test_pipeline_and_webrtc.py`):
- `test_f01_book_cancel_rebook_same_slot_and_second_auto_cancel` — `PASSED`
- `test_f01_duplicate_retry_and_uncertain_timeout_recovery_preserve_idempotency` — `PASSED`
- `test_f01_external_cancel_forces_fresh_rebooking_instead_of_stale_replay` — `PASSED`
- `test_f01_distinct_payloads_and_distinct_slots_never_collide` — `PASSED`
- `test_f01_concurrent_same_slot_booking_attempts_enforce_single_winner` — `PASSED`
- `test_f02_pipeline_gate_syncs_before_llm_runs_even_if_turn_stopped_delayed` — `PASSED`
- `test_f02_tool_blocks_on_in_progress_sync_barrier_and_succeeds` — `PASSED`
- `test_f02_sync_failure_propagates_and_fails_closed_when_previously_verified` — `PASSED`
- `test_f02_rapid_consecutive_turns_preserve_agent_then_caller_order` — `PASSED`
- `test_f02_session_shutdown_and_timeout_fail_closed_with_zero_leaked_tasks` — `PASSED`

---

## 6. Remaining Risks & M4 Readiness

- **F-01 & F-02:** Resolved and verified against the real FastAPI + SQLite WAL backend and Pipecat `1.17.0` frame pipeline in deterministic offline tests.
- **Residual Risks (Out of Scope for Round 1):** Other audit findings in `docs/audits/M3_INDEPENDENT_AUDIT.md` (`F-03`–`F-11`, including `.venv` `.pth` `hidden` flags `[F-05]` requiring `PYTHONPATH` for bare imports outside pytest and live external STT/LLM/TTS cloud credentials/tests) remain unaddressed here. Overall M3 remediation is not complete until the remaining findings are resolved; **do not advance to M4 solely from Round 1.**
