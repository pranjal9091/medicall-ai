"""Indian phone number normalization and deterministic verification state machine."""

from __future__ import annotations

import re
from dataclasses import dataclass

from medicall_api.db.models import PhoneVerificationState
from medicall_api.errors import (
    AmbiguousPhoneNumberError,
    InvalidPhoneNumberError,
    InvalidStateTransitionError,
)
from medicall_api.logging_utils import mask_indian_phone
from medicall_api.schemas import PhoneVerificationSnapshot

_SINGLE_DIGIT_WORDS: dict[str, str] = {
    "zero": "0",
    "oh": "0",
    "one": "1",
    "two": "2",
    "three": "3",
    "four": "4",
    "five": "5",
    "six": "6",
    "seven": "7",
    "eight": "8",
    "nine": "9",
}

_MULTIPLIER_WORDS: dict[str, int] = {
    "double": 2,
    "triple": 3,
}

_AMBIGUOUS_COMPOUND_WORDS: frozenset[str] = frozenset(
    {
        "ten",
        "eleven",
        "twelve",
        "thirteen",
        "fourteen",
        "fifteen",
        "sixteen",
        "seventeen",
        "eighteen",
        "nineteen",
        "twenty",
        "thirty",
        "forty",
        "fifty",
        "sixty",
        "seventy",
        "eighty",
        "nine-ty",
        "ninety",
        "hundred",
        "thousand",
        "lakh",
        "crore",
    }
)

_UNCERTAINTY_OR_CORRECTION_WORDS: frozenset[str] = frozenset(
    {
        "no",
        "not",
        "wait",
        "sorry",
        "actually",
        "or",
        "maybe",
        "guess",
        "think",
        "correction",
        "wrong",
        "change",
        "instead",
        "either",
        "roughly",
        "around",
    }
)

_HOMOPHONE_WORDS: frozenset[str] = frozenset({"to", "too", "for", "won", "ate", "o"})

_AFFIRMATIVE_PHRASES: frozenset[str] = frozenset(
    {
        "yes",
        "yeah",
        "yep",
        "yup",
        "correct",
        "right",
        "confirmed",
        "confirm",
        "that is right",
        "thats right",
        "that is correct",
        "thats correct",
        "yes it is",
        "yes correct",
        "yes right",
        "yes please",
        "yes confirmed",
        "correct yes",
        "haan",
        "ji",
        "ji haan",
        "sahi hai",
        "bilkul",
    }
)

_NEGATIVE_MARKERS: frozenset[str] = frozenset(
    {
        "no",
        "nope",
        "nah",
        "wrong",
        "incorrect",
        "not",
        "change",
        "instead",
        "actually",
        "nahi",
        "galat",
    }
)
_EXPLICIT_NUMBER_CONFIRM_RE = re.compile(
    r"\b(?:correct|confirmed?|confirm|exactly|exact|sahi|bilkul|"
    r"that\s+is\s+right|that's\s+right|sounds\s+right|"
    r"my\s+number|this\s+number|that\s+number|my\s+phone|that\s+is\s+it)\b",
    re.IGNORECASE,
)
_UNRELATED_TOPIC_TOKENS: frozenset[str] = frozenset(
    {
        "tomorrow",
        "today",
        "morning",
        "afternoon",
        "evening",
        "slot",
        "slots",
        "doctor",
        "dr",
        "sharma",
        "appointment",
        "appointments",
        "availability",
        "available",
        "schedule",
        "cardiology",
        "dermatology",
        "pediatrics",
        "neurology",
        "orthopedics",
        "check",
        "fever",
        "pain",
        "headache",
    }
)

_AMBIGUOUS_CONFIRM_MARKERS: frozenset[str] = frozenset(
    {
        "maybe",
        "perhaps",
        "think",
        "guess",
        "sure",
        "wait",
        "hold",
        "second",
        "um",
        "uh",
        "or",
        "probably",
    }
)

_PUNCT_ONLY_RE = re.compile(r"^[\d\s\-+]+$")
_INDIAN_NATIONAL_RE = re.compile(r"^[6-9]\d{9}$")
_NEGATIVE_CONTRACTION_RE = re.compile(
    r"\b(?:don't|dont|cannot|can't|cant|won't|wont)\b",
    re.IGNORECASE,
)


@dataclass(frozen=True, slots=True)
class NormalizedPhone:
    """Normalized Indian phone representation."""

    e164: str
    national_number: str
    masked: str

    def spoken_digits_grouped(self) -> str:
        """Format as spaced 5-5 Indian grouping for natural voice read-back."""
        return f"+91 {self.national_number[:5]} {self.national_number[5:]}"


def _validate_national_indian_digits(national: str, *, has_country_prefix: bool) -> NormalizedPhone:
    """Validate 10-digit Indian mobile subscriber number."""
    if len(national) != 10:
        raise InvalidPhoneNumberError(
            "Indian phone number must contain exactly 10 subscriber digits.",
            details={"expected_digits": 10, "received_digits": len(national)},
        )
    if not _INDIAN_NATIONAL_RE.match(national):
        raise InvalidPhoneNumberError(
            "Indian mobile numbers must start with digits 6, 7, 8, or 9.",
            details={"has_country_prefix": has_country_prefix},
        )
    if len(set(national)) == 1:
        raise InvalidPhoneNumberError(
            "Phone number cannot consist of a single repeated digit.",
        )
    e164 = f"+91{national}"
    return NormalizedPhone(
        e164=e164,
        national_number=national,
        masked=mask_indian_phone(e164),
    )


def _normalize_numeric_string(raw: str) -> NormalizedPhone:
    """Normalize digit/space/hyphen/plus strings strictly."""
    compact = re.sub(r"[\s\-]+", "", raw.strip())
    if not compact:
        raise InvalidPhoneNumberError("Phone number cannot be empty.")

    if "+" in compact[1:] or compact.count("+") > 1:
        raise InvalidPhoneNumberError("Invalid '+' placement in phone number.")

    has_plus = compact.startswith("+")
    digits = compact[1:] if has_plus else compact
    if not digits.isdigit():
        raise InvalidPhoneNumberError("Phone number contains invalid characters.")

    if has_plus:
        if not digits.startswith("91") or len(digits) != 12:
            raise InvalidPhoneNumberError(
                "Only Indian +91 numbers with 10 subscriber digits are supported."
            )
        return _validate_national_indian_digits(digits[2:], has_country_prefix=True)

    if len(digits) == 10:
        return _validate_national_indian_digits(digits, has_country_prefix=False)
    if len(digits) == 12 and digits.startswith("91"):
        return _validate_national_indian_digits(digits[2:], has_country_prefix=True)

    raise InvalidPhoneNumberError(
        "Phone number must be 10 digits or prefixed with +91 / 91 followed by 10 digits.",
        details={"digit_count": len(digits)},
    )


def _parse_spoken_tokens(tokens: list[str]) -> tuple[bool, str]:
    """Convert strict spoken phone tokens into (has_plus, digits).

    Rejects compound number words, correction/uncertainty markers, dangling
    multipliers, and unknown words instead of guessing.
    """
    has_plus = False
    out_digits: list[str] = []
    idx = 0

    while idx < len(tokens):
        tok = tokens[idx]
        if tok == "plus" or tok == "+":
            if idx != 0 or has_plus:
                raise InvalidPhoneNumberError("Invalid position for 'plus' prefix.")
            has_plus = True
            idx += 1
            continue

        if tok in _UNCERTAINTY_OR_CORRECTION_WORDS:
            raise AmbiguousPhoneNumberError(
                "Spoken phone number contains uncertainty or correction language; "
                "please repeat clearly.",
                details={"token": tok},
            )

        if tok in _AMBIGUOUS_COMPOUND_WORDS:
            raise AmbiguousPhoneNumberError(
                "Spoken phone number uses multi-digit compound words; please speak digit by digit.",
                details={"token": tok},
            )

        if tok in _HOMOPHONE_WORDS:
            raise AmbiguousPhoneNumberError(
                "Spoken phone number contains an ambiguous word token.",
                details={"token": tok},
            )

        if tok in _MULTIPLIER_WORDS:
            repeat_count = _MULTIPLIER_WORDS[tok]
            if idx + 1 >= len(tokens):
                raise AmbiguousPhoneNumberError(
                    f"Spoken multiplier '{tok}' is missing its target digit."
                )
            next_tok = tokens[idx + 1]
            if next_tok in _SINGLE_DIGIT_WORDS:
                digit = _SINGLE_DIGIT_WORDS[next_tok]
            elif len(next_tok) == 1 and next_tok.isdigit():
                digit = next_tok
            else:
                raise AmbiguousPhoneNumberError(
                    f"Spoken multiplier '{tok}' must be followed by a single digit.",
                    details={"next_token": next_tok},
                )
            out_digits.extend(digit * repeat_count)
            idx += 2
            continue

        if tok in _SINGLE_DIGIT_WORDS:
            out_digits.append(_SINGLE_DIGIT_WORDS[tok])
            idx += 1
            continue

        if tok.isdigit():
            out_digits.extend(tok)
            idx += 1
            continue

        if tok.startswith("+") and tok[1:].isdigit():
            if idx != 0 or has_plus:
                raise InvalidPhoneNumberError("Invalid '+' prefix inside spoken number.")
            has_plus = True
            out_digits.extend(tok[1:])
            idx += 1
            continue

        raise AmbiguousPhoneNumberError(
            "Unrecognized spoken token inside phone number input.",
            details={"token": tok},
        )

    return has_plus, "".join(out_digits)


def normalize_indian_phone(raw_input: str) -> NormalizedPhone:
    """Normalize a written or spoken Indian mobile phone number into E.164 (+91XXXXXXXXXX).

    Supports:
    - 10-digit numbers (e.g., 9876543210, 98765 43210, 98765-43210)
    - +91 prefixed numbers (+91 98765 43210, +91-9876543210)
    - 91 prefixed numbers (919876543210, 91 98765-43210)
    - Strict spoken digit/multiplier transcripts (e.g., "nine eight double seven ...")

    Rejects invalid lengths, non-[6-9] mobile prefixes, single-digit repeats (9999999999),
    other country codes, and ambiguous spoken transcripts.
    """
    if not isinstance(raw_input, str):
        raise InvalidPhoneNumberError("Phone number must be a string.")

    cleaned = raw_input.strip()
    if not cleaned:
        raise InvalidPhoneNumberError("Phone number cannot be empty.")

    if _PUNCT_ONLY_RE.match(cleaned):
        return _normalize_numeric_string(cleaned)

    normalized_text = re.sub(r"[,.;:!?()]+", " ", cleaned.lower())
    normalized_text = normalized_text.replace("-", " ")
    tokens = [tok for tok in normalized_text.split() if tok]
    if not tokens:
        raise InvalidPhoneNumberError("Phone number cannot be empty.")

    has_plus, digits = _parse_spoken_tokens(tokens)
    rebuilt = f"+{digits}" if has_plus else digits
    return _normalize_numeric_string(rebuilt)


def extract_phone_candidates_from_utterance(text: str) -> list[NormalizedPhone]:
    """Extract unambiguous Indian phone numbers embedded in an agent read-back utterance."""
    if not text or not text.strip():
        return []

    lowered = re.sub(r"[,.;:!?()]+", " ", text.lower())
    # Split into runs of phone-like tokens (digits, +, spoken digits, double/triple, hyphens).
    raw_tokens = [t for t in lowered.replace("-", " ").split() if t]
    allowed_words = set(_SINGLE_DIGIT_WORDS.keys()) | set(_MULTIPLIER_WORDS.keys()) | {"plus"}

    runs: list[list[str]] = []
    current: list[str] = []
    for tok in raw_tokens:
        is_phone_tok = (
            tok in allowed_words or tok.isdigit() or (tok.startswith("+") and tok[1:].isdigit())
        )
        if is_phone_tok:
            current.append(tok)
        elif current:
            runs.append(current)
            current = []
    if current:
        runs.append(current)

    found: list[NormalizedPhone] = []
    for run in runs:
        try:
            has_plus, digits = _parse_spoken_tokens(run)
            rebuilt = f"+{digits}" if has_plus else digits
            found.append(_normalize_numeric_string(rebuilt))
        except (InvalidPhoneNumberError, AmbiguousPhoneNumberError):
            continue
    return found


@dataclass(frozen=True, slots=True)
class CallerConfirmationOutcome:
    """Result of evaluating a caller response during AWAITING_CALLER_CONFIRMATION."""

    state: PhoneVerificationState
    confirmed: bool
    ambiguous: bool
    reason: str


class PhoneVerificationStateMachine:
    """Deterministic phone verification state machine for a single call session.

    LLM tools must never set verification directly; transitions occur strictly via
    spoken number submission, complete read-back validation, and explicit caller
    confirmation.
    """

    def __init__(
        self,
        *,
        state: PhoneVerificationState = PhoneVerificationState.NOT_PROVIDED,
        candidate_phone: NormalizedPhone | None = None,
        verified_phone: NormalizedPhone | None = None,
    ) -> None:
        self._state = state
        self._candidate = candidate_phone
        self._verified = verified_phone

    @property
    def state(self) -> PhoneVerificationState:
        return self._state

    @property
    def candidate_phone(self) -> NormalizedPhone | None:
        return self._candidate

    @property
    def verified_phone(self) -> NormalizedPhone | None:
        return self._verified

    @property
    def is_verified(self) -> bool:
        return self._state == PhoneVerificationState.VERIFIED and self._verified is not None

    def snapshot(self, message: str = "") -> PhoneVerificationSnapshot:
        return PhoneVerificationSnapshot(
            state=self._state,
            candidate_phone_e164=self._candidate.e164 if self._candidate else None,
            candidate_phone_masked=self._candidate.masked if self._candidate else None,
            verified_phone_e164=self._verified.e164 if self._verified else None,
            verified_phone_masked=self._verified.masked if self._verified else None,
            message=message,
        )

    def submit_spoken_number(self, raw_phone_input: str) -> PhoneVerificationSnapshot:
        """Accept a spoken phone input, normalize it, and require full agent repetition.

        Submitting a new number at any point invalidates prior verification until the
        new complete number is repeated and explicitly confirmed.
        """
        normalized = normalize_indian_phone(raw_phone_input)
        self._candidate = normalized
        self._verified = None
        self._state = PhoneVerificationState.AWAITING_REPETITION
        return self.snapshot(
            f"Phone number normalized to {normalized.masked}; awaiting full agent read-back."
        )

    def verify_agent_repetition(self, agent_spoken_text: str) -> PhoneVerificationSnapshot:
        """Verify that the agent read back the complete candidate phone number accurately."""
        if self._state != PhoneVerificationState.AWAITING_REPETITION or self._candidate is None:
            raise InvalidStateTransitionError(
                f"Cannot verify agent repetition from state '{self._state}'."
            )

        candidates = extract_phone_candidates_from_utterance(agent_spoken_text)
        unique_e164 = {c.e164 for c in candidates}

        if len(unique_e164) != 1 or self._candidate.e164 not in unique_e164:
            # Stay in AWAITING_REPETITION; do NOT allow partial or mismatched repetition.
            return self.snapshot(
                "Agent utterance did not unambiguously repeat the complete candidate phone number."
            )

        self._state = PhoneVerificationState.AWAITING_CALLER_CONFIRMATION
        return self.snapshot(
            "Complete phone number repeated by agent; awaiting explicit caller confirmation."
        )

    def process_caller_response(self, caller_utterance: str) -> CallerConfirmationOutcome:
        """Evaluate caller response after the agent repeated the complete phone number."""
        if (
            self._state != PhoneVerificationState.AWAITING_CALLER_CONFIRMATION
            or self._candidate is None
        ):
            raise InvalidStateTransitionError(
                f"Cannot process caller confirmation from state '{self._state}'."
            )

        cleaned = re.sub(r"[^\w\s]", " ", caller_utterance.lower())
        tokens = [t for t in cleaned.split() if t]
        phrase = " ".join(tokens)

        if not tokens:
            return CallerConfirmationOutcome(
                state=self._state,
                confirmed=False,
                ambiguous=True,
                reason="Empty confirmation response; please ask caller to confirm clearly.",
            )

        has_negative = any(t in _NEGATIVE_MARKERS for t in tokens) or bool(
            _NEGATIVE_CONTRACTION_RE.search(caller_utterance)
        )
        has_ambiguous = any(t in _AMBIGUOUS_CONFIRM_MARKERS for t in tokens)
        affirmative_words = {
            "yes",
            "yeah",
            "yep",
            "yup",
            "correct",
            "confirmed",
            "haan",
            "ji",
        }
        has_explicit_phrase = phrase in _AFFIRMATIVE_PHRASES or bool(
            _EXPLICIT_NUMBER_CONFIRM_RE.search(caller_utterance)
        )
        has_short_direct_yes = (
            any(t in affirmative_words for t in tokens)
            and len(tokens) <= 3
            and not any(t in _UNRELATED_TOPIC_TOKENS for t in tokens)
        )
        has_affirmative = (
            (has_explicit_phrase or has_short_direct_yes) and not has_negative and not has_ambiguous
        )

        if has_negative and not has_ambiguous:
            self._state = PhoneVerificationState.REJECTED
            self._verified = None
            return CallerConfirmationOutcome(
                state=self._state,
                confirmed=False,
                ambiguous=False,
                reason="Caller rejected or requested correction of the repeated phone number.",
            )

        if has_affirmative and not has_negative and not has_ambiguous:
            self._state = PhoneVerificationState.VERIFIED
            self._verified = self._candidate
            return CallerConfirmationOutcome(
                state=self._state,
                confirmed=True,
                ambiguous=False,
                reason="Caller explicitly confirmed the complete phone number.",
            )

        return CallerConfirmationOutcome(
            state=self._state,
            confirmed=False,
            ambiguous=True,
            reason="Caller response was ambiguous; agent must ask again for explicit yes/no.",
        )

    def reset(self) -> PhoneVerificationSnapshot:
        """Reset verification state completely."""
        self._state = PhoneVerificationState.NOT_PROVIDED
        self._candidate = None
        self._verified = None
        return self.snapshot("Phone verification state reset.")
