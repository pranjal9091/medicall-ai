"""Unit tests for spoken Indian phone extraction, coordinator, and PII redaction."""

from __future__ import annotations

import logging

import pytest

from medicall_voice.logging_utils import (
    PIIRedactingFilter,
    mask_phone_display,
    redact_phone_numbers,
    sanitize_dict,
    sanitize_text,
)
from medicall_voice.phone.extractor import (
    caller_requests_number_change,
    classify_confirmation_utterance,
    contains_phone_repetition,
    extract_phone_candidates,
    format_digits_for_repetition,
    normalize_indian_phone_number,
)


@pytest.mark.parametrize(
    ("raw_text", "expected_e164"),
    [
        ("9876543210", "+919876543210"),
        ("+919876543210", "+919876543210"),
        ("09876543210", "+919876543210"),
        ("98765 43210", "+919876543210"),
        ("+91 98765-43210", "+919876543210"),
        ("my number is nine eight seven six five four three two one zero", "+919876543210"),
        ("double nine eight eight seven seven six six five five", "+919988776655"),
        ("triple eight zero zero one two three four five", "+918880012345"),
        ("oh nine eight seven six five four three two one zero", "+919876543210"),
        ("+918123457094. +918123457094.", "+918123457094"),
        ("9876543210. 9876543210.", "+919876543210"),
        ("9 8 7 6 5, 4 3 2 1 0. 9 8 7 6 5, 4 3 2 1 0.", "+919876543210"),
        (
            "nine eight seven six five four three two one zero, "
            "nine eight seven six five four three two one zero",
            "+919876543210",
        ),
        ("+91 98765 43210, +91 98765 43210", "+919876543210"),
    ],
)
def test_extract_indian_mobile_variations(raw_text: str, expected_e164: str) -> None:
    outcome = extract_phone_candidates(raw_text)
    assert outcome.has_single_candidate is True
    assert outcome.ambiguous is False
    assert outcome.primary_candidate is not None
    assert outcome.primary_candidate.e164 == expected_e164
    assert normalize_indian_phone_number(expected_e164) is not None


@pytest.mark.parametrize(
    "utterance",
    [
        "I want an appointment on November 15, 2026 at 10 30 AM",
        "My confirmation code is MC-1234",
        "Check availability for tomorrow evening please",
        "Book slot number 42 with Dr. Sharma",
        "1234567890",
    ],
)
def test_ignore_dates_times_codes_and_invalid_prefixes(utterance: str) -> None:
    outcome = extract_phone_candidates(utterance)
    assert outcome.candidates == ()
    assert outcome.has_single_candidate is False


def test_partial_and_ambiguous_phone_detection() -> None:
    partial = extract_phone_candidates("my number starts with 98765")
    assert partial.has_single_candidate is False
    assert partial.partial_digit_sequences == ("98765",)

    multi = extract_phone_candidates("try 9876543210 or 9811122233")
    assert multi.has_single_candidate is False
    assert multi.ambiguous is True
    assert [c.e164 for c in multi.candidates] == ["+919876543210", "+919811122233"]

    paused = extract_phone_candidates("It is 98765, 43210")
    assert paused.has_single_candidate is True
    assert paused.primary_candidate is not None
    assert paused.primary_candidate.e164 == "+919876543210"


def test_agent_repetition_and_confirmation_classifiers() -> None:
    assert contains_phone_repetition(
        "Just to confirm, your number is 9 8 7 6 5, 4 3 2 1 0, is that correct?",
        "+919876543210",
    )
    assert contains_phone_repetition(
        "Repeating nine eight seven six five four three two one zero.",
        "+919876543210",
    )
    assert not contains_phone_repetition(
        "Your number is +91XXXXXX3210, is that correct?",
        "+919876543210",
    )
    assert not contains_phone_repetition(
        "Just checking, 9 8 7 6 5 4 3 2 1 1 right?",
        "+919876543210",
    )
    assert format_digits_for_repetition("+919876543210") == "98765 43210"

    assert classify_confirmation_utterance("Yes, that is correct") == "CONFIRM"
    assert classify_confirmation_utterance("Haan ji bilkul sahi hai") == "CONFIRM"
    assert (
        classify_confirmation_utterance(
            "Yes, that number is correct. Go ahead and book the first slot with Dr. Sharma."
        )
        == "CONFIRM"
    )
    assert classify_confirmation_utterance("Yes, tomorrow morning works") == "AMBIGUOUS"
    assert classify_confirmation_utterance("Yes, check Dr. Sharma's availability") == "AMBIGUOUS"
    assert classify_confirmation_utterance("No, that's wrong") == "REJECT"
    assert classify_confirmation_utterance("No, change the last digit to 5") == "REJECT"
    assert classify_confirmation_utterance("Wait, yes or maybe no") == "AMBIGUOUS"
    assert caller_requests_number_change("Actually change it to 9811122233") is True
    assert caller_requests_number_change("Change the last digit to 5") is True

    # Invalid extra digits or distinct multiple numbers must never silently discard digits.
    assert extract_phone_candidates("98765432101").candidates == ()
    assert extract_phone_candidates("9876543210123").candidates == ()
    assert extract_phone_candidates("98765432109811122233").ambiguous is True


def test_pii_phone_and_secret_sanitization() -> None:
    secrets = ("secret-eleven-xyz", "internal-tok-999")
    sample = (
        "Caller +919876543210 with key secret-eleven-xyz token=Bearer abcdef123456 "
        "on 2026-11-26T10:30:00Z uuid 550e8400-e29b-41d4-a716-446655440000"
    )
    cleaned = sanitize_text(sample, secret_values=secrets)

    assert "9876543210" not in cleaned
    assert "+91XXXXXX3210" in cleaned
    assert "secret-eleven-xyz" not in cleaned
    assert "abcdef123456" not in cleaned
    # Timestamps and UUIDs remain intact.
    assert "2026-11-26T10:30:00Z" in cleaned
    assert "550e8400-e29b-41d4-a716-446655440000" in cleaned

    masked = mask_phone_display("9876543210")
    assert masked == "+91XXXXXX3210"

    redacted_digits = redact_phone_numbers("Call me at 9 8 7 6 5 4 3 2 1 0 tomorrow")
    assert "9 8 7 6 5" not in redacted_digits
    assert "+91XXXXXX3210" in redacted_digits

    nested = sanitize_dict(
        {
            "caller_phone": "+919876543210",
            "api_key": "test-key",
            "note": "Call 98765-43210 back",
            "doctor_id": "doc-1",
        },
        secret_values=secrets,
    )
    assert nested["caller_phone"] == "+91XXXXXX3210"
    assert nested["api_key"] == "[SECRET_REDACTED]"
    assert nested["note"] == "Call +91XXXXXX3210 back"
    assert nested["doctor_id"] == "doc-1"

    rec = logging.LogRecord(
        name="medicall_voice",
        level=logging.INFO,
        pathname=__file__,
        lineno=1,
        msg="Phone %s failed with secret %s",
        args=("9876543210", "internal-tok-999"),
        exc_info=None,
    )
    assert PIIRedactingFilter(secrets).filter(rec) is True
    assert "9876543210" not in rec.msg
    assert "internal-tok-999" not in rec.msg
