"""Call session lifecycle, transcript ingestion, tool tracking, and phone gate service."""

from __future__ import annotations

import json
from datetime import datetime
from typing import Any

from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from medicall_api.config import Settings
from medicall_api.db.base import new_uuid, utc_now
from medicall_api.db.models import (
    AgentState,
    CallSession,
    CallSessionStatus,
    CallTranscriptTurn,
    PhoneVerificationState,
    ToolExecutionLog,
    ToolExecutionStatus,
)
from medicall_api.db.session import run_in_write_transaction
from medicall_api.errors import (
    CallSessionNotFoundError,
    InvalidRequestError,
    InvalidStateTransitionError,
)
from medicall_api.logging_utils import configure_logging, mask_phone_in_text
from medicall_api.repositories.call_repo import CallSessionRepository
from medicall_api.repositories.idempotency_repo import IdempotencyRepository
from medicall_api.schemas import (
    CallCreateRequest,
    CallDetailResponse,
    CallListResponse,
    CallStatusUpdateRequest,
    CallSummaryDTO,
    InternalCallEventRequest,
    InternalEventIngestResponse,
    InternalEventType,
    PaginationMeta,
    PhoneVerificationAction,
    PhoneVerificationUpdateRequest,
    PhoneVerificationUpdateResponse,
    RealtimeEventEnvelope,
    RealtimeEventType,
    ToolExecutionDTO,
    ToolExecutionIngestRequest,
    TranscriptIngestRequest,
    TranscriptIngestResponse,
)
from medicall_api.services.event_hub import DomainEventPublisher, sanitize_event_payload
from medicall_api.services.mappers import (
    call_to_summary_dto,
    tool_log_to_dto,
    transcript_to_dto,
)
from medicall_api.services.phone_service import (
    NormalizedPhone,
    PhoneVerificationStateMachine,
    normalize_indian_phone,
)

_TERMINAL_CALL_STATUSES: frozenset[CallSessionStatus] = frozenset(
    {
        CallSessionStatus.COMPLETED,
        CallSessionStatus.FAILED,
        CallSessionStatus.DISCONNECTED,
        CallSessionStatus.TIMED_OUT,
    }
)

_ALLOWED_CALL_TRANSITIONS: dict[CallSessionStatus, frozenset[CallSessionStatus]] = {
    CallSessionStatus.INITIALIZING: frozenset(
        {
            CallSessionStatus.CONNECTING,
            CallSessionStatus.ACTIVE,
            CallSessionStatus.FAILED,
            CallSessionStatus.DISCONNECTED,
        }
    ),
    CallSessionStatus.CONNECTING: frozenset(
        {
            CallSessionStatus.ACTIVE,
            CallSessionStatus.ENDING,
            CallSessionStatus.FAILED,
            CallSessionStatus.DISCONNECTED,
            CallSessionStatus.TIMED_OUT,
        }
    ),
    CallSessionStatus.ACTIVE: frozenset(
        {
            CallSessionStatus.ENDING,
            CallSessionStatus.COMPLETED,
            CallSessionStatus.FAILED,
            CallSessionStatus.DISCONNECTED,
            CallSessionStatus.TIMED_OUT,
        }
    ),
    CallSessionStatus.ENDING: frozenset(
        {
            CallSessionStatus.COMPLETED,
            CallSessionStatus.FAILED,
            CallSessionStatus.DISCONNECTED,
            CallSessionStatus.TIMED_OUT,
        }
    ),
    CallSessionStatus.COMPLETED: frozenset(),
    CallSessionStatus.FAILED: frozenset(),
    CallSessionStatus.DISCONNECTED: frozenset(),
    CallSessionStatus.TIMED_OUT: frozenset(),
}


class CallSessionService:
    """Manages call session lifecycle, internal event ingestion, and post-commit broadcasts."""

    def __init__(
        self,
        session_factory: async_sessionmaker[AsyncSession],
        settings: Settings,
        *,
        event_publisher: DomainEventPublisher | None = None,
    ) -> None:
        self._session_factory = session_factory
        self._settings = settings
        self._event_publisher = event_publisher
        self._logger = configure_logging(settings.log_level)

    async def create_call(self, req: CallCreateRequest) -> CallSummaryDTO:
        """Create an isolated call session and publish CALL_STARTED after commit."""
        now = utc_now()

        async def _tx(session: AsyncSession) -> CallSummaryDTO:
            repo = CallSessionRepository(session)
            if req.pc_id:
                existing = await repo.get_by_pc_id(req.pc_id)
                if existing is not None:
                    raise InvalidStateTransitionError(
                        "A call session with this pc_id already exists.",
                        details={"pc_id": req.pc_id},
                    )
            cs = CallSession(
                id=new_uuid(),
                pc_id=req.pc_id,
                status=req.initial_status.value,
                agent_state=AgentState.IDLE.value,
                phone_verification_status=PhoneVerificationState.NOT_PROVIDED.value,
                phone_confirmed=False,
                started_at=now,
                created_at=now,
                updated_at=now,
            )
            session.add(cs)
            await session.flush()
            return call_to_summary_dto(cs)

        dto = await run_in_write_transaction(
            self._session_factory,
            _tx,
            max_retries=self._settings.sqlite_lock_retries,
        )
        await self._publish(
            RealtimeEventEnvelope(
                event_type=RealtimeEventType.CALL_STARTED,
                timestamp=utc_now(),
                call_id=dto.id,
                data={
                    "call_id": dto.id,
                    "pc_id": dto.pc_id,
                    "status": dto.status.value,
                    "started_at": dto.started_at.isoformat(),
                },
            )
        )
        return dto

    async def list_calls(
        self,
        *,
        status: CallSessionStatus | None = None,
        limit: int = 20,
        offset: int = 0,
    ) -> CallListResponse:
        async with self._session_factory() as session:
            items, total = await CallSessionRepository(session).list_filtered(
                status=status,
                limit=limit,
                offset=offset,
            )
            return CallListResponse(
                items=[call_to_summary_dto(c) for c in items],
                pagination=PaginationMeta(total=total, limit=limit, offset=offset),
            )

    async def get_call_detail(self, call_id: str) -> CallDetailResponse:
        async with self._session_factory() as session:
            repo = CallSessionRepository(session)
            cs = await repo.get_by_id(call_id)
            if cs is None:
                raise CallSessionNotFoundError(
                    "Call session not found.",
                    details={"call_id": call_id},
                )
            turns = await repo.list_transcript_turns(call_id)
            tool_logs, _ = await repo.list_tool_executions(
                call_id=call_id, sort_order="asc", limit=200, offset=0
            )
            summary = call_to_summary_dto(cs)
            return CallDetailResponse(
                **summary.model_dump(),
                transcript_turns=[transcript_to_dto(t) for t in turns],
                tool_executions=[tool_log_to_dto(tl) for tl in tool_logs],
            )

    async def transition_call_status(
        self,
        call_id: str,
        req: CallStatusUpdateRequest,
    ) -> CallSummaryDTO:
        """Transition call status along valid edges and broadcast post-commit events."""
        now = utc_now()

        async def _tx(session: AsyncSession) -> tuple[CallSummaryDTO, CallSessionStatus]:
            repo = CallSessionRepository(session)
            cs = await repo.get_by_id(call_id)
            if cs is None:
                raise CallSessionNotFoundError(
                    "Call session not found.", details={"call_id": call_id}
                )
            prev = CallSessionStatus(cs.status)
            self._apply_status_transition(
                cs,
                target_status=req.status,
                now=now,
                disconnect_reason=req.disconnect_reason,
                summary_text=req.summary_text,
            )
            await session.flush()
            return call_to_summary_dto(cs), prev

        dto, previous_status = await run_in_write_transaction(
            self._session_factory,
            _tx,
            max_retries=self._settings.sqlite_lock_retries,
        )
        await self._emit_status_events(dto, previous_status=previous_status)
        return dto

    async def ingest_transcript(
        self,
        call_id: str,
        req: TranscriptIngestRequest,
    ) -> TranscriptIngestResponse:
        """Upsert interim transcript or finalize turn cleanly without duplicate final rows."""
        now = req.timestamp_utc or utc_now()

        async def _tx(session: AsyncSession) -> tuple[TranscriptIngestResponse, bool]:
            repo = CallSessionRepository(session)
            cs = await repo.get_by_id(call_id)
            if cs is None:
                raise CallSessionNotFoundError(
                    "Call session not found.", details={"call_id": call_id}
                )

            existing = await repo.get_transcript_turn_by_index(call_id, req.turn_index)
            cleaned_text = mask_phone_in_text(req.text.strip())

            if existing is None:
                turn = CallTranscriptTurn(
                    id=new_uuid(),
                    call_session_id=call_id,
                    turn_index=req.turn_index,
                    speaker=req.speaker.value,
                    text=cleaned_text,
                    is_final=req.is_final,
                    was_interrupted=req.was_interrupted,
                    stt_latency_ms=req.stt_latency_ms,
                    llm_ttfb_ms=req.llm_ttfb_ms,
                    tts_ttfb_ms=req.tts_ttfb_ms,
                    created_at=now,
                    updated_at=now,
                )
                session.add(turn)
                if req.is_final:
                    cs.total_turn_count += 1
                    if req.was_interrupted:
                        cs.interruption_count += 1
                cs.updated_at = now
                await session.flush()
                return TranscriptIngestResponse(
                    deduplicated=False,
                    turn=transcript_to_dto(turn),
                ), True

            if existing.is_final:
                if (
                    existing.speaker == req.speaker.value
                    and existing.text == cleaned_text
                    and req.is_final
                ):
                    return TranscriptIngestResponse(
                        deduplicated=True,
                        turn=transcript_to_dto(existing),
                    ), False
                raise InvalidStateTransitionError(
                    "Cannot overwrite an already finalized transcript turn with conflicting data.",
                    details={"call_id": call_id, "turn_index": req.turn_index},
                )

            # Promote/update existing interim record in place (prevents unbounded interim rows).
            existing.speaker = req.speaker.value
            existing.text = cleaned_text
            existing.is_final = req.is_final
            existing.was_interrupted = req.was_interrupted
            existing.stt_latency_ms = req.stt_latency_ms
            existing.llm_ttfb_ms = req.llm_ttfb_ms
            existing.tts_ttfb_ms = req.tts_ttfb_ms
            existing.updated_at = now
            if req.is_final:
                cs.total_turn_count += 1
                if req.was_interrupted:
                    cs.interruption_count += 1
            cs.updated_at = now
            await session.flush()
            return TranscriptIngestResponse(
                deduplicated=False,
                turn=transcript_to_dto(existing),
            ), True

        res, should_broadcast = await run_in_write_transaction(
            self._session_factory,
            _tx,
            max_retries=self._settings.sqlite_lock_retries,
        )
        if should_broadcast:
            await self._publish(
                RealtimeEventEnvelope(
                    event_type=RealtimeEventType.TRANSCRIPT_UPDATED,
                    timestamp=utc_now(),
                    call_id=call_id,
                    data={
                        "turn_id": res.turn.id,
                        "turn_index": res.turn.turn_index,
                        "speaker": res.turn.speaker.value,
                        "text": res.turn.text,
                        "is_final": res.turn.is_final,
                        "was_interrupted": res.turn.was_interrupted,
                    },
                )
            )
        return res

    async def ingest_tool_execution(
        self,
        call_id: str,
        req: ToolExecutionIngestRequest,
    ) -> ToolExecutionDTO:
        """Persist sanitized tool execution lifecycle and broadcast post-commit event."""
        now = utc_now()
        started_at = req.started_at_utc or now
        completed_at = req.completed_at_utc
        if req.status != ToolExecutionStatus.STARTED and completed_at is None:
            completed_at = now

        duration_ms = req.duration_ms
        if duration_ms is None and completed_at is not None:
            duration_ms = max(0.0, (completed_at - started_at).total_seconds() * 1000.0)

        safe_in = sanitize_event_payload(req.input_summary)
        safe_out = sanitize_event_payload(req.result_summary)

        async def _tx(session: AsyncSession) -> ToolExecutionDTO:
            repo = CallSessionRepository(session)
            cs = await repo.get_by_id(call_id)
            if cs is None:
                raise CallSessionNotFoundError(
                    "Call session not found.", details={"call_id": call_id}
                )

            existing = await repo.get_tool_execution(call_id, req.tool_call_id)
            if existing is None:
                log = ToolExecutionLog(
                    id=new_uuid(),
                    call_session_id=call_id,
                    tool_call_id=req.tool_call_id,
                    tool_name=req.tool_name,
                    idempotency_key=req.idempotency_key,
                    request_payload_json=json.dumps(safe_in, sort_keys=True),
                    response_payload_json=json.dumps(safe_out, sort_keys=True),
                    status=req.status.value,
                    error_code=req.error_code,
                    started_at=started_at,
                    completed_at=completed_at,
                    duration_ms=duration_ms,
                    created_at=now,
                    updated_at=now,
                )
                session.add(log)
                await session.flush()
                return tool_log_to_dto(log)

            existing_status = ToolExecutionStatus(existing.status)
            if (
                existing_status != ToolExecutionStatus.STARTED
                and req.status == ToolExecutionStatus.STARTED
            ):
                raise InvalidStateTransitionError(
                    "Cannot revert a completed or failed tool execution back to STARTED.",
                    details={"tool_call_id": req.tool_call_id},
                )

            existing.tool_name = req.tool_name
            if req.idempotency_key is not None:
                existing.idempotency_key = req.idempotency_key
            if safe_in:
                existing.request_payload_json = json.dumps(safe_in, sort_keys=True)
            if safe_out:
                existing.response_payload_json = json.dumps(safe_out, sort_keys=True)
            existing.status = req.status.value
            existing.error_code = req.error_code
            existing.completed_at = completed_at or existing.completed_at
            existing.duration_ms = duration_ms if duration_ms is not None else existing.duration_ms
            existing.updated_at = now
            await session.flush()
            return tool_log_to_dto(existing)

        dto = await run_in_write_transaction(
            self._session_factory,
            _tx,
            max_retries=self._settings.sqlite_lock_retries,
        )
        event_type = (
            RealtimeEventType.TOOL_EXECUTION_STARTED
            if dto.status == ToolExecutionStatus.STARTED
            else (
                RealtimeEventType.TOOL_EXECUTION_COMPLETED
                if dto.status == ToolExecutionStatus.SUCCEEDED
                else RealtimeEventType.TOOL_EXECUTION_FAILED
            )
        )
        await self._publish(
            RealtimeEventEnvelope(
                event_type=event_type,
                timestamp=utc_now(),
                call_id=call_id,
                data={
                    "execution_id": dto.id,
                    "tool_call_id": dto.tool_call_id,
                    "tool_name": dto.tool_name,
                    "status": dto.status.value,
                    "error_code": dto.error_code,
                    "duration_ms": dto.duration_ms,
                    "request_summary": dto.request_summary,
                    "response_summary": dto.response_summary,
                },
            )
        )
        return dto

    async def update_phone_verification(
        self,
        call_id: str,
        req: PhoneVerificationUpdateRequest,
    ) -> PhoneVerificationUpdateResponse:
        """Drive CallSession phone verification strictly through M1 deterministic state machine."""
        now = utc_now()

        async def _tx(session: AsyncSession) -> PhoneVerificationUpdateResponse:
            repo = CallSessionRepository(session)
            cs = await repo.get_by_id(call_id)
            if cs is None:
                raise CallSessionNotFoundError(
                    "Call session not found.", details={"call_id": call_id}
                )

            sm = self._hydrate_phone_state_machine(cs)
            ambiguous = False
            message = ""

            if req.action == PhoneVerificationAction.SUBMIT_NUMBER:
                snap = sm.submit_spoken_number(req.raw_phone or "")
                message = snap.message
            elif req.action == PhoneVerificationAction.VERIFY_REPETITION:
                snap = sm.verify_agent_repetition(req.agent_spoken_text or "")
                message = snap.message
            elif req.action == PhoneVerificationAction.CONFIRM_CALLER:
                outcome = sm.process_caller_response(req.caller_utterance or "")
                ambiguous = outcome.ambiguous
                message = outcome.reason
            elif req.action == PhoneVerificationAction.REJECT_CALLER:
                if sm.state != PhoneVerificationState.AWAITING_CALLER_CONFIRMATION:
                    raise InvalidStateTransitionError(
                        f"Cannot reject caller phone from state '{sm.state}'."
                    )
                outcome = sm.process_caller_response("no")
                message = outcome.reason
            elif req.action == PhoneVerificationAction.RESET:
                snap = sm.reset()
                message = snap.message

            cs.phone_verification_status = sm.state.value
            cs.caller_phone_e164 = (
                sm.verified_phone.e164
                if sm.verified_phone
                else (sm.candidate_phone.e164 if sm.candidate_phone else None)
            )
            cs.caller_phone_masked = (
                sm.verified_phone.masked
                if sm.verified_phone
                else (sm.candidate_phone.masked if sm.candidate_phone else None)
            )
            cs.phone_confirmed = sm.is_verified
            cs.phone_confirmed_at = now if sm.is_verified else None
            cs.updated_at = now
            await session.flush()

            return PhoneVerificationUpdateResponse(
                call_id=cs.id,
                verification_status=sm.state,
                phone_confirmed=cs.phone_confirmed,
                caller_phone_masked=cs.caller_phone_masked,
                ambiguous=ambiguous,
                message=message,
            )

        res = await run_in_write_transaction(
            self._session_factory,
            _tx,
            max_retries=self._settings.sqlite_lock_retries,
        )
        await self._publish(
            RealtimeEventEnvelope(
                event_type=RealtimeEventType.PHONE_VERIFICATION_UPDATED,
                timestamp=utc_now(),
                call_id=call_id,
                data={
                    "verification_status": res.verification_status.value,
                    "phone_confirmed": res.phone_confirmed,
                    "caller_phone_masked": res.caller_phone_masked,
                    "ambiguous": res.ambiguous,
                },
            )
        )
        return res

    async def ingest_internal_event(
        self,
        call_id: str,
        req: InternalCallEventRequest,
    ) -> InternalEventIngestResponse:
        """Validate and process typed internal worker events with optional event_id dedupe."""
        now = req.timestamp_utc or utc_now()

        if req.event_id:
            # Check idempotency across retries before applying event side effects.
            async def _check_dedupe(session: AsyncSession) -> bool:
                idem = IdempotencyRepository(session)
                replay = await idem.check_and_get(
                    idempotency_key=f"internal-evt:{call_id}:{req.event_id}",
                    operation="internal_event",
                    payload={
                        "call_id": call_id,
                        "event_type": req.event_type.value,
                        "payload": req.payload,
                    },
                    now_utc=now,
                )
                return replay is not None

            async with self._session_factory() as session:
                if await _check_dedupe(session):
                    return InternalEventIngestResponse(
                        accepted=True,
                        deduplicated=True,
                        call_id=call_id,
                        event_type=req.event_type,
                    )

        post_commit_events: list[RealtimeEventEnvelope] = []

        if req.event_type == InternalEventType.TRANSCRIPT_UPDATED:
            t_req = TranscriptIngestRequest.model_validate(req.payload)
            t_res = await self.ingest_transcript(call_id, t_req)
            await self._record_event_id_if_needed(call_id, req, now)
            return InternalEventIngestResponse(
                accepted=True,
                deduplicated=t_res.deduplicated,
                call_id=call_id,
                event_type=req.event_type,
            )

        if req.event_type in {
            InternalEventType.TOOL_STARTED,
            InternalEventType.TOOL_COMPLETED,
            InternalEventType.TOOL_FAILED,
        }:
            tool_payload = dict(req.payload)
            if "status" not in tool_payload:
                tool_payload["status"] = (
                    ToolExecutionStatus.STARTED.value
                    if req.event_type == InternalEventType.TOOL_STARTED
                    else (
                        ToolExecutionStatus.SUCCEEDED.value
                        if req.event_type == InternalEventType.TOOL_COMPLETED
                        else ToolExecutionStatus.FAILED.value
                    )
                )
            tool_req = ToolExecutionIngestRequest.model_validate(tool_payload)
            await self.ingest_tool_execution(call_id, tool_req)
            await self._record_event_id_if_needed(call_id, req, now)
            return InternalEventIngestResponse(
                accepted=True,
                deduplicated=False,
                call_id=call_id,
                event_type=req.event_type,
            )

        if req.event_type == InternalEventType.PHONE_VERIFICATION_UPDATED:
            pv_req = PhoneVerificationUpdateRequest.model_validate(req.payload)
            await self.update_phone_verification(call_id, pv_req)
            await self._record_event_id_if_needed(call_id, req, now)
            return InternalEventIngestResponse(
                accepted=True,
                deduplicated=False,
                call_id=call_id,
                event_type=req.event_type,
            )

        async def _tx(session: AsyncSession) -> list[RealtimeEventEnvelope]:
            repo = CallSessionRepository(session)
            cs = await repo.get_by_id(call_id)
            if cs is None:
                raise CallSessionNotFoundError(
                    "Call session not found.", details={"call_id": call_id}
                )

            idem_repo = IdempotencyRepository(session)
            if req.event_id:
                replay = await idem_repo.check_and_get(
                    idempotency_key=f"internal-evt:{call_id}:{req.event_id}",
                    operation="internal_event",
                    payload={
                        "call_id": call_id,
                        "event_type": req.event_type.value,
                        "payload": req.payload,
                    },
                    now_utc=now,
                )
                if replay is not None:
                    return []

            events: list[RealtimeEventEnvelope] = []
            if req.event_type == InternalEventType.AGENT_STATE_CHANGED:
                raw_state = req.payload.get("agent_state")
                try:
                    new_agent_state = AgentState(str(raw_state))
                except ValueError as exc:
                    raise InvalidRequestError(
                        "Invalid agent_state value in AGENT_STATE_CHANGED payload."
                    ) from exc
                prev_agent_state = cs.agent_state
                cs.agent_state = new_agent_state.value
                cs.updated_at = now
                events.append(
                    RealtimeEventEnvelope(
                        event_type=RealtimeEventType.AGENT_STATE_CHANGED,
                        timestamp=now,
                        call_id=call_id,
                        data={
                            "previous_state": prev_agent_state,
                            "current_state": new_agent_state.value,
                        },
                    )
                )
            elif req.event_type in {
                InternalEventType.CALL_STATE_CHANGED,
                InternalEventType.CALL_COMPLETED,
                InternalEventType.CALL_FAILED,
            }:
                target_raw = req.payload.get("status")
                if req.event_type == InternalEventType.CALL_COMPLETED:
                    target_raw = CallSessionStatus.COMPLETED.value
                elif req.event_type == InternalEventType.CALL_FAILED:
                    target_raw = CallSessionStatus.FAILED.value
                try:
                    target_status = CallSessionStatus(str(target_raw))
                except ValueError as exc:
                    raise InvalidRequestError("Invalid target call status.") from exc
                prev_status = CallSessionStatus(cs.status)
                self._apply_status_transition(
                    cs,
                    target_status=target_status,
                    now=now,
                    disconnect_reason=self._optional_str(req.payload.get("disconnect_reason")),
                    summary_text=self._optional_str(req.payload.get("summary_text")),
                )
                self._apply_latency_metrics(cs, req.payload)
                dto = call_to_summary_dto(cs)
                events.extend(self._build_status_envelopes(dto, prev_status))

            await session.flush()
            if req.event_id:
                await idem_repo.save_result(
                    idempotency_key=f"internal-evt:{call_id}:{req.event_id}",
                    operation="internal_event",
                    payload={
                        "call_id": call_id,
                        "event_type": req.event_type.value,
                        "payload": req.payload,
                    },
                    status_code=200,
                    response_body={"accepted": True},
                    ttl_hours=self._settings.idempotency_ttl_hours,
                    now_utc=now,
                )
            return events

        post_commit_events = await run_in_write_transaction(
            self._session_factory,
            _tx,
            max_retries=self._settings.sqlite_lock_retries,
        )
        deduplicated = bool(req.event_id and not post_commit_events)
        for ev in post_commit_events:
            await self._publish(ev)

        return InternalEventIngestResponse(
            accepted=True,
            deduplicated=deduplicated,
            call_id=call_id,
            event_type=req.event_type,
        )

    async def _record_event_id_if_needed(
        self, call_id: str, req: InternalCallEventRequest, now: datetime
    ) -> None:
        if not req.event_id:
            return

        async def _save(session: AsyncSession) -> None:
            idem = IdempotencyRepository(session)
            existing = await idem.check_and_get(
                idempotency_key=f"internal-evt:{call_id}:{req.event_id}",
                operation="internal_event",
                payload={
                    "call_id": call_id,
                    "event_type": req.event_type.value,
                    "payload": req.payload,
                },
                now_utc=now,
            )
            if existing is None:
                await idem.save_result(
                    idempotency_key=f"internal-evt:{call_id}:{req.event_id}",
                    operation="internal_event",
                    payload={
                        "call_id": call_id,
                        "event_type": req.event_type.value,
                        "payload": req.payload,
                    },
                    status_code=200,
                    response_body={"accepted": True},
                    ttl_hours=self._settings.idempotency_ttl_hours,
                    now_utc=now,
                )

        await run_in_write_transaction(self._session_factory, _save)

    def _hydrate_phone_state_machine(self, cs: CallSession) -> PhoneVerificationStateMachine:
        state = PhoneVerificationState(cs.phone_verification_status)
        candidate: NormalizedPhone | None = None
        if cs.caller_phone_e164:
            candidate = normalize_indian_phone(cs.caller_phone_e164)
        verified = candidate if state == PhoneVerificationState.VERIFIED else None
        return PhoneVerificationStateMachine(
            state=state,
            candidate_phone=candidate,
            verified_phone=verified,
        )

    def _apply_status_transition(
        self,
        cs: CallSession,
        *,
        target_status: CallSessionStatus,
        now: datetime,
        disconnect_reason: str | None,
        summary_text: str | None,
    ) -> None:
        current = CallSessionStatus(cs.status)
        allowed = _ALLOWED_CALL_TRANSITIONS.get(current, frozenset())
        if target_status not in allowed:
            raise InvalidStateTransitionError(
                f"Invalid call session transition from '{current.value}' "
                f"to '{target_status.value}'.",
                details={"current_status": current.value, "target_status": target_status.value},
            )
        cs.status = target_status.value
        if disconnect_reason is not None:
            cs.disconnect_reason = disconnect_reason
        if summary_text is not None:
            cs.summary_text = summary_text
        if target_status in _TERMINAL_CALL_STATUSES:
            cs.ended_at = cs.ended_at or now
            cs.duration_seconds = max(0.0, (cs.ended_at - cs.started_at).total_seconds())
            cs.agent_state = AgentState.IDLE.value
        cs.updated_at = now

    def _apply_latency_metrics(self, cs: CallSession, payload: dict[str, Any]) -> None:
        for field_name in ("avg_stt_ttfb_ms", "avg_llm_ttfb_ms", "avg_tts_ttfb_ms"):
            val = payload.get(field_name)
            if isinstance(val, (int, float)) and val >= 0:
                setattr(cs, field_name, float(val))

    def _build_status_envelopes(
        self, dto: CallSummaryDTO, previous_status: CallSessionStatus
    ) -> list[RealtimeEventEnvelope]:
        now = utc_now()
        envelopes = [
            RealtimeEventEnvelope(
                event_type=RealtimeEventType.CALL_STATE_CHANGED,
                timestamp=now,
                call_id=dto.id,
                data={
                    "previous_status": previous_status.value,
                    "current_status": dto.status.value,
                },
            )
        ]
        if dto.status in _TERMINAL_CALL_STATUSES:
            envelopes.append(
                RealtimeEventEnvelope(
                    event_type=RealtimeEventType.CALL_ENDED,
                    timestamp=now,
                    call_id=dto.id,
                    data={
                        "status": dto.status.value,
                        "ended_at": dto.ended_at.isoformat() if dto.ended_at else None,
                        "duration_seconds": dto.duration_seconds,
                        "disconnect_reason": dto.disconnect_reason,
                    },
                )
            )
        return envelopes

    async def _emit_status_events(
        self, dto: CallSummaryDTO, *, previous_status: CallSessionStatus
    ) -> None:
        for env in self._build_status_envelopes(dto, previous_status):
            await self._publish(env)

    async def _publish(self, envelope: RealtimeEventEnvelope) -> None:
        if self._event_publisher is not None:
            await self._event_publisher.publish(envelope)

    @staticmethod
    def _optional_str(value: Any) -> str | None:
        if value is None:
            return None
        text = str(value).strip()
        return text or None
