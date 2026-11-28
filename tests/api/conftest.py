"""Shared pytest fixtures using real Alembic migrations and SQLite WAL databases."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator, Callable
from datetime import UTC, timedelta
from pathlib import Path
from typing import Any

import pytest
from alembic import command
from alembic.config import Config
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, async_sessionmaker

from medicall_api.config import Settings
from medicall_api.db.base import new_uuid, utc_now
from medicall_api.db.models import (
    CallSession,
    CallSessionStatus,
    Doctor,
    DoctorSlot,
    PhoneVerificationState,
    SlotStatus,
)
from medicall_api.db.session import (
    create_db_engine,
    create_session_factory,
    immediate_write_session,
)
from medicall_api.services.phone_service import normalize_indian_phone

PROJECT_ROOT = Path(__file__).resolve().parents[2]
ALEMBIC_INI_PATH = PROJECT_ROOT / "services" / "api" / "alembic.ini"


def run_alembic_upgrade(database_url: str, revision: str = "head") -> None:
    cfg = Config(str(ALEMBIC_INI_PATH))
    cfg.set_main_option("sqlalchemy.url", database_url)
    command.upgrade(cfg, revision)


@pytest.fixture
def db_settings(tmp_path: Path) -> Settings:
    db_file = tmp_path / "test_medicall.db"
    return Settings(
        app_env="test",
        database_url=f"sqlite+aiosqlite:///{db_file}",
        sqlite_busy_timeout_ms=5000,
        sqlite_lock_retries=4,
        min_booking_lead_minutes=15,
    )


@pytest.fixture
async def db_engine(db_settings: Settings) -> AsyncIterator[AsyncEngine]:
    await asyncio.to_thread(run_alembic_upgrade, db_settings.database_url)
    engine = create_db_engine(db_settings)
    try:
        yield engine
    finally:
        await engine.dispose()


@pytest.fixture
def session_factory(db_engine: AsyncEngine) -> async_sessionmaker[AsyncSession]:
    return create_session_factory(db_engine)


@pytest.fixture
def create_call_session(
    session_factory: async_sessionmaker[AsyncSession],
) -> Callable[..., Any]:
    async def _factory(
        *,
        phone: str | None = "+91 98765 43210",
        verification_state: PhoneVerificationState = PhoneVerificationState.VERIFIED,
        confirmed: bool | None = None,
    ) -> CallSession:
        now = utc_now()
        normalized = normalize_indian_phone(phone) if phone else None
        is_confirmed = (
            confirmed
            if confirmed is not None
            else (verification_state == PhoneVerificationState.VERIFIED)
        )
        cs = CallSession(
            id=new_uuid(),
            pc_id=f"pc-{new_uuid()}",
            status=CallSessionStatus.ACTIVE.value,
            caller_phone_e164=normalized.e164 if normalized else None,
            caller_phone_masked=normalized.masked if normalized else None,
            phone_verification_status=verification_state.value,
            phone_confirmed=is_confirmed,
            phone_confirmed_at=now if is_confirmed else None,
            started_at=now,
            created_at=now,
            updated_at=now,
        )
        async with immediate_write_session(session_factory) as session:
            session.add(cs)
        return cs

    return _factory


@pytest.fixture
def create_doctor_with_slots(
    session_factory: async_sessionmaker[AsyncSession],
) -> Callable[..., Any]:
    async def _factory(
        *,
        slug: str | None = None,
        full_name: str = "Dr. Aarav Sharma",
        specialty: str = "Cardiology",
        is_active: bool = True,
        slot_offsets_hours: tuple[int, ...] = (24, 25, 48),
        slot_statuses: tuple[SlotStatus, ...] | None = None,
    ) -> tuple[Doctor, list[DoctorSlot]]:
        now = utc_now().replace(minute=0, second=0, microsecond=0)
        doc_id = new_uuid()
        doc = Doctor(
            id=doc_id,
            slug=slug or f"doc-{doc_id[:8]}",
            full_name=full_name,
            specialty=specialty,
            clinic_room="Suite 101",
            bio="Consultant",
            timezone="Asia/Kolkata",
            slot_duration_minutes=30,
            is_active=is_active,
            created_at=now,
            updated_at=now,
        )
        slots: list[DoctorSlot] = []
        for idx, offset_h in enumerate(slot_offsets_hours):
            start = (now + timedelta(hours=offset_h)).astimezone(UTC)
            end = start + timedelta(minutes=30)
            st = (
                slot_statuses[idx].value
                if slot_statuses and idx < len(slot_statuses)
                else SlotStatus.AVAILABLE.value
            )
            slots.append(
                DoctorSlot(
                    id=new_uuid(),
                    doctor_id=doc_id,
                    start_at_utc=start,
                    end_at_utc=end,
                    status=st,
                    version=1,
                    created_at=now,
                    updated_at=now,
                )
            )
        async with immediate_write_session(session_factory) as session:
            session.add(doc)
            session.add_all(slots)
        return doc, slots

    return _factory
