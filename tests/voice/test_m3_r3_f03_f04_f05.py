"""Adversarial regression test suite for M3 Remediation Round 3 (F-03, F-04, F-05).

Validates:
- F-03: Spoken phone extraction homophone isolation ('for', 'won', 'ate'),
  no greedy cross-prose concatenation, and verified number replacement/deadlock release.
- F-04: Multi-vector PII redaction across standard, comma-separated, interim 6-9 digit,
  and spoken phone sequences, plus Loguru stderr sink patcher and exception masking.
- F-05: macOS editable package import and .pth UF_HIDDEN attribute cleanliness.
"""

from __future__ import annotations

import io
import stat
from pathlib import Path
from typing import Any

import httpx
import pytest
from loguru import logger
from sqlalchemy import select

from medicall_api.db.models import Doctor, DoctorSlot, SlotStatus
from medicall_voice.clients.backend_client import BackendApiClient
from medicall_voice.config import VoiceWorkerSettings
from medicall_voice.logging_utils import (
    install_loguru_pii_filter,
    redact_phone_numbers,
    sanitize_dict,
)
from medicall_voice.phone.coordinator import PhoneVerificationCoordinator
from medicall_voice.phone.extractor import extract_phone_candidates
from medicall_voice.tools.handlers import AppointmentToolExecutor

# ---------------------------------------------------------------------------
# F-03: Homophone Isolation & Spoken Extraction Tests
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("utterance", "expected_e164"),
    [
        ("Can you check for 9876543210", "+919876543210"),
        ("My number is 9876543210 for booking with Dr Sharma", "+919876543210"),
        ("I won with 9876543210", "+919876543210"),
        ("I ate with 9876543210", "+919876543210"),
        ("Check for 9876543210 for appointment please", "+919876543210"),
        ("Call 9876543210 won time", "+919876543210"),
        ("Registered for 9876543210 right now", "+919876543210"),
    ],
)
def test_f03_homophones_near_standalone_digits_not_polluted(
    utterance: str, expected_e164: str
) -> None:
    """Words such as 'for', 'won', 'ate' adjacent to numbers must not corrupt extraction."""
    outcome = extract_phone_candidates(utterance)
    assert outcome.has_single_candidate is True
    assert outcome.primary_candidate is not None
    assert outcome.primary_candidate.e164 == expected_e164


@pytest.mark.parametrize(
    ("utterance", "expected_e164"),
    [
        ("nine eight seven six five for three two won zero", "+919876543210"),
        ("nine eight double for six five four three two one", "+919844654321"),
        ("nine eight seven six five ate three two one zero", "+919876583210"),
        ("triple ate zero zero one two three four five", "+918880012345"),
        ("nine eight seven six five four three two one zero", "+919876543210"),
    ],
)
def test_f03_genuine_spoken_digit_sequences_with_homophones(
    utterance: str, expected_e164: str
) -> None:
    """Genuine spoken digit word sequences with homophones must decode accurately."""
    outcome = extract_phone_candidates(utterance)
    assert outcome.has_single_candidate is True
    assert outcome.primary_candidate is not None
    assert outcome.primary_candidate.e164 == expected_e164


def test_f03_no_greedy_concatenation_across_conversational_prose() -> None:
    """Conversational prose fragments must not be greedily concatenated into phone candidates."""
    outcome = extract_phone_candidates("from 8000 to 123456")
    assert outcome.candidates == ()
    assert outcome.has_single_candidate is False
    # Preserves ambiguity rather than guessing
    assert outcome.ambiguous is True

    outcome2 = extract_phone_candidates("room 8000 at 123456")
    assert outcome2.candidates == ()
    assert outcome2.has_single_candidate is False


# ---------------------------------------------------------------------------
# F-03: Verified Number Replacement & State Machine Tests
# ---------------------------------------------------------------------------


async def _setup_verified_call(
    real_api_backend: dict[str, Any],
    initial_phone: str = "9876543210",
) -> tuple[BackendApiClient, PhoneVerificationCoordinator, AppointmentToolExecutor, str, str, str]:
    http_client: httpx.AsyncClient = real_api_backend["http_client"]
    api_app = real_api_backend["api_app"]
    api_settings = real_api_backend["api_settings"]
    client = BackendApiClient(
        VoiceWorkerSettings(
            app_env="test",
            backend_api_base_url=str(http_client.base_url),
            internal_service_token=api_settings.internal_service_token,
            allow_mock_providers=True,
        ),
        client=http_client,
    )
    session_factory = api_app.state.session_factory

    async with session_factory() as db:
        doctors = (await db.execute(select(Doctor).order_by(Doctor.full_name))).scalars().all()
        assert doctors
        doctor = doctors[0]
        slots = (
            (
                await db.execute(
                    select(DoctorSlot)
                    .where(
                        DoctorSlot.doctor_id == doctor.id, DoctorSlot.status == SlotStatus.AVAILABLE
                    )
                    .order_by(DoctorSlot.start_at_utc)
                )
            )
            .scalars()
            .all()
        )
        assert len(slots) >= 2
        slot = slots[0]

    call = await client.create_call()
    phone = PhoneVerificationCoordinator(call_id=call.id, backend_client=client)
    await phone.handle_caller_utterance(f"My phone number is {initial_phone}")
    await phone.handle_agent_utterance(f"Repeating: +91 {initial_phone}. Is that correct?")
    await phone.handle_caller_utterance("Yes, that is correct")
    assert phone.is_confirmed is True
    assert phone.verified_phone_e164 == f"+91{initial_phone}"

    executor = AppointmentToolExecutor(
        call_id=call.id,
        backend_client=client,
        phone_coordinator=phone,
    )
    return client, phone, executor, doctor.id, slot.id, call.id


@pytest.mark.asyncio
async def test_f03_verified_caller_valid_number_change_resets_and_blocks_booking(
    real_api_backend: dict[str, Any],
) -> None:
    """Supplying a new 10-digit number while VERIFIED must reset and block booking."""
    _client, phone, executor, doctor_id, slot_id, _ = await _setup_verified_call(
        real_api_backend, initial_phone="9876543210"
    )

    # 1. Caller clearly supplies a different valid 10-digit number without explicit hint words.
    snapshot = await phone.handle_caller_utterance("Please book under 9811122233")
    assert snapshot.verification_status == "AWAITING_REPETITION"
    assert snapshot.phone_confirmed is False
    assert snapshot.verified_phone_e164 is None
    assert snapshot.candidate_phone_e164 == "+919811122233"
    assert phone.is_confirmed is False

    # 2. Mutating tool call (book_appointment) MUST fail closed with PHONE_CONFIRMATION_REQUIRED.
    blocked = await executor.execute_book_appointment(
        arguments={
            "caller_phone": "9811122233",
            "doctor_id": doctor_id,
            "slot_id": slot_id,
            "patient_name": "Rohan Verma",
            "reason_for_visit": "General consultation",
        },
        tool_call_id="tc-blocked-new-phone",
    )
    assert blocked["ok"] is False
    assert blocked["error_code"] == "PHONE_CONFIRMATION_REQUIRED"

    # 3. Agent repeats the new number.
    rep_snap = await phone.handle_agent_utterance(
        "Let me confirm your new mobile number: 98111 22233. Is that right?"
    )
    assert rep_snap.verification_status == "AWAITING_CALLER_CONFIRMATION"

    # 4. Caller confirms the new number.
    conf_snap = await phone.handle_caller_utterance("Yes, that is right")
    assert conf_snap.verification_status == "VERIFIED"
    assert conf_snap.phone_confirmed is True
    assert conf_snap.verified_phone_e164 == "+919811122233"
    assert phone.is_confirmed is True

    # 5. Now booking succeeds with the newly verified phone number.
    booked = await executor.execute_book_appointment(
        arguments={
            "caller_phone": "9811122233",
            "doctor_id": doctor_id,
            "slot_id": slot_id,
            "patient_name": "Rohan Verma",
            "reason_for_visit": "General consultation",
        },
        tool_call_id="tc-booked-new-phone",
    )
    assert booked["ok"] is True
    assert booked["status"] == "BOOKED"
    assert booked["appointment"]["caller_phone_masked"].endswith("2233")


@pytest.mark.asyncio
async def test_f03_verified_caller_partial_number_does_not_replace_verified_number(
    real_api_backend: dict[str, Any],
) -> None:
    """A partial number spoken while VERIFIED must not replace or destroy verified state."""
    _, phone, _, _, _, _ = await _setup_verified_call(real_api_backend, initial_phone="9876543210")

    # Caller speaks partial digits
    snapshot = await phone.handle_caller_utterance("Actually my number is 98111")
    # Verified state is retained; partial number does not replace verified number
    assert snapshot.verification_status == "VERIFIED"
    assert snapshot.phone_confirmed is True
    assert snapshot.verified_phone_e164 == "+919876543210"
    assert phone.is_confirmed is True


@pytest.mark.asyncio
async def test_f03_verified_caller_explicit_rejection_clears_verified_state(
    real_api_backend: dict[str, Any],
) -> None:
    """Explicit rejection/correction while VERIFIED must clear verified state to NOT_PROVIDED."""
    _, phone, _, _, _, _ = await _setup_verified_call(real_api_backend, initial_phone="9876543210")

    snapshot = await phone.handle_caller_utterance("No, that is the wrong number, change it")
    assert snapshot.verification_status in {"NOT_PROVIDED", "REJECTED"}
    assert snapshot.phone_confirmed is False
    assert snapshot.verified_phone_e164 is None
    assert phone.is_confirmed is False


@pytest.mark.asyncio
async def test_f03_older_async_response_cannot_overwrite_newer_state(
    real_api_backend: dict[str, Any],
) -> None:
    """An obsolete turn token must never overwrite newer verification state."""
    _, phone, _, _, _, _ = await _setup_verified_call(real_api_backend, initial_phone="9876543210")

    # Begin a turn, then change number
    old_token = phone.begin_caller_turn()
    await phone.handle_caller_utterance("Please change to 9811122233")
    assert phone.snapshot.candidate_phone_e164 == "+919811122233"

    # Simulate an obsolete result arriving with old_token
    from medicall_voice.clients.backend_client import PhoneVerificationResult

    stale_res = PhoneVerificationResult(
        call_id=phone._call_id,
        verification_status="VERIFIED",
        phone_confirmed=True,
        caller_phone_masked="+91XXXXXX3210",
        ambiguous=False,
        message="Stale response",
    )
    applied = phone._apply_backend_result(
        stale_res, candidate_e164="+919876543210", turn_token=old_token
    )
    assert applied is False
    # Candidate remains the new number
    assert phone.snapshot.candidate_phone_e164 == "+919811122233"


@pytest.mark.asyncio
async def test_f03_complete_phone_regression_matrix(
    real_api_backend: dict[str, Any],
) -> None:
    """Verify multi-chunk, repeated +91, digit correction, unrelated affirmative, and gates."""
    client, _phone_ok, _exec_ok, doctor_id, slot_id, _ = await _setup_verified_call(
        real_api_backend, initial_phone="9876543210"
    )
    call = await client.create_call()
    phone = PhoneVerificationCoordinator(call_id=call.id, backend_client=client)
    executor = AppointmentToolExecutor(
        call_id=call.id,
        backend_client=client,
        phone_coordinator=phone,
    )

    # 1. Partial/incomplete digits must stay in NOT_PROVIDED and block booking/cancellation.
    partial_snap = await phone.handle_caller_utterance("It starts with 98765")
    assert partial_snap.verification_status == "NOT_PROVIDED"
    assert partial_snap.phone_confirmed is False
    pre_book = await executor.execute_book_appointment(
        arguments={
            "doctor_id": doctor_id,
            "slot_id": slot_id,
            "caller_phone": "+919876543210",
            "patient_name": "Pre Confirm Patient",
        },
        tool_call_id="reg-pre-book",
    )
    assert pre_book["ok"] is False
    assert pre_book["error_code"] == "PHONE_CONFIRMATION_REQUIRED"

    pre_cancel = await executor.execute_cancel_appointment(
        arguments={"caller_phone": "+919876543210"},
        tool_call_id="reg-pre-cancel",
    )
    assert pre_cancel["ok"] is False
    assert pre_cancel["error_code"] == "PHONE_CONFIRMATION_REQUIRED"

    # 2. Spoken across chunks / repeated +91 -> single canonical E.164 -> AWAITING_REPETITION.
    snap_repeat = await phone.handle_caller_utterance("+91 98765, 43210. +91 98765 43210.")
    assert snap_repeat.verification_status == "AWAITING_REPETITION"
    assert snap_repeat.candidate_phone_e164 == "+919876543210"

    # 3. Booking STILL rejected in AWAITING_REPETITION before read-back & confirmation.
    mid_book = await executor.execute_book_appointment(
        arguments={
            "doctor_id": doctor_id,
            "slot_id": slot_id,
            "caller_phone": "+919876543210",
        },
        tool_call_id="reg-mid-book",
    )
    assert mid_book["ok"] is False
    assert mid_book["error_code"] == "PHONE_CONFIRMATION_REQUIRED"

    # 4. Complete read-back moves to AWAITING_CALLER_CONFIRMATION.
    snap_wait = await phone.handle_agent_utterance(
        "Just to confirm, your number is 9 8 7 6 5, 4 3 2 1 0, is that correct?"
    )
    assert snap_wait.verification_status == "AWAITING_CALLER_CONFIRMATION"

    # 5. Unrelated affirmative MUST NOT confirm the number.
    snap_unrelated = await phone.handle_caller_utterance("Yes, tomorrow morning works for me")
    assert snap_unrelated.verification_status == "AWAITING_CALLER_CONFIRMATION"
    assert snap_unrelated.phone_confirmed is False

    # 6. Negative / single-digit correction -> REJECTED; corrected full number restarts cycle.
    snap_neg = await phone.handle_caller_utterance("No, change the last digit to 1")
    assert snap_neg.verification_status == "REJECTED"
    assert snap_neg.phone_confirmed is False

    snap_corr = await phone.handle_caller_utterance("It is 9 8 7 6 5, 4 3 2 1 1")
    assert snap_corr.verification_status == "AWAITING_REPETITION"
    assert snap_corr.candidate_phone_e164 == "+919876543211"

    await phone.handle_agent_utterance("Got it, repeating 9 8 7 6 5, 4 3 2 1 1, is that correct?")
    assert phone.snapshot.verification_status == "AWAITING_CALLER_CONFIRMATION"

    # 7. Explicit multi-word affirmative unlocks VERIFIED and permits booking & cancellation.
    snap_conf = await phone.handle_caller_utterance(
        "Yes, that number is correct. Go ahead and book the appointment."
    )
    assert snap_conf.verification_status == "VERIFIED"
    assert snap_conf.phone_confirmed is True
    assert snap_conf.verified_phone_e164 == "+919876543211"

    booked = await executor.execute_book_appointment(
        arguments={
            "doctor_id": doctor_id,
            "slot_id": slot_id,
            "caller_phone": "+919876543211",
            "patient_name": "Regression Verified Patient",
        },
        tool_call_id="reg-book-ok",
    )
    assert booked["ok"] is True
    assert booked["status"] == "BOOKED"

    cancelled = await executor.execute_cancel_appointment(
        arguments={
            "appointment_id": booked["appointment"]["id"],
            "caller_phone": "+919876543211",
            "cancellation_reason": "Regression test cleanup",
        },
        tool_call_id="reg-cancel-ok",
    )
    assert cancelled["ok"] is True
    assert cancelled["status"] == "CANCELLED"


# ---------------------------------------------------------------------------
# F-04: Multi-Vector PII Redaction & Loguru Sink Tests
# ---------------------------------------------------------------------------


def test_f04_standard_comma_separated_and_interim_numeric_redaction() -> None:
    """All standard formats, comma splits, and 6-9 digit interim numbers must be redacted."""
    # Standard format
    assert redact_phone_numbers("Call +919876543210 now") == "Call +91XXXXXX3210 now"
    assert redact_phone_numbers("Phone: 09876543210.") == "Phone: +91XXXXXX3210."
    assert redact_phone_numbers("Mobile 98765-43210") == "Mobile +91XXXXXX3210"

    # Comma-separated formats
    assert redact_phone_numbers("Heard 98765, 43210 in audio") == "Heard +91XXXXXX3210 in audio"
    assert redact_phone_numbers("Prefix +91, 98765, 43210 ok") == "Prefix +91XXXXXX3210 ok"
    assert redact_phone_numbers("Spaced +91 98765, 43210") == "Spaced +91XXXXXX3210"

    # Interim 6-9 digit numbers
    assert redact_phone_numbers("Interim 9-digit: 987654321") == "Interim 9-digit: +91XXXXXX4321"
    assert redact_phone_numbers("Interim 8-digit: 98765432") == "Interim 8-digit: +91XXXXXX5432"
    assert redact_phone_numbers("Interim 6-digit: 987654") == "Interim 6-digit: +91XXXXXX7654"

    # Non-phones must be preserved
    assert redact_phone_numbers("Date: 2026-03-01") == "Date: 2026-03-01"
    assert redact_phone_numbers("Slot 10:30") == "Slot 10:30"


def test_f04_spoken_word_phone_sequences_redaction() -> None:
    """Spoken word sequences (full and interim) must be redacted."""
    full_spoken = "My number is nine eight seven six five four three two one zero please"
    assert redact_phone_numbers(full_spoken) == "My number is +91XXXXXX3210 please"

    interim_spoken = "Caller spoke nine eight seven six five four so far"
    assert redact_phone_numbers(interim_spoken) == "Caller spoke +91XXXXXX7654 so far"

    multiplier_spoken = "I said double nine eight eight seven seven six six five five"
    assert redact_phone_numbers(multiplier_spoken) == "I said +91XXXXXX6655"


def test_f04_loguru_sink_and_patcher_sanitizes_tool_args_and_exceptions() -> None:
    """Loguru sink patcher must sanitize rendered tool args and exception tracebacks."""
    buf = io.StringIO()
    install_loguru_pii_filter(level="DEBUG", secret_values=["live-secret-token-777"], sink=buf)

    # 1. Log structured function call arguments containing phone and API key
    logger.info(
        'Calling tool book_appointment with arguments: {"caller_phone": "+919876543210", '
        '"token": "live-secret-token-777", "patient_name": "Sunita Rao"}'
    )

    # 2. Log an exception with phone in message
    try:
        raise RuntimeError("API failure for phone +919876543210 on booking")
    except RuntimeError:
        logger.exception("Failed booking attempt with caller_phone=+919876543210")

    output = buf.getvalue()
    # Phone numbers and secrets MUST NOT appear unmasked
    assert "+919876543210" not in output
    assert "9876543210" not in output
    assert "live-secret-token-777" not in output
    # Masked values and non-sensitive information MUST be preserved
    assert "+91XXXXXX3210" in output
    assert "[SECRET_REDACTED]" in output
    assert "Sunita Rao" in output


def test_f04_structured_dict_and_value_sanitization() -> None:
    """Nested dictionaries and scalar values must be sanitized cleanly."""
    payload = {
        "caller_phone": "+919876543210",
        "nested": {
            "patient_phone": "9811122233",
            "api_key": "secret-xyz",
            "doctor": "Dr. Sharma",
        },
        "transcript": "Caller said nine eight seven six five four three two one zero",
    }
    sanitized = sanitize_dict(payload, secret_values=["secret-xyz"])
    assert sanitized["caller_phone"] == "+91XXXXXX3210"
    assert sanitized["nested"]["patient_phone"] == "+91XXXXXX2233"
    assert sanitized["nested"]["api_key"] == "[SECRET_REDACTED]"
    assert sanitized["nested"]["doctor"] == "Dr. Sharma"
    assert "+91XXXXXX3210" in sanitized["transcript"]
    assert "9876543210" not in sanitized["transcript"]


# ---------------------------------------------------------------------------
# F-05: macOS Packaging & UF_HIDDEN Integrity Tests
# ---------------------------------------------------------------------------


def test_f05_packaging_and_pth_flag_integrity() -> None:
    """Site-packages .pth files must not carry the macOS UF_HIDDEN attribute."""
    import site

    site_dirs = site.getsitepackages()
    assert site_dirs, "No site-packages directories found"

    checked_pth_count = 0
    for sdir in site_dirs:
        p = Path(sdir)
        if not p.is_dir():
            continue
        for pth in p.glob("*medicall*.pth"):
            checked_pth_count += 1
            st = pth.stat()
            # If st_flags is present (BSD/Darwin), UF_HIDDEN must be 0
            st_flags = getattr(st, "st_flags", 0)
            uf_hidden = getattr(stat, "UF_HIDDEN", 0x8000)
            assert (st_flags & uf_hidden) == 0, (
                f"{pth} has UF_HIDDEN set! Python will skip it in site.py"
            )

    assert checked_pth_count >= 1, "At least one medicall .pth file should exist in site-packages"
