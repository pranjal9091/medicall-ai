"""Phone number normalization and backend verification gate utilities."""

from medicall_voice.phone.coordinator import PhoneGateSnapshot, PhoneVerificationCoordinator
from medicall_voice.phone.extractor import (
    ExtractedPhoneCandidate,
    PhoneExtractionOutcome,
    caller_requests_number_change,
    classify_confirmation_utterance,
    contains_phone_repetition,
    extract_phone_candidates,
    format_digits_for_repetition,
    normalize_indian_phone_number,
)

__all__ = [
    "ExtractedPhoneCandidate",
    "PhoneExtractionOutcome",
    "PhoneGateSnapshot",
    "PhoneVerificationCoordinator",
    "caller_requests_number_change",
    "classify_confirmation_utterance",
    "contains_phone_repetition",
    "extract_phone_candidates",
    "format_digits_for_repetition",
    "normalize_indian_phone_number",
]
