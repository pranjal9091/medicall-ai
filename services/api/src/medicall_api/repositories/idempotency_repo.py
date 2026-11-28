"""Idempotency persistence repository for mutation safety."""

from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any

from sqlalchemy import delete, select
from sqlalchemy.ext.asyncio import AsyncSession

from medicall_api.db.base import utc_now
from medicall_api.db.models import IdempotencyRecord
from medicall_api.errors import IdempotencyConflictError, InvalidRequestError


def compute_request_hash(payload: dict[str, Any]) -> str:
    """Compute canonical SHA-256 hash of a request payload."""
    serialized = json.dumps(payload, sort_keys=True, separators=(",", ":"), default=str)
    return hashlib.sha256(serialized.encode("utf-8")).hexdigest()


@dataclass(frozen=True, slots=True)
class IdempotencyReplay:
    """Cached response returned when an identical idempotency key is replayed."""

    status_code: int
    response_body: dict[str, Any]


class IdempotencyRepository:
    """Handles deterministic idempotency lookup, conflict checks, and persistence."""

    def __init__(self, session: AsyncSession) -> None:
        self._session = session

    async def check_and_get(
        self,
        *,
        idempotency_key: str,
        operation: str,
        payload: dict[str, Any],
        now_utc: datetime | None = None,
    ) -> IdempotencyReplay | None:
        """Return cached replay if valid & matching, raise on conflict, or return None."""
        cleaned_key = idempotency_key.strip()
        if not cleaned_key:
            raise InvalidRequestError("Idempotency key cannot be empty.")

        now = now_utc or utc_now()
        request_hash = compute_request_hash(payload)

        stmt = select(IdempotencyRecord).where(IdempotencyRecord.idempotency_key == cleaned_key)
        record = (await self._session.execute(stmt)).scalar_one_or_none()
        if record is None:
            return None

        if record.expires_at <= now:
            await self._session.execute(
                delete(IdempotencyRecord).where(IdempotencyRecord.idempotency_key == cleaned_key)
            )
            return None

        if record.operation != operation or record.request_hash != request_hash:
            raise IdempotencyConflictError(
                "Idempotency key was already used with a different request payload.",
                details={"operation": operation},
            )

        body = json.loads(record.response_body_json)
        return IdempotencyReplay(status_code=record.status_code, response_body=body)

    async def save_result(
        self,
        *,
        idempotency_key: str,
        operation: str,
        payload: dict[str, Any],
        status_code: int,
        response_body: dict[str, Any],
        ttl_hours: int = 24,
        now_utc: datetime | None = None,
    ) -> None:
        """Persist idempotent operation outcome inside the active transaction."""
        now = now_utc or utc_now()
        record = IdempotencyRecord(
            idempotency_key=idempotency_key.strip(),
            operation=operation,
            request_hash=compute_request_hash(payload),
            status_code=status_code,
            response_body_json=json.dumps(response_body, sort_keys=True, default=str),
            created_at=now,
            updated_at=now,
            expires_at=now + timedelta(hours=ttl_hours),
        )
        self._session.add(record)
        await self._session.flush()
