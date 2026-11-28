"""Initial schema with all 7 MediCall AI entities and partial unique slot index.

Revision ID: 0001_initial_schema
Revises:
Create Date: 2026-11-26 00:00:00+00:00
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0001_initial_schema"
down_revision: str | Sequence[str] | None = None
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_table(
        "doctors",
        sa.Column("id", sa.String(length=36), nullable=False),
        sa.Column("slug", sa.String(length=100), nullable=False),
        sa.Column("full_name", sa.String(length=160), nullable=False),
        sa.Column("specialty", sa.String(length=120), nullable=False),
        sa.Column("clinic_room", sa.String(length=80), nullable=False),
        sa.Column("bio", sa.Text(), nullable=False),
        sa.Column("timezone", sa.String(length=64), nullable=False),
        sa.Column("slot_duration_minutes", sa.Integer(), nullable=False),
        sa.Column("is_active", sa.Boolean(), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
        sa.CheckConstraint(
            "slot_duration_minutes > 0",
            name=op.f("ck_doctors_slot_duration_positive"),
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_doctors")),
        sa.UniqueConstraint("slug", name=op.f("uq_doctors_slug")),
    )
    op.create_index(
        "ix_doctors_specialty_active",
        "doctors",
        ["specialty", "is_active"],
        unique=False,
    )

    op.create_table(
        "call_sessions",
        sa.Column("id", sa.String(length=36), nullable=False),
        sa.Column("pc_id", sa.String(length=128), nullable=True),
        sa.Column("status", sa.String(length=24), nullable=False),
        sa.Column("agent_state", sa.String(length=24), nullable=False),
        sa.Column("caller_phone_e164", sa.String(length=20), nullable=True),
        sa.Column("caller_phone_masked", sa.String(length=32), nullable=True),
        sa.Column("phone_verification_status", sa.String(length=36), nullable=False),
        sa.Column("phone_confirmed", sa.Boolean(), nullable=False),
        sa.Column("phone_confirmed_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("started_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("ended_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("duration_seconds", sa.Float(), nullable=True),
        sa.Column("disconnect_reason", sa.String(length=160), nullable=True),
        sa.Column("avg_stt_ttfb_ms", sa.Float(), nullable=True),
        sa.Column("avg_llm_ttfb_ms", sa.Float(), nullable=True),
        sa.Column("avg_tts_ttfb_ms", sa.Float(), nullable=True),
        sa.Column("total_turn_count", sa.Integer(), nullable=False),
        sa.Column("interruption_count", sa.Integer(), nullable=False),
        sa.Column("summary_text", sa.Text(), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
        sa.CheckConstraint(
            "status IN ("
            "'CONNECTING', 'ACTIVE', 'COMPLETED', 'FAILED', 'DISCONNECTED', 'TIMED_OUT'"
            ")",
            name=op.f("ck_call_sessions_call_status_valid"),
        ),
        sa.CheckConstraint(
            "agent_state IN ('IDLE', 'LISTENING', 'PROCESSING', 'EXECUTING_TOOL', 'SPEAKING')",
            name=op.f("ck_call_sessions_call_agent_state_valid"),
        ),
        sa.CheckConstraint(
            "phone_verification_status IN ('NOT_PROVIDED', 'AWAITING_REPETITION', "
            "'AWAITING_CALLER_CONFIRMATION', 'VERIFIED', 'REJECTED')",
            name=op.f("ck_call_sessions_call_phone_verification_valid"),
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_call_sessions")),
        sa.UniqueConstraint("pc_id", name=op.f("uq_call_sessions_pc_id")),
    )
    op.create_index(
        "ix_call_sessions_phone_started",
        "call_sessions",
        ["caller_phone_e164", "started_at"],
        unique=False,
    )
    op.create_index(
        "ix_call_sessions_status_started",
        "call_sessions",
        ["status", "started_at"],
        unique=False,
    )

    op.create_table(
        "idempotency_records",
        sa.Column("idempotency_key", sa.String(length=128), nullable=False),
        sa.Column("operation", sa.String(length=64), nullable=False),
        sa.Column("request_hash", sa.String(length=64), nullable=False),
        sa.Column("status_code", sa.Integer(), nullable=False),
        sa.Column("response_body_json", sa.Text(), nullable=False),
        sa.Column("expires_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
        sa.PrimaryKeyConstraint("idempotency_key", name=op.f("pk_idempotency_records")),
    )
    op.create_index(
        "ix_idempotency_expires_at",
        "idempotency_records",
        ["expires_at"],
        unique=False,
    )

    op.create_table(
        "doctor_slots",
        sa.Column("id", sa.String(length=36), nullable=False),
        sa.Column("doctor_id", sa.String(length=36), nullable=False),
        sa.Column("start_at_utc", sa.DateTime(timezone=True), nullable=False),
        sa.Column("end_at_utc", sa.DateTime(timezone=True), nullable=False),
        sa.Column("status", sa.String(length=20), nullable=False),
        sa.Column("version", sa.Integer(), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
        sa.CheckConstraint(
            "end_at_utc > start_at_utc",
            name=op.f("ck_doctor_slots_slot_end_after_start"),
        ),
        sa.CheckConstraint(
            "status IN ('AVAILABLE', 'BOOKED', 'BLOCKED')",
            name=op.f("ck_doctor_slots_slot_status_valid"),
        ),
        sa.CheckConstraint("version >= 1", name=op.f("ck_doctor_slots_slot_version_positive")),
        sa.ForeignKeyConstraint(
            ["doctor_id"],
            ["doctors.id"],
            name=op.f("fk_doctor_slots_doctor_id_doctors"),
            ondelete="CASCADE",
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_doctor_slots")),
        sa.UniqueConstraint("doctor_id", "start_at_utc", name="uq_doctor_slot_start"),
    )
    op.create_index(
        "ix_doctor_slots_lookup",
        "doctor_slots",
        ["doctor_id", "status", "start_at_utc"],
        unique=False,
    )
    op.create_index(
        "ix_doctor_slots_start_status",
        "doctor_slots",
        ["start_at_utc", "status"],
        unique=False,
    )

    op.create_table(
        "call_transcript_turns",
        sa.Column("id", sa.String(length=36), nullable=False),
        sa.Column("call_session_id", sa.String(length=36), nullable=False),
        sa.Column("turn_index", sa.Integer(), nullable=False),
        sa.Column("speaker", sa.String(length=16), nullable=False),
        sa.Column("text", sa.Text(), nullable=False),
        sa.Column("is_final", sa.Boolean(), nullable=False),
        sa.Column("was_interrupted", sa.Boolean(), nullable=False),
        sa.Column("stt_latency_ms", sa.Float(), nullable=True),
        sa.Column("llm_ttfb_ms", sa.Float(), nullable=True),
        sa.Column("tts_ttfb_ms", sa.Float(), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
        sa.CheckConstraint(
            "speaker IN ('CALLER', 'AGENT', 'SYSTEM')",
            name=op.f("ck_call_transcript_turns_transcript_speaker_valid"),
        ),
        sa.ForeignKeyConstraint(
            ["call_session_id"],
            ["call_sessions.id"],
            name=op.f("fk_call_transcript_turns_call_session_id_call_sessions"),
            ondelete="CASCADE",
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_call_transcript_turns")),
        sa.UniqueConstraint("call_session_id", "turn_index", name="uq_call_turn_index"),
    )
    op.create_index(
        "ix_transcript_call_created",
        "call_transcript_turns",
        ["call_session_id", "created_at"],
        unique=False,
    )

    op.create_table(
        "tool_execution_logs",
        sa.Column("id", sa.String(length=36), nullable=False),
        sa.Column("call_session_id", sa.String(length=36), nullable=True),
        sa.Column("tool_call_id", sa.String(length=128), nullable=False),
        sa.Column("tool_name", sa.String(length=80), nullable=False),
        sa.Column("idempotency_key", sa.String(length=128), nullable=True),
        sa.Column("request_payload_json", sa.Text(), nullable=False),
        sa.Column("response_payload_json", sa.Text(), nullable=False),
        sa.Column("status", sa.String(length=16), nullable=False),
        sa.Column("error_code", sa.String(length=64), nullable=True),
        sa.Column("duration_ms", sa.Float(), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
        sa.CheckConstraint(
            "status IN ('STARTED', 'SUCCEEDED', 'REJECTED', 'FAILED')",
            name=op.f("ck_tool_execution_logs_tool_status_valid"),
        ),
        sa.ForeignKeyConstraint(
            ["call_session_id"],
            ["call_sessions.id"],
            name=op.f("fk_tool_execution_logs_call_session_id_call_sessions"),
            ondelete="SET NULL",
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_tool_execution_logs")),
    )
    op.create_index(
        "ix_tool_logs_call_created",
        "tool_execution_logs",
        ["call_session_id", "created_at"],
        unique=False,
    )
    op.create_index(
        "ix_tool_logs_name_status_created",
        "tool_execution_logs",
        ["tool_name", "status", "created_at"],
        unique=False,
    )

    op.create_table(
        "appointments",
        sa.Column("id", sa.String(length=36), nullable=False),
        sa.Column("confirmation_code", sa.String(length=24), nullable=False),
        sa.Column("doctor_id", sa.String(length=36), nullable=False),
        sa.Column("slot_id", sa.String(length=36), nullable=False),
        sa.Column("caller_phone_e164", sa.String(length=20), nullable=False),
        sa.Column("caller_phone_masked", sa.String(length=32), nullable=False),
        sa.Column("patient_name", sa.String(length=160), nullable=True),
        sa.Column("reason_for_visit", sa.String(length=240), nullable=True),
        sa.Column("status", sa.String(length=20), nullable=False),
        sa.Column("booked_via_call_id", sa.String(length=36), nullable=True),
        sa.Column("cancelled_via_call_id", sa.String(length=36), nullable=True),
        sa.Column("cancellation_reason", sa.String(length=240), nullable=True),
        sa.Column("cancelled_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("version", sa.Integer(), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
        sa.CheckConstraint(
            "status IN ('CONFIRMED', 'CANCELLED', 'COMPLETED', 'NO_SHOW')",
            name=op.f("ck_appointments_appointment_status_valid"),
        ),
        sa.CheckConstraint(
            "version >= 1",
            name=op.f("ck_appointments_appointment_version_positive"),
        ),
        sa.ForeignKeyConstraint(
            ["booked_via_call_id"],
            ["call_sessions.id"],
            name=op.f("fk_appointments_booked_via_call_id_call_sessions"),
            ondelete="SET NULL",
        ),
        sa.ForeignKeyConstraint(
            ["cancelled_via_call_id"],
            ["call_sessions.id"],
            name=op.f("fk_appointments_cancelled_via_call_id_call_sessions"),
            ondelete="SET NULL",
        ),
        sa.ForeignKeyConstraint(
            ["doctor_id"],
            ["doctors.id"],
            name=op.f("fk_appointments_doctor_id_doctors"),
            ondelete="RESTRICT",
        ),
        sa.ForeignKeyConstraint(
            ["slot_id"],
            ["doctor_slots.id"],
            name=op.f("fk_appointments_slot_id_doctor_slots"),
            ondelete="RESTRICT",
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_appointments")),
        sa.UniqueConstraint("confirmation_code", name=op.f("uq_appointments_confirmation_code")),
    )
    op.create_index(
        "ix_appointments_doctor_status",
        "appointments",
        ["doctor_id", "status"],
        unique=False,
    )
    op.create_index(
        "ix_appointments_phone_status",
        "appointments",
        ["caller_phone_e164", "status", "created_at"],
        unique=False,
    )
    op.create_index(
        "uq_appointments_active_slot",
        "appointments",
        ["slot_id"],
        unique=True,
        sqlite_where=sa.text("status = 'CONFIRMED'"),
        postgresql_where=sa.text("status = 'CONFIRMED'"),
    )


def downgrade() -> None:
    op.drop_index("uq_appointments_active_slot", table_name="appointments")
    op.drop_index("ix_appointments_phone_status", table_name="appointments")
    op.drop_index("ix_appointments_doctor_status", table_name="appointments")
    op.drop_table("appointments")
    op.drop_index("ix_tool_logs_name_status_created", table_name="tool_execution_logs")
    op.drop_index("ix_tool_logs_call_created", table_name="tool_execution_logs")
    op.drop_table("tool_execution_logs")
    op.drop_index("ix_transcript_call_created", table_name="call_transcript_turns")
    op.drop_table("call_transcript_turns")
    op.drop_index("ix_doctor_slots_start_status", table_name="doctor_slots")
    op.drop_index("ix_doctor_slots_lookup", table_name="doctor_slots")
    op.drop_table("doctor_slots")
    op.drop_index("ix_idempotency_expires_at", table_name="idempotency_records")
    op.drop_table("idempotency_records")
    op.drop_index("ix_call_sessions_status_started", table_name="call_sessions")
    op.drop_index("ix_call_sessions_phone_started", table_name="call_sessions")
    op.drop_table("call_sessions")
    op.drop_index("ix_doctors_specialty_active", table_name="doctors")
    op.drop_table("doctors")
