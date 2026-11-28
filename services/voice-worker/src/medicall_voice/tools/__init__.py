"""Appointment tool schemas and execution handlers for Gemini function calling."""

from medicall_voice.tools.handlers import AppointmentToolExecutor
from medicall_voice.tools.schemas import (
    TOOL_NAMES,
    BookAppointmentInput,
    CancelAppointmentInput,
    CheckDoctorAvailabilityInput,
    build_appointment_tools_schema,
)

__all__ = [
    "TOOL_NAMES",
    "AppointmentToolExecutor",
    "BookAppointmentInput",
    "CancelAppointmentInput",
    "CheckDoctorAvailabilityInput",
    "build_appointment_tools_schema",
]
