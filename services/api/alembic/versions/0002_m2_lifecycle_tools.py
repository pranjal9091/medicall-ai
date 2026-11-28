"""Add M2 call lifecycle states and tool execution timestamps/uniqueness.

Revision ID: 0002_m2_lifecycle_tools
Revises: 0001_initial_schema
Create Date: 2026-11-26 00:20:00+00:00
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0002_m2_lifecycle_tools"
down_revision: str | Sequence[str] | None = "0001_initial_schema"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    with op.batch_alter_table("call_sessions") as batch_op:
        batch_op.drop_constraint(
            op.f("ck_call_sessions_call_status_valid"),
            type_="check",
        )
        batch_op.create_check_constraint(
            "call_status_valid",
            "status IN ("
            "'INITIALIZING', 'CONNECTING', 'ACTIVE', 'ENDING', "
            "'COMPLETED', 'FAILED', 'DISCONNECTED', 'TIMED_OUT'"
            ")",
        )

    with op.batch_alter_table("tool_execution_logs") as batch_op:
        batch_op.add_column(
            sa.Column(
                "started_at",
                sa.DateTime(timezone=True),
                nullable=True,
            )
        )
        batch_op.add_column(sa.Column("completed_at", sa.DateTime(timezone=True), nullable=True))

    op.execute("UPDATE tool_execution_logs SET started_at = created_at WHERE started_at IS NULL")

    with op.batch_alter_table("tool_execution_logs") as batch_op:
        batch_op.alter_column(
            "started_at",
            existing_type=sa.DateTime(timezone=True),
            nullable=False,
        )
        batch_op.create_unique_constraint(
            "uq_tool_call_per_session",
            ["call_session_id", "tool_call_id"],
        )


def downgrade() -> None:
    with op.batch_alter_table("tool_execution_logs") as batch_op:
        batch_op.drop_constraint("uq_tool_call_per_session", type_="unique")
        batch_op.drop_column("completed_at")
        batch_op.drop_column("started_at")

    with op.batch_alter_table("call_sessions") as batch_op:
        batch_op.drop_constraint(
            op.f("ck_call_sessions_call_status_valid"),
            type_="check",
        )
        batch_op.create_check_constraint(
            "call_status_valid",
            "status IN ("
            "'CONNECTING', 'ACTIVE', 'COMPLETED', 'FAILED', 'DISCONNECTED', 'TIMED_OUT'"
            ")",
        )
