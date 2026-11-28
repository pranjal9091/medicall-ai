"""Real-time WebSocket event envelope and event-type contracts."""

from __future__ import annotations

from datetime import datetime
from enum import StrEnum
from typing import Any

from pydantic import BaseModel, Field

from medicall_api.db.base import new_uuid, utc_now


class RealtimeEventType(StrEnum):
    """Supported outbound real-time event types broadcast on WS /ws/v1/events."""

    CALL_STARTED = "CALL_STARTED"
    CALL_ENDED = "CALL_ENDED"
    CALL_STATE_CHANGED = "CALL_STATE_CHANGED"
    AGENT_STATE_CHANGED = "AGENT_STATE_CHANGED"
    TRANSCRIPT_UPDATED = "TRANSCRIPT_UPDATED"
    TOOL_EXECUTION_STARTED = "TOOL_EXECUTION_STARTED"
    TOOL_EXECUTION_COMPLETED = "TOOL_EXECUTION_COMPLETED"
    TOOL_EXECUTION_FAILED = "TOOL_EXECUTION_FAILED"
    PHONE_VERIFICATION_UPDATED = "PHONE_VERIFICATION_UPDATED"
    APPOINTMENT_BOOKED = "APPOINTMENT_BOOKED"
    APPOINTMENT_CANCELLED = "APPOINTMENT_CANCELLED"
    DOCTOR_AVAILABILITY_UPDATED = "DOCTOR_AVAILABILITY_UPDATED"
    SYSTEM_STATUS_UPDATED = "SYSTEM_STATUS_UPDATED"
    HEARTBEAT = "HEARTBEAT"


class RealtimeEventEnvelope(BaseModel):
    """Canonical WebSocket broadcast envelope."""

    event_id: str = Field(default_factory=new_uuid)
    event_type: RealtimeEventType
    timestamp: datetime = Field(default_factory=utc_now)
    call_id: str | None = None
    data: dict[str, Any] = Field(default_factory=dict)
