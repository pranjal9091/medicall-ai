"""Call session, transcript turn, and tool execution log persistence."""

from __future__ import annotations

from typing import Literal

from sqlalchemy import case, func, select
from sqlalchemy.ext.asyncio import AsyncSession

from medicall_api.db.models import (
    CallSession,
    CallSessionStatus,
    CallTranscriptTurn,
    ToolExecutionLog,
    ToolExecutionStatus,
)


class CallSessionRepository:
    """Data-access queries for voice call sessions, transcripts, and tool logs."""

    def __init__(self, session: AsyncSession) -> None:
        self._session = session

    async def get_by_id(self, call_session_id: str) -> CallSession | None:
        stmt = select(CallSession).where(CallSession.id == call_session_id)
        return (await self._session.execute(stmt)).scalar_one_or_none()

    async def get_by_pc_id(self, pc_id: str) -> CallSession | None:
        stmt = select(CallSession).where(CallSession.pc_id == pc_id)
        return (await self._session.execute(stmt)).scalar_one_or_none()

    async def list_filtered(
        self,
        *,
        status: CallSessionStatus | None = None,
        limit: int = 20,
        offset: int = 0,
    ) -> tuple[list[CallSession], int]:
        conditions = []
        if status is not None:
            conditions.append(CallSession.status == status.value)

        total = int(
            (
                await self._session.execute(select(func.count(CallSession.id)).where(*conditions))
            ).scalar_one()
        )
        stmt = (
            select(CallSession)
            .where(*conditions)
            .order_by(CallSession.started_at.desc(), CallSession.id.desc())
            .limit(limit)
            .offset(offset)
        )
        items = list((await self._session.execute(stmt)).scalars().all())
        return items, total

    async def list_transcript_turns(self, call_session_id: str) -> list[CallTranscriptTurn]:
        stmt = (
            select(CallTranscriptTurn)
            .where(CallTranscriptTurn.call_session_id == call_session_id)
            .order_by(CallTranscriptTurn.turn_index.asc(), CallTranscriptTurn.created_at.asc())
        )
        return list((await self._session.execute(stmt)).scalars().all())

    async def get_transcript_turn_by_index(
        self, call_session_id: str, turn_index: int
    ) -> CallTranscriptTurn | None:
        stmt = select(CallTranscriptTurn).where(
            CallTranscriptTurn.call_session_id == call_session_id,
            CallTranscriptTurn.turn_index == turn_index,
        )
        return (await self._session.execute(stmt)).scalar_one_or_none()

    async def get_tool_execution(
        self, call_session_id: str, tool_call_id: str
    ) -> ToolExecutionLog | None:
        stmt = select(ToolExecutionLog).where(
            ToolExecutionLog.call_session_id == call_session_id,
            ToolExecutionLog.tool_call_id == tool_call_id,
        )
        return (await self._session.execute(stmt)).scalar_one_or_none()

    async def list_tool_executions(
        self,
        *,
        call_id: str | None = None,
        tool_name: str | None = None,
        status: ToolExecutionStatus | None = None,
        sort_order: Literal["asc", "desc"] = "desc",
        limit: int = 20,
        offset: int = 0,
    ) -> tuple[list[ToolExecutionLog], int]:
        conditions = []
        if call_id:
            conditions.append(ToolExecutionLog.call_session_id == call_id)
        if tool_name and tool_name.strip():
            conditions.append(ToolExecutionLog.tool_name == tool_name.strip())
        if status is not None:
            conditions.append(ToolExecutionLog.status == status.value)

        total = int(
            (
                await self._session.execute(
                    select(func.count(ToolExecutionLog.id)).where(*conditions)
                )
            ).scalar_one()
        )
        order_col = (
            ToolExecutionLog.started_at.asc()
            if sort_order == "asc"
            else ToolExecutionLog.started_at.desc()
        )
        stmt = (
            select(ToolExecutionLog)
            .where(*conditions)
            .order_by(order_col, ToolExecutionLog.created_at.desc())
            .limit(limit)
            .offset(offset)
        )
        items = list((await self._session.execute(stmt)).scalars().all())
        return items, total

    async def get_call_overview_counts(self) -> dict[str, int]:
        active_statuses = (
            CallSessionStatus.INITIALIZING.value,
            CallSessionStatus.CONNECTING.value,
            CallSessionStatus.ACTIVE.value,
            CallSessionStatus.ENDING.value,
        )
        failed_statuses = (
            CallSessionStatus.FAILED.value,
            CallSessionStatus.DISCONNECTED.value,
            CallSessionStatus.TIMED_OUT.value,
        )
        stmt = select(
            func.coalesce(
                func.sum(case((CallSession.status.in_(active_statuses), 1), else_=0)), 0
            ).label("active"),
            func.coalesce(
                func.sum(
                    case((CallSession.status == CallSessionStatus.COMPLETED.value, 1), else_=0)
                ),
                0,
            ).label("completed"),
            func.coalesce(
                func.sum(case((CallSession.status.in_(failed_statuses), 1), else_=0)), 0
            ).label("failed"),
        )
        row = (await self._session.execute(stmt)).one()
        return {
            "active_calls": int(row.active or 0),
            "completed_calls": int(row.completed or 0),
            "failed_calls": int(row.failed or 0),
        }
