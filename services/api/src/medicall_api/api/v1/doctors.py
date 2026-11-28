"""Doctor directory and availability REST endpoints."""

from __future__ import annotations

from datetime import date
from typing import Literal

from fastapi import APIRouter, Depends, Query

from medicall_api.dependencies import get_availability_service, get_query_service
from medicall_api.schemas import (
    AvailabilityQuery,
    AvailabilityResult,
    DoctorDetailResponse,
    DoctorListResponse,
)
from medicall_api.services.availability_service import AvailabilityService
from medicall_api.services.query_service import QueryService

router = APIRouter(prefix="/api/v1/doctors", tags=["doctors"])


@router.get("", response_model=DoctorListResponse)
async def list_doctors(
    name: str | None = Query(default=None, max_length=120),
    specialty: str | None = Query(default=None, max_length=120),
    available_date: date | None = Query(default=None),
    is_active: bool | None = Query(default=True),
    limit: int = Query(default=20, ge=1, le=100),
    offset: int = Query(default=0, ge=0),
    query_service: QueryService = Depends(get_query_service),
) -> DoctorListResponse:
    """List doctors with optional name, specialty, availability date, and pagination."""
    return await query_service.list_doctors(
        name=name,
        specialty=specialty,
        available_date=available_date,
        is_active=is_active,
        limit=limit,
        offset=offset,
    )


@router.get("/{doctor_id}", response_model=DoctorDetailResponse)
async def get_doctor(
    doctor_id: str,
    query_service: QueryService = Depends(get_query_service),
) -> DoctorDetailResponse:
    """Retrieve structured doctor metadata and upcoming available slots."""
    return await query_service.get_doctor_detail(doctor_id)


@router.get("/{doctor_id}/availability", response_model=AvailabilityResult)
async def get_doctor_availability(
    doctor_id: str,
    preferred_date: date | None = Query(default=None),
    time_of_day: Literal["morning", "afternoon", "evening", "any"] = Query(default="any"),
    limit: int = Query(default=5, ge=1, le=20),
    availability_service: AvailabilityService = Depends(get_availability_service),
) -> AvailabilityResult:
    """Retrieve genuinely available slots for a specific doctor."""
    return await availability_service.check_doctor_availability(
        AvailabilityQuery(
            doctor_id=doctor_id,
            preferred_date=preferred_date,
            time_of_day=time_of_day,
            limit=limit,
        )
    )
