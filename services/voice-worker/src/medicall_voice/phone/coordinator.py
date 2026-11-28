"""Coordinator mediating phone extraction and backend verification state transitions."""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import Any

from medicall_voice.clients.backend_client import BackendApiClient, PhoneVerificationResult
from medicall_voice.errors import (
    BackendConflictError,
    BackendValidationError,
    PhoneVerificationSyncError,
    VoiceWorkerError,
)
from medicall_voice.logging_utils import mask_phone_display
from medicall_voice.phone.extractor import (
    ExtractedPhoneCandidate,
    caller_requests_number_change,
    classify_confirmation_utterance,
    contains_phone_repetition,
    extract_phone_candidates,
)

_TERMINAL_OR_UNCONFIRMED_RESET_STATES = frozenset({"AWAITING_CALLER_CONFIRMATION", "REJECTED"})


@dataclass
class PhoneGateSnapshot:
    """Thread/async-safe snapshot of session phone verification state."""

    verification_status: str = "NOT_PROVIDED"
    phone_confirmed: bool = False
    caller_phone_masked: str | None = None
    verified_phone_e164: str | None = None
    candidate_phone_e164: str | None = None
    last_partial_digits: str | None = None
    ambiguous_last_turn: bool = False
    last_message: str = ""


class PhoneVerificationCoordinator:
    """Enforces backend-authoritative phone repetition & explicit caller confirmation."""

    def __init__(
        self,
        *,
        call_id: str,
        backend_client: BackendApiClient,
        logger: logging.Logger | None = None,
    ) -> None:
        self._call_id = call_id
        self._backend = backend_client
        self._logger = logger or logging.getLogger("medicall_voice")
        self._lock = asyncio.Lock()
        self._snapshot = PhoneGateSnapshot()
        self._pending_tasks: set[asyncio.Task[Any]] = set()
        self._pending_turn_tokens: set[int] = set()
        self._abandoned_tokens: set[int] = set()
        self._interrupted_tokens: set[int] = set()
        self._pipeline_interrupted_tokens: set[int] = set()
        self._mutating_tokens: set[int] = set()
        self._unsettled_interrupted_mutations: set[int] = set()
        self._completed_tokens: set[int] = set()
        self._failed_tokens: set[int] = set()
        self._dirty_turn_seq: int = 0
        self._synced_turn_seq: int = 0
        self._next_exec_seq: int = 1
        self._min_valid_turn_token: int = 0
        self._sync_stale: bool = False
        self._sync_error: BaseException | None = None
        self._sync_waiters: list[asyncio.Future[None]] = []
        self._closed: bool = False

    @property
    def has_sync_failure(self) -> bool:
        """Return True when the most recent verification synchronization failed or is stale."""
        return self._sync_stale or self._sync_error is not None

    @property
    def sync_error(self) -> BaseException | None:
        """Return the last phone verification synchronization error, if any."""
        return self._sync_error

    def _notify_sync_waiters(self) -> None:
        waiters = self._sync_waiters
        self._sync_waiters = []
        for waiter in waiters:
            if not waiter.done():
                waiter.set_result(None)

    async def _wait_for_sync_condition(
        self,
        predicate: Callable[[], bool],
        *,
        deadline: float,
    ) -> bool:
        loop = asyncio.get_running_loop()
        while not predicate():
            remaining = deadline - loop.time()
            if remaining <= 0:
                return False
            waiter: asyncio.Future[None] = loop.create_future()
            self._sync_waiters.append(waiter)
            try:
                await asyncio.wait_for(waiter, timeout=remaining)
            except TimeoutError:
                return predicate()
            finally:
                if waiter in self._sync_waiters:
                    self._sync_waiters.remove(waiter)
        return True

    def begin_caller_turn(self) -> int:
        """Synchronously reserve a turn token before async phone-verification work starts."""
        self._dirty_turn_seq += 1
        token = self._dirty_turn_seq
        self._pending_turn_tokens.add(token)
        return token

    def mark_turn_interrupted(
        self,
        token: int,
        *,
        pipeline_interrupted: bool = True,
    ) -> None:
        """Mark an active or queued turn token as interrupted by pipeline control flow."""
        self._interrupted_tokens.add(token)
        if pipeline_interrupted:
            self._pipeline_interrupted_tokens.add(token)

    def _is_obsolete_turn(self, turn_token: int | None) -> bool:
        if turn_token is None:
            return False
        return turn_token in self._interrupted_tokens or turn_token < self._min_valid_turn_token

    def _record_mutating_token(self, turn_token: int | None) -> None:
        if turn_token is not None:
            self._mutating_tokens.add(turn_token)

    def _finish_turn_token(
        self,
        token: int,
        *,
        success: bool,
        error: BaseException | None = None,
        clear_stale: bool = False,
    ) -> None:
        self._pending_turn_tokens.discard(token)
        if token == self._next_exec_seq:
            self._next_exec_seq += 1
            while self._next_exec_seq in self._abandoned_tokens:
                self._abandoned_tokens.discard(self._next_exec_seq)
                self._next_exec_seq += 1
        elif token > self._next_exec_seq:
            self._abandoned_tokens.add(token)

        if success:
            self._completed_tokens.add(token)
            if clear_stale:
                self._failed_tokens = {t for t in self._failed_tokens if t > token}
                self._unsettled_interrupted_mutations = {
                    t for t in self._unsettled_interrupted_mutations if t > token
                }
                self._synced_turn_seq = max(self._synced_turn_seq, token)
                self._completed_tokens = {
                    t for t in self._completed_tokens if t > self._synced_turn_seq
                }
                if not self._failed_tokens:
                    self._sync_stale = False
                    self._sync_error = None
            while (self._synced_turn_seq + 1) in self._completed_tokens:
                self._synced_turn_seq += 1
                self._completed_tokens.discard(self._synced_turn_seq)
        else:
            self._failed_tokens.add(token)
            self._sync_stale = True
            if error is not None:
                self._sync_error = error

        self._notify_sync_waiters()

    def _mark_sync_failed(self, error: BaseException) -> None:
        self._sync_stale = True
        self._sync_error = error

    def _maybe_clear_sync_failure(self, transition_performed: bool) -> None:
        if transition_performed:
            self._failed_tokens.clear()
            self._unsettled_interrupted_mutations.clear()
            if not self._pending_turn_tokens and self._synced_turn_seq >= self._dirty_turn_seq:
                self._sync_stale = False
                self._sync_error = None
            elif not self._pending_turn_tokens:
                self._synced_turn_seq = max(self._synced_turn_seq, self._dirty_turn_seq)
                self._completed_tokens.clear()
                self._sync_stale = False
                self._sync_error = None

    async def _run_ordered_turn(
        self,
        token: int,
        action: Callable[[], Awaitable[tuple[PhoneGateSnapshot, bool]]],
        *,
        timeout_secs: float | None = None,
    ) -> PhoneGateSnapshot:
        loop = asyncio.get_running_loop()
        deadline = loop.time() + max(0.0, timeout_secs) if timeout_secs is not None else None
        success = False
        transition_performed = False
        failure: BaseException | None = None

        try:
            if deadline is not None:
                ready = await self._wait_for_sync_condition(
                    lambda: self._next_exec_seq == token or self._closed,
                    deadline=deadline,
                )
                if not ready:
                    raise TimeoutError("Timed out waiting for earlier phone verification turn.")
            else:
                while self._next_exec_seq != token and not self._closed:
                    waiter: asyncio.Future[None] = loop.create_future()
                    self._sync_waiters.append(waiter)
                    try:
                        await waiter
                    finally:
                        if waiter in self._sync_waiters:
                            self._sync_waiters.remove(waiter)

            if self._closed:
                raise PhoneVerificationSyncError(
                    "Call session closed while synchronizing phone verification.",
                    retryable=False,
                )

            if deadline is not None:
                remaining = deadline - loop.time()
                if remaining <= 0:
                    raise TimeoutError("Timed out before starting phone verification request.")
                snapshot, transition_performed = await asyncio.wait_for(action(), timeout=remaining)
            else:
                snapshot, transition_performed = await action()
            if self._closed:
                raise PhoneVerificationSyncError(
                    "Call session closed while synchronizing phone verification.",
                    retryable=False,
                )
            if token in self._interrupted_tokens and token in self._mutating_tokens:
                self._unsettled_interrupted_mutations.add(token)
                failure = PhoneVerificationSyncError(
                    "Caller interrupted during phone verification update; confirm again.",
                    retryable=True,
                )
                raise failure
            success = True
            return snapshot
        except asyncio.CancelledError as exc:
            if self._closed:
                failure = PhoneVerificationSyncError(
                    "Call session closed while synchronizing phone verification.",
                    retryable=False,
                )
            elif token in self._pipeline_interrupted_tokens:
                if token in self._mutating_tokens:
                    self._unsettled_interrupted_mutations.add(token)
                    failure = PhoneVerificationSyncError(
                        "Phone verification confirmation was interrupted before completion; "
                        "please confirm your number again.",
                        retryable=True,
                    )
                else:
                    # Barge-in interrupted a non-mutating turn before any backend write started.
                    success = True
                    transition_performed = False
                    failure = None
            else:
                failure = exc
            raise
        except Exception as exc:
            if token in self._mutating_tokens:
                self._unsettled_interrupted_mutations.add(token)
            failure = exc
            raise
        finally:
            self._finish_turn_token(
                token,
                success=success,
                error=failure,
                clear_stale=transition_performed,
            )

    async def _return_snapshot(self) -> PhoneGateSnapshot:
        return self.snapshot

    async def sync_caller_utterance(
        self,
        utterance: str,
        *,
        turn_token: int | None = None,
        timeout_secs: float = 5.0,
    ) -> PhoneGateSnapshot:
        """Synchronize caller utterance inline while preserving strict turn execution order."""
        token = turn_token if turn_token is not None else self.begin_caller_turn()
        if self._closed:
            err = PhoneVerificationSyncError(
                "Call session closed while synchronizing phone verification.",
                retryable=False,
            )
            self._finish_turn_token(token, success=False, error=err)
            raise err
        try:
            return await self._run_ordered_turn(
                token,
                lambda: self._handle_caller_utterance_internal(utterance, turn_token=token),
                timeout_secs=timeout_secs,
            )
        except asyncio.CancelledError:
            raise
        except PhoneVerificationSyncError:
            raise
        except Exception as exc:
            raise PhoneVerificationSyncError(
                f"Failed to synchronize phone confirmation state: {exc}",
                retryable=True,
            ) from exc

    def schedule_caller_utterance(self, utterance: str) -> asyncio.Task[PhoneGateSnapshot]:
        """Schedule caller utterance verification in background while tracking completion."""
        if self._closed:
            return asyncio.create_task(
                self._return_snapshot(),
                name=f"phone-caller-closed-{self._call_id}",
            )
        token = self.begin_caller_turn()
        task = asyncio.create_task(
            self._run_ordered_turn(
                token,
                lambda: self._handle_caller_utterance_internal(utterance, turn_token=token),
            ),
            name=f"phone-caller-sync-{self._call_id}",
        )
        return self._track_task(task)

    def schedule_agent_utterance(self, agent_text: str) -> asyncio.Task[PhoneGateSnapshot]:
        """Schedule agent repetition verification in background while tracking completion."""
        if self._closed:
            return asyncio.create_task(
                self._return_snapshot(),
                name=f"phone-agent-closed-{self._call_id}",
            )
        token = self.begin_caller_turn()
        task = asyncio.create_task(
            self._run_ordered_turn(
                token,
                lambda: self._handle_agent_utterance_internal(agent_text, turn_token=token),
            ),
            name=f"phone-agent-sync-{self._call_id}",
        )
        return self._track_task(task)

    def _track_task(self, task: asyncio.Task[PhoneGateSnapshot]) -> asyncio.Task[PhoneGateSnapshot]:
        self._pending_tasks.add(task)
        task.add_done_callback(self._on_tracked_task_done)
        return task

    def _on_tracked_task_done(self, task: asyncio.Task[PhoneGateSnapshot]) -> None:
        self._pending_tasks.discard(task)
        if not task.cancelled():
            exc = task.exception()
            if exc is not None:
                self._logger.debug(
                    "Background phone verification sync recorded error call_id=%s err=%s",
                    self._call_id,
                    exc,
                )

    async def wait_until_synced(self, *, timeout_secs: float = 5.0) -> None:
        """Await in-flight verification work and fail closed on timeout, failure, or stale state."""
        loop = asyncio.get_running_loop()
        deadline = loop.time() + max(0.0, timeout_secs)

        while True:
            pending = [task for task in self._pending_tasks if not task.done()]
            if pending:
                remaining = deadline - loop.time()
                if remaining <= 0:
                    err = TimeoutError("Timed out waiting for pending phone verification tasks.")
                    self._mark_sync_failed(err)
                    self._logger.warning(
                        "Timed out waiting for pending phone verification sync call_id=%s",
                        self._call_id,
                    )
                    raise PhoneVerificationSyncError(
                        "Timed out while verifying phone confirmation status with the system.",
                        retryable=True,
                    ) from err
                try:
                    await asyncio.wait_for(
                        asyncio.gather(*pending, return_exceptions=False),
                        timeout=remaining,
                    )
                except asyncio.CancelledError:
                    raise
                except TimeoutError as exc:
                    self._mark_sync_failed(exc)
                    self._logger.warning(
                        "Timed out waiting for pending phone verification sync call_id=%s",
                        self._call_id,
                    )
                    raise PhoneVerificationSyncError(
                        "Timed out while verifying phone confirmation status with the system.",
                        retryable=True,
                    ) from exc
                except PhoneVerificationSyncError:
                    raise
                except Exception as exc:
                    self._mark_sync_failed(exc)
                    raise PhoneVerificationSyncError(
                        f"Phone verification synchronization failed: {exc}",
                        retryable=True,
                    ) from exc
                continue

            if self._pending_turn_tokens and not self._closed:
                completed = await self._wait_for_sync_condition(
                    lambda: not self._pending_turn_tokens or self._closed,
                    deadline=deadline,
                )
                if not completed:
                    err = TimeoutError("Timed out waiting for pending turn token completion.")
                    self._mark_sync_failed(err)
                    self._logger.warning(
                        "Timed out waiting for pending phone verification turn token call_id=%s",
                        self._call_id,
                    )
                    raise PhoneVerificationSyncError(
                        "Timed out while finalizing caller phone confirmation turn.",
                        retryable=True,
                    ) from err
                continue

            break

        if (
            self._sync_stale
            or self._sync_error is not None
            or self._synced_turn_seq < self._dirty_turn_seq
        ):
            last_error = self._sync_error
            if isinstance(last_error, PhoneVerificationSyncError):
                raise last_error
            detail = f": {last_error}" if last_error is not None else ""
            raise PhoneVerificationSyncError(
                f"Phone verification state is stale or synchronization failed{detail}.",
                retryable=not self._closed,
            ) from last_error

    async def close(self) -> None:
        """Cancel or drain pending background phone-sync tasks cleanly."""
        self._closed = True
        pending = list(self._pending_tasks)
        for task in pending:
            if not task.done():
                task.cancel()
        if pending:
            await asyncio.gather(*pending, return_exceptions=True)
        self._pending_tasks.clear()
        if self._pending_turn_tokens:
            self._mark_sync_failed(
                PhoneVerificationSyncError(
                    "Call session closed while phone verification sync was pending.",
                    retryable=False,
                )
            )
            self._pending_turn_tokens.clear()
        self._notify_sync_waiters()

    @property
    def snapshot(self) -> PhoneGateSnapshot:
        return PhoneGateSnapshot(
            verification_status=self._snapshot.verification_status,
            phone_confirmed=self._snapshot.phone_confirmed,
            caller_phone_masked=self._snapshot.caller_phone_masked,
            verified_phone_e164=self._snapshot.verified_phone_e164,
            candidate_phone_e164=self._snapshot.candidate_phone_e164,
            last_partial_digits=self._snapshot.last_partial_digits,
            ambiguous_last_turn=self._snapshot.ambiguous_last_turn,
            last_message=self._snapshot.last_message,
        )

    @property
    def is_confirmed(self) -> bool:
        return self._snapshot.phone_confirmed and bool(self._snapshot.verified_phone_e164)

    @property
    def verified_phone_e164(self) -> str | None:
        return self._snapshot.verified_phone_e164 if self._snapshot.phone_confirmed else None

    @property
    def caller_phone_masked(self) -> str | None:
        return self._snapshot.caller_phone_masked

    async def handle_caller_utterance(self, utterance: str) -> PhoneGateSnapshot:
        """Process a final caller utterance through backend verification transitions."""
        try:
            snapshot, transition_performed = await self._handle_caller_utterance_internal(utterance)
            self._maybe_clear_sync_failure(transition_performed)
            return snapshot
        except Exception as exc:
            self._mark_sync_failed(exc)
            raise

    async def _handle_caller_utterance_internal(
        self,
        utterance: str,
        *,
        turn_token: int | None = None,
    ) -> tuple[PhoneGateSnapshot, bool]:
        """Process caller utterance and report whether a backend transition completed."""
        cleaned = utterance.strip()
        if not cleaned:
            return self.snapshot, False

        async with self._lock:
            if self._is_obsolete_turn(turn_token):
                return self.snapshot, False

            state = self._snapshot.verification_status
            extraction = extract_phone_candidates(cleaned)

            if extraction.ambiguous:
                self._snapshot.ambiguous_last_turn = True
                self._snapshot.last_message = (
                    "Multiple phone numbers were mentioned; ask the caller which one to use."
                )
                self._logger.info(
                    "Multiple phone candidates detected on call_id=%s; awaiting clarification",
                    self._call_id,
                )
                return self.snapshot, False

            self._snapshot.ambiguous_last_turn = False
            candidate = extraction.primary_candidate

            # Caller explicitly correcting/replacing their phone number mid-flow.
            if state == "VERIFIED":
                if candidate is not None and candidate.e164 != self._snapshot.verified_phone_e164:
                    await self._reset_and_submit(candidate, turn_token=turn_token)
                    return self.snapshot, True

                # Partial numbers in unrelated speech must not overwrite an already verified number;
                # explicit rejection ("No, wrong digits...") clears verified state immediately.
                decision = classify_confirmation_utterance(cleaned)
                if decision == "REJECT" and (
                    not extraction.partial_digit_sequences or caller_requests_number_change(cleaned)
                ):
                    await self._reset_backend(turn_token=turn_token)
                    return self.snapshot, True

                return self.snapshot, False

            if state == "AWAITING_CALLER_CONFIRMATION":
                if candidate is not None and candidate.e164 != self._snapshot.candidate_phone_e164:
                    await self._reset_and_submit(candidate, turn_token=turn_token)
                    return self.snapshot, True

                decision = classify_confirmation_utterance(cleaned)
                if decision == "CONFIRM":
                    res = await self._confirm_caller(cleaned, turn_token=turn_token)
                    if res.phone_confirmed and not self._is_obsolete_turn(turn_token):
                        self._snapshot.verified_phone_e164 = self._snapshot.candidate_phone_e164
                    return self.snapshot, True
                if decision == "REJECT":
                    await self._reject_caller(turn_token=turn_token)
                    return self.snapshot, True

                # Pass ambiguous utterances to backend state machine for consistent tracking.
                await self._confirm_caller(cleaned, turn_token=turn_token)
                return self.snapshot, True

            if state == "AWAITING_REPETITION":
                # Caller corrected/replaced their number before agent repeated it.
                if candidate is not None and candidate.e164 != self._snapshot.candidate_phone_e164:
                    await self._reset_and_submit(candidate, turn_token=turn_token)
                    return self.snapshot, True
                return self.snapshot, False

            # States NOT_PROVIDED or REJECTED -> look for complete 10-digit candidate.
            if candidate is not None:
                if state in _TERMINAL_OR_UNCONFIRMED_RESET_STATES:
                    await self._reset_backend(turn_token=turn_token)
                await self._submit_number(candidate, turn_token=turn_token)
                return self.snapshot, True

            if extraction.partial_digit_sequences and state in {"NOT_PROVIDED", "REJECTED"}:
                partial = extraction.partial_digit_sequences[-1]
                self._snapshot.last_partial_digits = mask_phone_display(partial)
                self._snapshot.last_message = (
                    "Only partial digits were heard; ask caller for full 10-digit mobile number."
                )
            return self.snapshot, False

    async def handle_agent_utterance(self, agent_text: str) -> PhoneGateSnapshot:
        """Advance AWAITING_REPETITION -> AWAITING_CALLER_CONFIRMATION once agent repeats digits."""
        try:
            snapshot, transition_performed = await self._handle_agent_utterance_internal(agent_text)
            self._maybe_clear_sync_failure(transition_performed)
            return snapshot
        except Exception as exc:
            self._mark_sync_failed(exc)
            raise

    async def _handle_agent_utterance_internal(
        self,
        agent_text: str,
        *,
        turn_token: int | None = None,
    ) -> tuple[PhoneGateSnapshot, bool]:
        """Advance AWAITING_REPETITION -> AWAITING_CALLER_CONFIRMATION and track transition."""
        cleaned = agent_text.strip()
        if not cleaned:
            return self.snapshot, False

        async with self._lock:
            if self._is_obsolete_turn(turn_token):
                return self.snapshot, False
            if self._snapshot.verification_status != "AWAITING_REPETITION":
                return self.snapshot, False
            expected = self._snapshot.candidate_phone_e164
            if not expected:
                return self.snapshot, False

            if not contains_phone_repetition(cleaned, expected):
                return self.snapshot, False

            # Keep full agent utterance intact when digits match; else normalize fallback text.
            candidate = extract_phone_candidates(cleaned).primary_candidate
            repetition_text = (
                cleaned
                if candidate and candidate.e164 == expected
                else f"Please confirm your mobile number {expected}"
            )
            self._record_mutating_token(turn_token)
            try:
                res = await self._backend.update_phone_verification(
                    self._call_id,
                    action="VERIFY_REPETITION",
                    agent_spoken_text=repetition_text,
                )
            except (BackendValidationError, BackendConflictError):
                if not self._unsettled_interrupted_mutations:
                    raise
                res = await self._recover_repetition_after_unsettled_mutation(expected)
            if not self._apply_backend_result(res, candidate_e164=expected, turn_token=turn_token):
                return self.snapshot, False
            return self.snapshot, True

    async def reset(self) -> PhoneGateSnapshot:
        """Reset verification state through backend internal contract."""
        async with self._lock:
            try:
                await self._reset_backend()
            except Exception as exc:
                self._mark_sync_failed(exc)
                raise
            if not self._pending_turn_tokens and self._synced_turn_seq >= self._dirty_turn_seq:
                self._failed_tokens.clear()
                self._unsettled_interrupted_mutations.clear()
                self._sync_stale = False
                self._sync_error = None
            return self.snapshot

    async def _reset_and_submit(
        self,
        candidate: ExtractedPhoneCandidate,
        *,
        turn_token: int | None = None,
    ) -> None:
        await self._reset_backend(turn_token=turn_token)
        await self._submit_number(candidate, turn_token=turn_token)

    async def _reset_backend(self, *, turn_token: int | None = None) -> PhoneVerificationResult:
        if self._is_obsolete_turn(turn_token):
            raise PhoneVerificationSyncError(
                "Skipped stale phone verification reset from interrupted turn.",
                retryable=True,
            )
        self._record_mutating_token(turn_token)
        self._snapshot.phone_confirmed = False
        self._snapshot.verified_phone_e164 = None
        if turn_token is not None:
            self._min_valid_turn_token = max(self._min_valid_turn_token, turn_token)
        else:
            self._dirty_turn_seq += 1
            self._min_valid_turn_token = max(self._min_valid_turn_token, self._dirty_turn_seq)
        res = await self._backend.update_phone_verification(self._call_id, action="RESET")
        self._apply_backend_result(res, candidate_e164=None, turn_token=turn_token)
        if not self._is_obsolete_turn(turn_token):
            self._snapshot.verified_phone_e164 = None
        return res

    async def _submit_number(
        self,
        candidate: ExtractedPhoneCandidate,
        *,
        turn_token: int | None = None,
    ) -> PhoneVerificationResult:
        if self._is_obsolete_turn(turn_token):
            raise PhoneVerificationSyncError(
                "Skipped stale phone number submission from interrupted turn.",
                retryable=True,
            )
        self._record_mutating_token(turn_token)
        try:
            res = await self._backend.update_phone_verification(
                self._call_id,
                action="SUBMIT_NUMBER",
                raw_phone=candidate.e164,
            )
        except (BackendValidationError, BackendConflictError):
            if not self._unsettled_interrupted_mutations:
                raise
            await self._reset_backend(turn_token=turn_token)
            res = await self._backend.update_phone_verification(
                self._call_id,
                action="SUBMIT_NUMBER",
                raw_phone=candidate.e164,
            )
        except VoiceWorkerError as exc:
            self._logger.warning(
                "SUBMIT_NUMBER failed on call_id=%s code=%s",
                self._call_id,
                exc.code.value,
            )
            raise
        if self._apply_backend_result(res, candidate_e164=candidate.e164, turn_token=turn_token):
            self._snapshot.last_partial_digits = None
        return res

    def _matches_candidate_mask(
        self,
        backend_mask: str | None,
        candidate_e164: str | None,
    ) -> bool:
        if not backend_mask or not candidate_e164:
            return False
        digits = "".join(ch for ch in candidate_e164 if ch.isdigit())
        if len(digits) < 4 or not backend_mask.endswith(digits[-4:]):
            return False
        return (
            backend_mask == self._snapshot.caller_phone_masked
            or backend_mask == mask_phone_display(candidate_e164)
        )

    async def _recover_confirm_after_unsettled_mutation(
        self,
        candidate_e164: str | None,
        original_exc: Exception,
    ) -> PhoneVerificationResult:
        summary = await self._backend.get_call(self._call_id)
        if (
            summary.phone_verification_status == "VERIFIED"
            and summary.phone_confirmed
            and self._matches_candidate_mask(summary.caller_phone_masked, candidate_e164)
        ):
            return PhoneVerificationResult(
                call_id=self._call_id,
                verification_status=summary.phone_verification_status,
                phone_confirmed=True,
                caller_phone_masked=summary.caller_phone_masked,
                ambiguous=False,
                message="Recovered confirmed phone state after interrupted transition.",
            )
        raise original_exc

    async def _recover_repetition_after_unsettled_mutation(
        self,
        expected_e164: str,
    ) -> PhoneVerificationResult:
        summary = await self._backend.get_call(self._call_id)
        if summary.phone_verification_status in {
            "AWAITING_CALLER_CONFIRMATION",
            "VERIFIED",
        } and self._matches_candidate_mask(summary.caller_phone_masked, expected_e164):
            return PhoneVerificationResult(
                call_id=self._call_id,
                verification_status=summary.phone_verification_status,
                phone_confirmed=summary.phone_confirmed,
                caller_phone_masked=summary.caller_phone_masked,
                ambiguous=False,
                message="Recovered repetition verification state after interrupted transition.",
            )
        raise PhoneVerificationSyncError(
            "Unable to reconcile phone verification state after interrupted repetition.",
            retryable=True,
        )

    async def _confirm_caller(
        self,
        caller_utterance: str,
        *,
        turn_token: int | None = None,
    ) -> PhoneVerificationResult:
        if self._is_obsolete_turn(turn_token):
            raise PhoneVerificationSyncError(
                "Skipped stale phone confirmation from interrupted turn.",
                retryable=True,
            )
        candidate_e164 = self._snapshot.candidate_phone_e164
        self._record_mutating_token(turn_token)
        try:
            res = await self._backend.update_phone_verification(
                self._call_id,
                action="CONFIRM_CALLER",
                caller_utterance=caller_utterance,
            )
        except (BackendValidationError, BackendConflictError) as exc:
            if not self._unsettled_interrupted_mutations:
                raise
            res = await self._recover_confirm_after_unsettled_mutation(candidate_e164, exc)
        self._apply_backend_result(res, candidate_e164=candidate_e164, turn_token=turn_token)
        return res

    async def _reject_caller(self, *, turn_token: int | None = None) -> PhoneVerificationResult:
        if self._is_obsolete_turn(turn_token):
            raise PhoneVerificationSyncError(
                "Skipped stale phone rejection from interrupted turn.",
                retryable=True,
            )
        self._record_mutating_token(turn_token)
        try:
            res = await self._backend.update_phone_verification(
                self._call_id,
                action="REJECT_CALLER",
            )
        except (BackendValidationError, BackendConflictError):
            if not self._unsettled_interrupted_mutations:
                raise
            # Interrupted confirmation already moved backend to VERIFIED; reset on explicit reject.
            return await self._reset_backend(turn_token=turn_token)
        if self._apply_backend_result(res, candidate_e164=None, turn_token=turn_token):
            self._snapshot.verified_phone_e164 = None
        return res

    def _apply_backend_result(
        self,
        res: PhoneVerificationResult,
        *,
        candidate_e164: str | None,
        turn_token: int | None = None,
    ) -> bool:
        if self._is_obsolete_turn(turn_token):
            self._logger.debug(
                "Ignoring obsolete phone verification result call_id=%s token=%s min_valid=%s",
                self._call_id,
                turn_token,
                self._min_valid_turn_token,
            )
            return False

        if turn_token is not None:
            self._min_valid_turn_token = max(self._min_valid_turn_token, turn_token)
        else:
            self._min_valid_turn_token = max(self._min_valid_turn_token, self._dirty_turn_seq + 1)

        self._snapshot.verification_status = res.verification_status
        self._snapshot.phone_confirmed = res.phone_confirmed
        self._snapshot.caller_phone_masked = res.caller_phone_masked
        self._snapshot.ambiguous_last_turn = res.ambiguous
        self._snapshot.last_message = res.message
        if res.verification_status in {"NOT_PROVIDED", "REJECTED"}:
            self._snapshot.candidate_phone_e164 = None
            self._snapshot.verified_phone_e164 = None
        else:
            self._snapshot.candidate_phone_e164 = candidate_e164
            if res.phone_confirmed:
                self._snapshot.verified_phone_e164 = candidate_e164
        return True
