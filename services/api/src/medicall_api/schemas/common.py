"""Common pagination, health, readiness, and overview schemas."""

from __future__ import annotations

from datetime import datetime
from typing import Literal

from pydantic import BaseModel, Field


class PaginationMeta(BaseModel):
    total: int = Field(ge=0)
    limit: int = Field(ge=1)
    offset: int = Field(ge=0)


class HealthDatabaseStatus(BaseModel):
    connected: bool
    dialect: str
    journal_mode: str | None = None
    foreign_keys_enabled: bool | None = None


class HealthResponse(BaseModel):
    status: Literal["ok", "degraded"]
    service: str
    database: HealthDatabaseStatus
    config: dict[str, bool | str]


class ProcessHealthResponse(BaseModel):
    status: Literal["ok"] = "ok"
    service: str
    version: str
    timestamp_utc: datetime


class ReadinessResponse(BaseModel):
    status: Literal["ready", "not_ready"]
    service: str
    database: HealthDatabaseStatus
    websocket_connections: int = Field(ge=0)
    config: dict[str, bool | str]


class OverviewMetricsResponse(BaseModel):
    total_appointments: int = Field(ge=0)
    confirmed_appointments: int = Field(ge=0)
    cancelled_appointments: int = Field(ge=0)
    todays_appointments: int = Field(ge=0)
    active_calls: int = Field(ge=0)
    completed_calls: int = Field(ge=0)
    failed_calls: int = Field(ge=0)
    generated_at_utc: datetime
