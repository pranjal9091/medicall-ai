# MediCall AI — Independent Verification of M3 Remediation Round 1

- **Verification Date:** 2026-11-26
- **Scope:** Independent audit of Round 1 fixes for **F-01** and **F-02** claimed in `docs/audits/M3_REMEDIATION_ROUND_1.md` against actual code in `services/voice-worker/src/medicall_voice/`, `services/api/src/medicall_api/`, and `tests/voice/` (note: workspace has no `.git` repository, so history was verified directly from on-disk source, tests, `M3_INDEPENDENT_AUDIT.md`, and `M3_REMEDIATION_ROUND_1.md`).
- **Pipecat Version Verified:** `pipecat-ai==1.17.0` on Python `3.13.14` (macOS).
- **Overall Recommendation:** **Send Round 1 back for targeted F-02 follow-up remediation** (accept **F-01** as `VERIFIED FIXED`; fix 3 empirically reproduced **F-02** Pipecat/observer defects before closing Round 1). M3 remains incomplete and **M4 must not start**.

---

## 1. Executive Summary & Finding Verdicts

| Finding | Submitted Claim | Independent Verdict | Key Basis |
| --- | --- | --- | --- |
| **F-01** | FIXED | **VERIFIED FIXED** | Book->cancel->rebook, duplicate retry, timeout lookup recovery (inner `BackendTimeoutError` + outer `TimeoutError`), external cancel recovery, distinct payloads/slots, concurrent slot race, and repeat cancellations all verified against live SQLite DB state; only minor non-blocking edge cases remain. |
| **F-02** | FIXED | **PARTIALLY VERIFIED** | Inline `PhoneVerificationGateProcessor` resolves the core `LLMContextFrame` vs `on_user_turn_stopped` race and sync failures/timeouts fail closed, **but 3 real defects were reproduced**: (1) `InterruptionFrame` mid-sync locks already-verified callers into permanent `PHONE_VERIFICATION_SYNC_FAILED`; (2) `_gate_synced_turns` permanently jams after duplicate STT frames; (3) `speculation=True` frames mutate authoritative phone state. |

---

## 2. Verification & Regression Suite Evidence

Ran unmodified source and test suite directly:

| Check Command | Exact Observed Result | Notes |
| --- | --- | --- |
| `uv run --no-sync ruff check services/api services/voice-worker tests` | `All checks passed!` | 0 errors |
| `uv run --no-sync ruff format --check services/api services/voice-worker tests` | `85 files already formatted` | Clean |
| `uv run --no-sync mypy services/api/src services/voice-worker/src` | `Success: no issues found in 65 source files` | Strict typing clean |
| `uv run --no-sync pytest -v -k "f01 or f02"` | `10 passed, 106 deselected in 1.23s` | 5 `test_f01_*` + 5 `test_f02_*` |
| `uv run --no-sync pytest -v tests/api` | `79 passed in 1.54s` | M1/M2 behavior intact |
| `uv run --no-sync pytest -v` | `116 passed in 6.00s` | `79` API + `37` voice, 0 skipped, 0 failures |
| `PYTHONPATH=services/voice-worker/src:services/api/src uv run --no-sync python -c "import medicall_voice, medicall_api; print('PYTHONPATH_IMPORT_OK')"` | `PYTHONPATH_IMPORT_OK` | Clean with `PYTHONPATH` |
| `uv run --no-sync python -c "import medicall_voice"` | `ModuleNotFoundError: No module named 'medicall_voice'` | Remaining out-of-scope F-05 `.pth` `UF_HIDDEN` issue |

---

## 3. F-01 Independent Verification — **VERIFIED FIXED**

### Relevant Code Paths Inspected
- `services/voice-worker/src/medicall_voice/tools/handlers.py`: `execute_book_appointment` (`lines 210-414`), `execute_cancel_appointment` (`lines 416-602`), `_should_rebook_after_stale_replay` (`lines 692-730`), `_get_or_create_idempotency_key` (`lines 732-760`), `_clear_idempotency_key` (`lines 762-770`), `_record_booking_outcome` (`lines 772-793`), `_invalidate_booking_keys_after_cancel` (`lines 795-829`).
- Cross-checked against `services/voice-worker/src/medicall_voice/clients/backend_client.py` (`book_appointment`, `cancel_appointment`, `_resolve_uncertain_booking` `lines 341-470`) and `services/api/src/medicall_api/services/{booking_service.py,cancellation_service.py}`.

### Verified Invariants & Evidence (Tests + Independent Probes)
1. **Book -> cancel -> rebook same slot in same call:** `test_f01_book_cancel_rebook_same_slot_and_second_auto_cancel` proves `_invalidate_booking_keys_after_cancel` removes the cancelled booking key (`by appointment_id` / `same_slot`) and bumps `_mutation_epoch`. Rebooking generates a fresh `Idempotency-Key`, creates a second `CONFIRMED` appointment (`idempotent_replay=False`), flips `DoctorSlot.status` to `BOOKED`, and leaves `[CANCELLED, CONFIRMED]` rows in SQLite.
2. **Retry original logical booking operation:** Verified in `test_f01_duplicate_retry_and_uncertain_timeout_recovery_preserve_idempotency` (returns `status="BOOKED"`, `idempotent_replay=True`, same `appointment.id`, single DB row).
3. **Uncertain booking timeout recovery:**
   - Outer `TimeoutError` (`handlers.py:368-385`) after DB commit returns `UNCERTAIN_BOOKING_OUTCOME`, keeps `logical_sig`, and retry recovers cleanly (`idempotent_replay=True`, 1 DB row).
   - Independent **Probe 5** proved both `BackendApiClient._resolve_uncertain_booking` (`BackendTimeoutError` after server commit -> returns `ok=True`, `recovered_after_timeout=True`, `idempotent_replay=True`, followed by clean retry) and pre-commit `BackendTimeoutError` (`UncertainToolOutcomeError` -> preserves key -> subsequent retry books `CONFIRMED` row cleanly). Note: `_resolve_uncertain_booking` (`backend_client.py:456-458`) checks `(doctor_id, slot_id, CONFIRMED)` scoped to `caller_phone` and `call_session_id`, so it cannot misidentify another caller's appointment.
4. **Repeat identical arguments as genuinely new intent / external cancel:** When cancelled via REST (`POST /api/v1/tools/cancel-appointment` bypassing the worker), `_should_rebook_after_stale_replay` queries `lookup_appointments(..., include_past=True)` and detects the appointment is absent from active `CONFIRMED` bookings (`handlers.py:725-730`). Verified in both `test_f01_external_cancel_forces_fresh_rebooking_instead_of_stale_replay` (slot still free -> creates new `CONFIRMED` row with `idempotent_replay=False`) and independent **Probe 8** (slot claimed by another caller after external cancel -> victim's retry fails accurately with `SLOT_ALREADY_BOOKED` rather than replaying stale `BOOKED`). Without prior cancellation, backend constraints (`uq_active_appointment_per_slot` + `DuplicateBookingError`) make duplicate active bookings on the same slot impossible, so retry safely replays the confirmed booking.
5. **Different slots and payloads:** `logical_sig` includes trimmed `(patient_name, reason_for_visit)` (`handlers.py:279-288`), matching `BookingService` canonical hashing (`booking_service.py:88-95`). Independent **Probe 7** verified cancelling `slot1` leaves `slot2`'s cached `"book"` key intact. `test_f01_distinct_payloads_and_distinct_slots_never_collide` proves distinct payloads on the same slot (after cancel) and distinct doctors/slots never return `409 IDEMPOTENCY_CONFLICT`.
6. **Repeat cancellation:** Independent **Probe 4** verified explicit-ID repeat cancellation returns `('CANCELLED', False)` then `('CANCELLED', True)` (`idempotent_replay=True`), while empty-selector auto-cancel (`("cancel", verified_e164, "", "")`) clears on `CANCELLED` (`handlers.py:518-520`) and on subsequent `BOOKED` (`handlers.py:789-793`), so immediate empty-selector retry without a new booking accurately returns `APPOINTMENT_NOT_FOUND` rather than replaying an old cancellation, and cancelling a newly rebooked appointment works cleanly.
7. **Overlapping booking attempts:** Verified concurrent different-caller race (`1` `BOOKED`, `1` `SLOT_ALREADY_BOOKED`, `1` DB row) and overlapping identical same-executor retry (`1` DB row).

### Remaining Minor Edge Cases / Risks (F-01)
- **External cancel + transient lookup failure (`handlers.py:718-724`, observed in Probe 9):** If an appointment was externally cancelled *and* `lookup_appointments` simultaneously raises an exception, `_should_rebook_after_stale_replay` logs a warning and returns `False`, allowing the stale replayed `BOOKED` payload through.
- **Same-slot overlapping concurrent `IN_FLIGHT` booking during cancel (`handlers.py:815-829`):** `_invalidate_booking_keys_after_cancel` matches `same_slot` unconditionally across any `patient_name` on `(doctor_id, slot_id, verified_e164)`. If an overlapping new booking with a different `patient_name` for that exact slot were already `IN_FLIGHT` before cancel committed, its key would be removed and `_mutation_epoch` bumped before `_record_booking_outcome` runs.
- **Cancel error cleanup asymmetry (`handlers.py:579`):** Error path calls `_clear_idempotency_key(logical_sig)` without `key=idempotency_key` (unlike booking error cleanup at `handlers.py:391`).

---

## 4. F-02 Independent Verification — **PARTIALLY VERIFIED**

### Relevant Code Paths Inspected
- `services/voice-worker/src/medicall_voice/pipeline/phone_gate.py` (`PhoneVerificationGateProcessor`)
- `services/voice-worker/src/medicall_voice/pipeline/builder.py` (`lines 222-283`)
- `services/voice-worker/src/medicall_voice/pipeline/observers.py` (`mark_phone_turn_synced_by_gate`, `_consume_gate_synced_turn`, `mark_user_turn_stopped`, `on_push_frame` `lines 191-378`)
- `services/voice-worker/src/medicall_voice/phone/coordinator.py` (`begin_caller_turn`, `_finish_turn_token`, `_run_ordered_turn`, `sync_caller_utterance`, `schedule_*`, `wait_until_synced`, `close`, `lines 65-436`)
- `services/voice-worker/src/medicall_voice/tools/handlers.py` (`_await_phone_sync_or_error`, `lines 230-238, 435-443, 661-690`)
- `services/voice-worker/src/medicall_voice/errors.py` (`VoiceWorkerErrorCode.PHONE_VERIFICATION_SYNC_FAILED`, `PhoneVerificationSyncError`)
- Verified against installed `pipecat==1.17.0` (`LLMUserAggregator._push_aggregation`, `_run_speculative_inference`, `FrameProcessor._start_interruption`).

### What Works & Passed Verification
1. **Inline barrier ordering before Gemini:** `builder.py:271-283` wires `PhoneVerificationGateProcessor` strictly between `user_aggregator` and `llm`. Both `test_f02_pipeline_gate_syncs_before_llm_runs_even_if_turn_stopped_delayed` and independent **Probe 3** (running full `build_voice_pipeline` with `SileroVADAnalyzer` and `LocalSmartTurnAnalyzerV3`) confirmed `LLMContextUserTurnFrame` triggers `sync_caller_utterance` before `LLMContextFrame` reaches `llm`.
2. **Tool gating & fail-closed behavior:** `_await_phone_sync_or_error` blocks on in-flight tasks/tokens and checks `has_sync_failure` before booking/cancelling validation. Verified via `test_f02_*` deterministic `asyncio.Event` barrier tests that backend `500` errors, timeouts, closed coordinators, and non-phone follow-up turns after an unresolved error (`_maybe_clear_sync_failure`) all fail closed with `PHONE_VERIFICATION_SYNC_FAILED` instead of falling back to stale `VERIFIED` state.
3. **FIFO rapid turns & shutdown cleanup:** `_run_ordered_turn` enforces strict monotonic token ordering (`agent -> caller`) without circular waits, and `close()` cancels pending tasks cleanly with zero unretrieved exceptions or leaked tasks.

### Defects Found During Independent Verification (Why `PARTIALLY VERIFIED`)

1. **[F-02 Defect 1 — HIGH] `InterruptionFrame` mid-sync permanently locks already-verified callers out of booking/cancelling (`PROBE 2`):**
   - **Code Path:** `builder.py:223` (`VADUserTurnStartStrategy(enable_interruptions=True)`); Pipecat `FrameProcessor._start_interruption`; `phone_gate.py:66-73`; `coordinator.py:148-155, 203-215, 369-381`.
   - **Mechanism:** In Pipecat `1.17.0`, `InterruptionFrame` triggers `FrameProcessor._start_interruption()`, which calls `await self.__cancel_process_task()` whenever `current.interruptible` is `True` (default on `LLMContextUserTurnFrame`). When VAD interrupts while `PhoneVerificationGateProcessor._sync_turn` is awaiting `sync_caller_utterance(...)`, `_run_ordered_turn` catches `CancelledError`, marks `_sync_stale = True` and `_sync_error = CancelledError()`, and `_maybe_clear_sync_failure(transition_performed=False)` never clears `_sync_stale` on ordinary non-phone turns.
   - **Empirical Reproduction (`PROBE 2`):** On an already `VERIFIED` caller (`+919876543210`), pushing `InterruptionFrame` mid-`_sync_turn` for `"Check Dr. Sharma slots"` produced `has_sync_failure=True`, `sync_error=CancelledError()`. Even after a subsequent normal turn (`"Book 10:30 please"`), `execute_book_appointment` permanently failed with `{'ok': False, 'error_code': 'PHONE_VERIFICATION_SYNC_FAILED', 'message': 'Phone verification state is stale or synchronization failed: .'}`.

2. **[F-02 Defect 2 — MEDIUM] `_gate_synced_turns` permanently jams after duplicate STT `TranscriptionFrame`s (`PROBE 1`):**
   - **Code Path:** `observers.py:108, 191-262, 371-372`.
   - **Mechanism:** When STT emits consecutive identical final `TranscriptionFrame`s (`_stt_duplicate_detected=True`), `LLMUserAggregator` still sends doubled text (`"X X"`) in `LLMContextUserTurnFrame`, so `phone_gate` appends `"X X"` to `_gate_synced_turns`, whereas `mark_user_turn_stopped` collapses `cleaned = "X"`. `_consume_gate_synced_turn("X")` inspects index `0` (`"X X"`), fails both equality and prefix checks (`break`), leaves `"X X"` stuck at index `0`, and re-schedules `"X"`. Every subsequent turn in that call appends to the tail and fails matching at index `0`, causing double synchronization for the rest of the call. (`test_pipecat_pipeline_turn_barge_in_dedupe_and_metrics_with_real_api` only checked transcript dedupe count, not `_gate_synced_turns` or backend phone sync call count.)
   - **Empirical Reproduction (`PROBE 1a` & `PROBE 1b`):** Turn 1 duplicate STT `"my number is 9876543210"` followed by Turn 2 `"Yes, that is correct"` left `_gate_synced_turns = ['my number is 9876543210 my number is 9876543210', 'Yes, that is correct']` and triggered duplicate `schedule_caller_utterance("Yes, that is correct")` in `mark_user_turn_stopped`. (Note also `flush_pending_turns` at `observers.py:288` calls `schedule_caller_utterance` without consulting `_consume_gate_synced_turn`.)

3. **[F-02 Defect 3 — MEDIUM / LATENT] `PhoneVerificationGateProcessor` mutates phone state on `speculation=True` frames (`PROBE 6`):**
   - **Code Path:** `phone_gate.py:50-56`; Pipecat `LLMUserAggregator._run_speculative_inference`.
   - **Mechanism:** Pipecat `1.17.0` broadcasts `LLMContextUserTurnFrame(..., speculation=True)` and `LLMContextFrame(..., speculation=True)` for provisional inferences while the user turn is still open. `PhoneVerificationGateProcessor.process_frame` does not inspect `frame.speculation`.
   - **Empirical Reproduction (`PROBE 6`):** Sending `LLMContextUserTurnFrame(text="No, wait", timestamp="s1", speculation=True)` to `PhoneVerificationGateProcessor` mutated live coordinator/backend state from `AWAITING_CALLER_CONFIRMATION` to `REJECTED` and appended `"No, wait"` to `observer._gate_synced_turns` before any real turn end. (Currently latent because `builder.py:225` uses `TurnAnalyzerUserTurnStopStrategy` without a speculative stop strategy, though still an incompatibility with Pipecat `1.17.0` frame semantics.)

---

## 5. Recommendation

- **Accept F-01 (`VERIFIED FIXED`).**
- **Send Round 1 back for targeted F-02 follow-up remediation** before closing F-02 or starting Round 2 / M4:
  1. Prevent mid-turn VAD `InterruptionFrame` cancellation of already-received `LLMContextUserTurnFrame` verification sync (or avoid poisoning `_sync_stale` permanently on benign non-phone interruption cancellation), and safely shield/preserve turn sync state so an already-verified caller is not locked out.
  2. Fix `_consume_gate_synced_turn` / duplicate STT coordination so collapsed `TranscriptionFrame` duplicates consume/reconcile cleanly without permanently jamming `_gate_synced_turns` at index `0`.
  3. Ignore `speculation=True` frames in `PhoneVerificationGateProcessor` (`LLMContextUserTurnFrame` / `LLMContextFrame`) so provisional frames never mutate backend verification state or pollute `_gate_synced_turns`.
- Remaining open M3 audit items (`F-03`–`F-11`, including `.venv` `.pth` `UF_HIDDEN` `[F-05]` and WebRTC ICE/RTP `[F-06]`) and live cloud provider verification remain **unaddressed and blocking** for M4.
