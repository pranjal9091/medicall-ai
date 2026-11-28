"""SQLAlchemy 2.x ORM models for the 7 core MediCall AI entities."""

from datetime import datetime
from enum import StrEnum

from sqlalchemy import (
    Boolean,
    CheckConstraint,
    Float,
    ForeignKey,
    Index,
    Integer,
    String,
    Text,
    UniqueConstraint,
    text,
)
from sqlalchemy.orm import Mapped, mapped_column, relationship

from medicall_api.db.base import Base, TimestampMixin, new_uuid, utc_now
from medicall_api.db.types import UTCDateTime


class SlotStatus(StrEnum):
    AVAILABLE = "AVAILABLE"
    BOOKED = "BOOKED"
    BLOCKED = "BLOCKED"


class AppointmentStatus(StrEnum):
    CONFIRMED = "CONFIRMED"
    CANCELLED = "CANCELLED"
    COMPLETED = "COMPLETED"
    NO_SHOW = "NO_SHOW"


class CallSessionStatus(StrEnum):
    INITIALIZING = "INITIALIZING"
    CONNECTING = "CONNECTING"
    ACTIVE = "ACTIVE"
    ENDING = "ENDING"
    COMPLETED = "COMPLETED"
    FAILED = "FAILED"
    DISCONNECTED = "DISCONNECTED"
    TIMED_OUT = "TIMED_OUT"


class AgentState(StrEnum):
    IDLE = "IDLE"
    LISTENING = "LISTENING"
    PROCESSING = "PROCESSING"
    EXECUTING_TOOL = "EXECUTING_TOOL"
    SPEAKING = "SPEAKING"


class PhoneVerificationState(StrEnum):
    NOT_PROVIDED = "NOT_PROVIDED"
    AWAITING_REPETITION = "AWAITING_REPETITION"
    AWAITING_CALLER_CONFIRMATION = "AWAITING_CALLER_CONFIRMATION"
    VERIFIED = "VERIFIED"
    REJECTED = "REJECTED"


class TranscriptSpeaker(StrEnum):
    CALLER = "CALLER"
    AGENT = "AGENT"
    SYSTEM = "SYSTEM"


class ToolExecutionStatus(StrEnum):
    STARTED = "STARTED"
    SUCCEEDED = "SUCCEEDED"
    REJECTED = "REJECTED"
    FAILED = "FAILED"


class Doctor(Base, TimestampMixin):
    """Clinic physician entity with schedule metadata."""

    __tablename__ = "doctors"
    __table_args__ = (
        CheckConstraint("slot_duration_minutes > 0", name="slot_duration_positive"),
        Index("ix_doctors_specialty_active", "specialty", "is_active"),
    )

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=new_uuid)
    slug: Mapped[str] = mapped_column(String(100), unique=True, nullable=False)
    full_name: Mapped[str] = mapped_column(String(160), nullable=False)
    specialty: Mapped[str] = mapped_column(String(120), nullable=False)
    clinic_room: Mapped[str] = mapped_column(String(80), nullable=False)
    bio: Mapped[str] = mapped_column(Text, nullable=False, default="")
    timezone: Mapped[str] = mapped_column(String(64), nullable=False, default="Asia/Kolkata")
    slot_duration_minutes: Mapped[int] = mapped_column(Integer, nullable=False, default=30)
    is_active: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True)

    slots: Mapped[list["DoctorSlot"]] = relationship(
        back_populates="doctor",
        cascade="all, delete-orphan",
    )
    appointments: Mapped[list["Appointment"]] = relationship(back_populates="doctor")


class DoctorSlot(Base, TimestampMixin):
    """Discrete bookable time slot belonging to a doctor."""

    __tablename__ = "doctor_slots"
    __table_args__ = (
        UniqueConstraint("doctor_id", "start_at_utc", name="uq_doctor_slot_start"),
        CheckConstraint("end_at_utc > start_at_utc", name="slot_end_after_start"),
        CheckConstraint(
            "status IN ('AVAILABLE', 'BOOKED', 'BLOCKED')",
            name="slot_status_valid",
        ),
        CheckConstraint("version >= 1", name="slot_version_positive"),
        Index("ix_doctor_slots_lookup", "doctor_id", "status", "start_at_utc"),
        Index("ix_doctor_slots_start_status", "start_at_utc", "status"),
    )

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=new_uuid)
    doctor_id: Mapped[str] = mapped_column(
        String(36), ForeignKey("doctors.id", ondelete="CASCADE"), nullable=False
    )
    start_at_utc: Mapped[datetime] = mapped_column(UTCDateTime, nullable=False)
    end_at_utc: Mapped[datetime] = mapped_column(UTCDateTime, nullable=False)
    status: Mapped[str] = mapped_column(
        String(20), nullable=False, default=SlotStatus.AVAILABLE.value
    )
    version: Mapped[int] = mapped_column(Integer, nullable=False, default=1)

    doctor: Mapped["Doctor"] = relationship(back_populates="slots")
    appointments: Mapped[list["Appointment"]] = relationship(back_populates="slot")


class CallSession(Base, TimestampMixin):
    """Voice call session lifecycle and deterministic phone verification state."""

    __tablename__ = "call_sessions"
    __table_args__ = (
        CheckConstraint(
            "status IN ("
            "'INITIALIZING', 'CONNECTING', 'ACTIVE', 'ENDING', "
            "'COMPLETED', 'FAILED', 'DISCONNECTED', 'TIMED_OUT'"
            ")",
            name="call_status_valid",
        ),
        CheckConstraint(
            "agent_state IN ('IDLE', 'LISTENING', 'PROCESSING', 'EXECUTING_TOOL', 'SPEAKING')",
            name="call_agent_state_valid",
        ),
        CheckConstraint(
            "phone_verification_status IN ('NOT_PROVIDED', 'AWAITING_REPETITION', "
            "'AWAITING_CALLER_CONFIRMATION', 'VERIFIED', 'REJECTED')",
            name="call_phone_verification_valid",
        ),
        Index("ix_call_sessions_status_started", "status", "started_at"),
        Index("ix_call_sessions_phone_started", "caller_phone_e164", "started_at"),
    )

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=new_uuid)
    pc_id: Mapped[str | None] = mapped_column(String(128), unique=True, nullable=True)
    status: Mapped[str] = mapped_column(
        String(24), nullable=False, default=CallSessionStatus.INITIALIZING.value
    )
    agent_state: Mapped[str] = mapped_column(
        String(24), nullable=False, default=AgentState.IDLE.value
    )
    caller_phone_e164: Mapped[str | None] = mapped_column(String(20), nullable=True)
    caller_phone_masked: Mapped[str | None] = mapped_column(String(32), nullable=True)
    phone_verification_status: Mapped[str] = mapped_column(
        String(36), nullable=False, default=PhoneVerificationState.NOT_PROVIDED.value
    )
    phone_confirmed: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    phone_confirmed_at: Mapped[datetime | None] = mapped_column(UTCDateTime, nullable=True)

    started_at: Mapped[datetime] = mapped_column(UTCDateTime, nullable=False, default=utc_now)
    ended_at: Mapped[datetime | None] = mapped_column(UTCDateTime, nullable=True)
    duration_seconds: Mapped[float | None] = mapped_column(Float, nullable=True)
    disconnect_reason: Mapped[str | None] = mapped_column(String(160), nullable=True)

    avg_stt_ttfb_ms: Mapped[float | None] = mapped_column(Float, nullable=True)
    avg_llm_ttfb_ms: Mapped[float | None] = mapped_column(Float, nullable=True)
    avg_tts_ttfb_ms: Mapped[float | None] = mapped_column(Float, nullable=True)
    total_turn_count: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    interruption_count: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    summary_text: Mapped[str | None] = mapped_column(Text, nullable=True)

    transcript_turns: Mapped[list["CallTranscriptTurn"]] = relationship(
        back_populates="call_session",
        cascade="all, delete-orphan",
    )
    tool_logs: Mapped[list["ToolExecutionLog"]] = relationship(back_populates="call_session")


class Appointment(Base, TimestampMixin):
    """Confirmed, cancelled, or completed doctor appointment record."""

    __tablename__ = "appointments"
    __table_args__ = (
        CheckConstraint(
            "status IN ('CONFIRMED', 'CANCELLED', 'COMPLETED', 'NO_SHOW')",
            name="appointment_status_valid",
        ),
        CheckConstraint("version >= 1", name="appointment_version_positive"),
        Index(
            "uq_appointments_active_slot",
            "slot_id",
            unique=True,
            sqlite_where=text("status = 'CONFIRMED'"),
            postgresql_where=text("status = 'CONFIRMED'"),
        ),
        Index("ix_appointments_phone_status", "caller_phone_e164", "status", "created_at"),
        Index("ix_appointments_doctor_status", "doctor_id", "status"),
    )

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=new_uuid)
    confirmation_code: Mapped[str] = mapped_column(String(24), unique=True, nullable=False)
    doctor_id: Mapped[str] = mapped_column(
        String(36), ForeignKey("doctors.id", ondelete="RESTRICT"), nullable=False
    )
    slot_id: Mapped[str] = mapped_column(
        String(36), ForeignKey("doctor_slots.id", ondelete="RESTRICT"), nullable=False
    )
    caller_phone_e164: Mapped[str] = mapped_column(String(20), nullable=False)
    caller_phone_masked: Mapped[str] = mapped_column(String(32), nullable=False)
    patient_name: Mapped[str | None] = mapped_column(String(160), nullable=True)
    reason_for_visit: Mapped[str | None] = mapped_column(String(240), nullable=True)
    status: Mapped[str] = mapped_column(
        String(20), nullable=False, default=AppointmentStatus.CONFIRMED.value
    )
    booked_via_call_id: Mapped[str | None] = mapped_column(
        String(36), ForeignKey("call_sessions.id", ondelete="SET NULL"), nullable=True
    )
    cancelled_via_call_id: Mapped[str | None] = mapped_column(
        String(36), ForeignKey("call_sessions.id", ondelete="SET NULL"), nullable=True
    )
    cancellation_reason: Mapped[str | None] = mapped_column(String(240), nullable=True)
    cancelled_at: Mapped[datetime | None] = mapped_column(UTCDateTime, nullable=True)
    version: Mapped[int] = mapped_column(Integer, nullable=False, default=1)

    doctor: Mapped["Doctor"] = relationship(back_populates="appointments")
    slot: Mapped["DoctorSlot"] = relationship(back_populates="appointments")


class CallTranscriptTurn(Base, TimestampMixin):
    """Per-turn transcript entry within a call session."""

    __tablename__ = "call_transcript_turns"
    __table_args__ = (
        UniqueConstraint("call_session_id", "turn_index", name="uq_call_turn_index"),
        CheckConstraint(
            "speaker IN ('CALLER', 'AGENT', 'SYSTEM')",
            name="transcript_speaker_valid",
        ),
        Index("ix_transcript_call_created", "call_session_id", "created_at"),
    )

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=new_uuid)
    call_session_id: Mapped[str] = mapped_column(
        String(36), ForeignKey("call_sessions.id", ondelete="CASCADE"), nullable=False
    )
    turn_index: Mapped[int] = mapped_column(Integer, nullable=False)
    speaker: Mapped[str] = mapped_column(String(16), nullable=False)
    text: Mapped[str] = mapped_column(Text, nullable=False)
    is_final: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True)
    was_interrupted: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    stt_latency_ms: Mapped[float | None] = mapped_column(Float, nullable=True)
    llm_ttfb_ms: Mapped[float | None] = mapped_column(Float, nullable=True)
    tts_ttfb_ms: Mapped[float | None] = mapped_column(Float, nullable=True)

    call_session: Mapped["CallSession"] = relationship(back_populates="transcript_turns")


class ToolExecutionLog(Base, TimestampMixin):
    """Audit record of every tool execution requested during calls."""

    __tablename__ = "tool_execution_logs"
    __table_args__ = (
        UniqueConstraint(
            "call_session_id",
            "tool_call_id",
            name="uq_tool_call_per_session",
        ),
        CheckConstraint(
            "status IN ('STARTED', 'SUCCEEDED', 'REJECTED', 'FAILED')",
            name="tool_status_valid",
        ),
        Index("ix_tool_logs_call_created", "call_session_id", "created_at"),
        Index("ix_tool_logs_name_status_created", "tool_name", "status", "created_at"),
    )

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=new_uuid)
    call_session_id: Mapped[str | None] = mapped_column(
        String(36), ForeignKey("call_sessions.id", ondelete="SET NULL"), nullable=True
    )
    tool_call_id: Mapped[str] = mapped_column(String(128), nullable=False)
    tool_name: Mapped[str] = mapped_column(String(80), nullable=False)
    idempotency_key: Mapped[str | None] = mapped_column(String(128), nullable=True)
    request_payload_json: Mapped[str] = mapped_column(Text, nullable=False, default="{}")
    response_payload_json: Mapped[str] = mapped_column(Text, nullable=False, default="{}")
    status: Mapped[str] = mapped_column(
        String(16), nullable=False, default=ToolExecutionStatus.STARTED.value
    )
    error_code: Mapped[str | None] = mapped_column(String(64), nullable=True)
    started_at: Mapped[datetime] = mapped_column(UTCDateTime, nullable=False, default=utc_now)
    completed_at: Mapped[datetime | None] = mapped_column(UTCDateTime, nullable=True)
    duration_ms: Mapped[float | None] = mapped_column(Float, nullable=True)

    call_session: Mapped["CallSession | None"] = relationship(back_populates="tool_logs")


class IdempotencyRecord(Base, TimestampMixin):
    """Persisted idempotency outcomes preventing duplicate mutations across retries."""

    __tablename__ = "idempotency_records"
    __table_args__ = (Index("ix_idempotency_expires_at", "expires_at"),)

    idempotency_key: Mapped[str] = mapped_column(String(128), primary_key=True)
    operation: Mapped[str] = mapped_column(String(64), nullable=False)
    request_hash: Mapped[str] = mapped_column(String(64), nullable=False)
    status_code: Mapped[int] = mapped_column(Integer, nullable=False)
    response_body_json: Mapped[str] = mapped_column(Text, nullable=False)
    expires_at: Mapped[datetime] = mapped_column(UTCDateTime, nullable=False)
