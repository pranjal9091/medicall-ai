"""Shared mappers and clinic timezone helpers for domain services."""

from __future__ import annotations

import json
from datetime import UTC, date, datetime, time, timedelta
from typing import Any
from zoneinfo import ZoneInfo

from medicall_api.db.models import (
    AgentState,
    Appointment,
    AppointmentStatus,
    CallSession,
    CallSessionStatus,
    CallTranscriptTurn,
    Doctor,
    DoctorSlot,
    PhoneVerificationState,
    SlotStatus,
    ToolExecutionLog,
    ToolExecutionStatus,
    TranscriptSpeaker,
)
from medicall_api.schemas import (
    AppointmentDTO,
    AvailableSlotDTO,
    CallSummaryDTO,
    DoctorSummary,
    ToolExecutionDTO,
    TranscriptTurnDTO,
)


def resolve_zoneinfo(tz_name: str) -> ZoneInfo:
    """Resolve an IANA timezone name with UTC fallback."""
    try:
        return ZoneInfo(tz_name)
    except Exception:
        return ZoneInfo("UTC")


def local_day_bounds_utc(target_date: date, tz_name: str) -> tuple[datetime, datetime]:
    """Return [start_utc, end_utc) boundaries for a local calendar date."""
    tz = resolve_zoneinfo(tz_name)
    local_start = datetime.combine(target_date, time.min, tzinfo=tz)
    local_end = local_start + timedelta(days=1)
    return local_start.astimezone(UTC), local_end.astimezone(UTC)


def classify_time_of_day(dt_utc: datetime, tz_name: str) -> str:
    """Classify a UTC timestamp into clinic-local morning/afternoon/evening."""
    local_dt = dt_utc.astimezone(resolve_zoneinfo(tz_name))
    hour = local_dt.hour
    if hour < 12:
        return "morning"
    if hour < 17:
        return "afternoon"
    return "evening"


def doctor_to_summary(doctor: Doctor) -> DoctorSummary:
    return DoctorSummary.model_validate(doctor)


def slot_to_dto(slot: DoctorSlot, doctor: Doctor) -> AvailableSlotDTO:
    tz = resolve_zoneinfo(doctor.timezone)
    return AvailableSlotDTO(
        slot_id=slot.id,
        doctor_id=doctor.id,
        doctor_name=doctor.full_name,
        specialty=doctor.specialty,
        clinic_room=doctor.clinic_room,
        timezone=doctor.timezone,
        start_at_utc=slot.start_at_utc,
        end_at_utc=slot.end_at_utc,
        start_at_local=slot.start_at_utc.astimezone(tz).isoformat(),
        end_at_local=slot.end_at_utc.astimezone(tz).isoformat(),
        status=SlotStatus(slot.status),
    )


def appointment_to_dto(
    appointment: Appointment, doctor: Doctor, slot: DoctorSlot
) -> AppointmentDTO:
    tz = resolve_zoneinfo(doctor.timezone)
    return AppointmentDTO(
        id=appointment.id,
        confirmation_code=appointment.confirmation_code,
        doctor_id=doctor.id,
        doctor_name=doctor.full_name,
        specialty=doctor.specialty,
        clinic_room=doctor.clinic_room,
        slot_id=slot.id,
        start_at_utc=slot.start_at_utc,
        end_at_utc=slot.end_at_utc,
        start_at_local=slot.start_at_utc.astimezone(tz).isoformat(),
        end_at_local=slot.end_at_utc.astimezone(tz).isoformat(),
        caller_phone_masked=appointment.caller_phone_masked,
        patient_name=appointment.patient_name,
        reason_for_visit=appointment.reason_for_visit,
        status=AppointmentStatus(appointment.status),
        booked_via_call_id=appointment.booked_via_call_id,
        cancelled_via_call_id=appointment.cancelled_via_call_id,
        cancellation_reason=appointment.cancellation_reason,
        cancelled_at=appointment.cancelled_at,
        created_at=appointment.created_at,
    )


def call_to_summary_dto(call_session: CallSession) -> CallSummaryDTO:
    return CallSummaryDTO(
        id=call_session.id,
        pc_id=call_session.pc_id,
        status=CallSessionStatus(call_session.status),
        agent_state=AgentState(call_session.agent_state),
        caller_phone_masked=call_session.caller_phone_masked,
        phone_verification_status=PhoneVerificationState(call_session.phone_verification_status),
        phone_confirmed=call_session.phone_confirmed,
        phone_confirmed_at=call_session.phone_confirmed_at,
        started_at=call_session.started_at,
        ended_at=call_session.ended_at,
        duration_seconds=call_session.duration_seconds,
        disconnect_reason=call_session.disconnect_reason,
        avg_stt_ttfb_ms=call_session.avg_stt_ttfb_ms,
        avg_llm_ttfb_ms=call_session.avg_llm_ttfb_ms,
        avg_tts_ttfb_ms=call_session.avg_tts_ttfb_ms,
        total_turn_count=call_session.total_turn_count,
        interruption_count=call_session.interruption_count,
        summary_text=call_session.summary_text,
        created_at=call_session.created_at,
        updated_at=call_session.updated_at,
    )


def transcript_to_dto(turn: CallTranscriptTurn) -> TranscriptTurnDTO:
    return TranscriptTurnDTO(
        id=turn.id,
        call_session_id=turn.call_session_id,
        turn_index=turn.turn_index,
        speaker=TranscriptSpeaker(turn.speaker),
        text=turn.text,
        is_final=turn.is_final,
        was_interrupted=turn.was_interrupted,
        stt_latency_ms=turn.stt_latency_ms,
        llm_ttfb_ms=turn.llm_ttfb_ms,
        tts_ttfb_ms=turn.tts_ttfb_ms,
        created_at=turn.created_at,
        updated_at=turn.updated_at,
    )


def _safe_json_dict(raw: str) -> dict[str, Any]:
    try:
        parsed = json.loads(raw)
        if isinstance(parsed, dict):
            return parsed
        return {"value": parsed}
    except json.JSONDecodeError:
        return {}


def tool_log_to_dto(log: ToolExecutionLog) -> ToolExecutionDTO:
    return ToolExecutionDTO(
        id=log.id,
        call_session_id=log.call_session_id,
        tool_call_id=log.tool_call_id,
        tool_name=log.tool_name,
        idempotency_key=log.idempotency_key,
        request_summary=_safe_json_dict(log.request_payload_json),
        response_summary=_safe_json_dict(log.response_payload_json),
        status=ToolExecutionStatus(log.status),
        error_code=log.error_code,
        started_at=log.started_at,
        completed_at=log.completed_at,
        duration_ms=log.duration_ms,
    )
