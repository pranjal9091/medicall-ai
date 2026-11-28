"""Extensive tests for Indian phone normalization, PII masking, and verification state machine."""

from __future__ import annotations

import logging

import pytest

from medicall_api.db.models import PhoneVerificationState
from medicall_api.errors import (
    AmbiguousPhoneNumberError,
    InvalidPhoneNumberError,
    InvalidStateTransitionError,
)
from medicall_api.logging_utils import PhoneRedactingFilter, mask_indian_phone
from medicall_api.services.phone_service import (
    PhoneVerificationStateMachine,
    normalize_indian_phone,
)


@pytest.mark.parametrize(
    ("raw_input", "expected_e164"),
    [
        ("9876543210", "+919876543210"),
        ("6012345678", "+916012345678"),
        ("7987654321", "+917987654321"),
        ("8123456789", "+918123456789"),
        # 10-digit national number starting with "91" must NOT lose leading 91.
        ("9123456789", "+919123456789"),
        ("+919876543210", "+919876543210"),
        ("+91 98765 43210", "+919876543210"),
        ("+91-98765-43210", "+919876543210"),
        ("919876543210", "+919876543210"),
        ("91 98765 43210", "+919876543210"),
        ("91-98765-43210", "+919876543210"),
        ("98765 43210", "+919876543210"),
        ("9876-543-210", "+919876543210"),
        ("  +91  9876-543 210  ", "+919876543210"),
        (
            "nine eight seven six five four three two one zero",
            "+919876543210",
        ),
        (
            "plus nine one nine eight seven six five four three two one zero",
            "+919876543210",
        ),
        (
            "nine one nine eight seven six five four three two one zero",
            "+919876543210",
        ),
        (
            "nine eight double seven six five four three two one",
            "+919877654321",
        ),
        (
            "nine eight triple zero one two three four five",
            "+919800012345",
        ),
        (
            "nine eight seven oh one two three four five six",
            "+919870123456",
        ),
        (
            "+91 98765 four three two one zero",
            "+919876543210",
        ),
    ],
)
def test_normalize_indian_phone_valid_inputs(raw_input: str, expected_e164: str) -> None:
    normalized = normalize_indian_phone(raw_input)
    assert normalized.e164 == expected_e164
    assert normalized.masked == f"+91 ••••••{expected_e164[-4:]}"


@pytest.mark.parametrize(
    "bad_input",
    [
        "",
        "   ",
        "987654321",  # 9 digits (too short)
        "98765432101",  # 11 digits (invalid length)
        "09876543210",  # 11 digits with leading 0
        "91876543210",  # 11 digits (91 + 9 digits)
        "9198765432101",  # 13 digits (too long)
        "+91 987654321",  # +91 + 9 digits
        "+1 415 555 0199",  # non-Indian country code
        "+44 7911 123456",
        "5551234567",  # Indian mobile numbers cannot start with 5
        "1234567890",
        "91+9876543210",
        "++919876543210",
        "9999999999",  # all repeated identical digits
        "+91 88888 88888",
        "7777777777",
        "triple nine triple nine triple nine nine",
    ],
)
def test_normalize_indian_phone_rejects_invalid_and_repeated_digits(bad_input: str) -> None:
    with pytest.raises(InvalidPhoneNumberError):
        normalize_indian_phone(bad_input)


@pytest.mark.parametrize(
    "ambiguous_input",
    [
        "ninety eight seventy six fifty four thirty two ten",
        "nine eight seven twenty one zero",
        "nine eight seven wait six five four three two one zero",
        "nine eight seven or eight six five four three two one",
        "maybe nine eight seven six five four three two one zero",
        "no nine eight seven six five four three two one zero",
        "nine eight double",
        "double double seven six five four three two one",
        "triple plus nine eight seven six five four three two",
        "nine eight seven for three two one zero",
        "call nine eight seven six five four three two one zero",
    ],
)
def test_normalize_indian_phone_rejects_ambiguous_spoken_inputs(ambiguous_input: str) -> None:
    with pytest.raises(AmbiguousPhoneNumberError):
        normalize_indian_phone(ambiguous_input)


def test_verification_state_machine_full_happy_path_and_guards() -> None:
    sm = PhoneVerificationStateMachine()
    assert sm.state == PhoneVerificationState.NOT_PROVIDED
    assert not sm.is_verified

    # Cannot jump directly to repetition or caller confirmation.
    with pytest.raises(InvalidStateTransitionError):
        sm.verify_agent_repetition("Your number is +91 98765 43210")

    snap = sm.submit_spoken_number("98765 43210")
    assert snap.state == PhoneVerificationState.AWAITING_REPETITION
    assert snap.candidate_phone_e164 == "+919876543210"

    with pytest.raises(InvalidStateTransitionError):
        sm.process_caller_response("Yes")

    # Incomplete or wrong read-back must NOT advance state.
    partial = sm.verify_agent_repetition("Your number ending in 3210, is that right?")
    assert partial.state == PhoneVerificationState.AWAITING_REPETITION

    wrong_digit = sm.verify_agent_repetition("I heard +91 98765 43211, is that correct?")
    assert wrong_digit.state == PhoneVerificationState.AWAITING_REPETITION

    conflicting = sm.verify_agent_repetition("Did you say 98765 43210 or 98765 43211?")
    assert conflicting.state == PhoneVerificationState.AWAITING_REPETITION

    # Complete spoken-word or digit read-back unlocks caller confirmation stage.
    repeated = sm.verify_agent_repetition(
        "Let me repeat that back: plus nine one, nine eight seven six, "
        "five four three two one zero. Is that right?"
    )
    assert repeated.state == PhoneVerificationState.AWAITING_CALLER_CONFIRMATION

    # Ambiguous response stays in AWAITING_CALLER_CONFIRMATION.
    ambiguous = sm.process_caller_response("Maybe, hold on a second")
    assert ambiguous.ambiguous is True
    assert ambiguous.confirmed is False
    assert sm.state == PhoneVerificationState.AWAITING_CALLER_CONFIRMATION

    # Unrelated affirmative ("Yes, tomorrow morning") must NOT confirm the phone number.
    unrelated_yes = sm.process_caller_response("Yes, tomorrow morning works for Dr. Sharma")
    assert unrelated_yes.ambiguous is True
    assert unrelated_yes.confirmed is False
    assert sm.state == PhoneVerificationState.AWAITING_CALLER_CONFIRMATION

    # Explicit affirmative unlocks VERIFIED, including natural follow-on instructions (>5 words).
    outcome = sm.process_caller_response(
        "Yes, that number is correct. Go ahead and book the first available slot with Dr. Sharma."
    )
    assert outcome.confirmed is True
    assert outcome.state == PhoneVerificationState.VERIFIED
    assert sm.is_verified
    assert sm.verified_phone is not None
    assert sm.verified_phone.e164 == "+919876543210"

    # Submitting a different number revokes prior verification and requires fresh confirmation.
    reset_snap = sm.submit_spoken_number("+91 98111 22334")
    assert reset_snap.state == PhoneVerificationState.AWAITING_REPETITION
    assert not sm.is_verified


def test_verification_state_machine_rejection_flow() -> None:
    sm = PhoneVerificationStateMachine()
    sm.submit_spoken_number("9876543210")
    sm.verify_agent_repetition("Your number is 98765 43210, correct?")
    outcome = sm.process_caller_response("No, that is wrong")
    assert outcome.confirmed is False
    assert outcome.ambiguous is False
    assert outcome.state == PhoneVerificationState.REJECTED
    assert not sm.is_verified


def test_phone_redacting_log_filter() -> None:
    assert mask_indian_phone("+919876543210") == "+91 ••••••3210"
    flt = PhoneRedactingFilter()
    rec = logging.LogRecord(
        name="test",
        level=logging.INFO,
        pathname=__file__,
        lineno=1,
        msg="Caller spoke +91 9876543210 and 9811122334",
        args=(),
        exc_info=None,
    )
    assert flt.filter(rec) is True
    assert "9876543210" not in rec.getMessage()
    assert "9811122334" not in rec.getMessage()
    assert "+91 ••••••3210" in rec.getMessage()
    assert "+91 ••••••2334" in rec.getMessage()
