"""Spoken Indian mobile number extraction, normalization, and repetition checks."""

from __future__ import annotations

import re
from dataclasses import dataclass

_STANDARD_DIGIT_WORDS: dict[str, str] = {
    "0": "0",
    "zero": "0",
    "oh": "0",
    "1": "1",
    "one": "1",
    "2": "2",
    "two": "2",
    "3": "3",
    "three": "3",
    "4": "4",
    "four": "4",
    "5": "5",
    "five": "5",
    "6": "6",
    "six": "6",
    "7": "7",
    "seven": "7",
    "8": "8",
    "eight": "8",
    "9": "9",
    "nine": "9",
    "niner": "9",
}

_HOMOPHONE_WORDS: dict[str, str] = {
    "for": "4",
    "won": "1",
    "ate": "8",
    "o": "0",
}

_SPOKEN_DIGIT_WORDS: dict[str, str] = {
    **_STANDARD_DIGIT_WORDS,
    **_HOMOPHONE_WORDS,
}

_MULTIPLIERS: dict[str, int] = {
    "double": 2,
    "triple": 3,
}

_PLUS_WORDS = frozenset({"plus", "+"})

# Markers indicating a number token is likely a date, time, or reference rather than a phone.
_NON_PHONE_CONTEXT_PREFIXES = frozenset(
    {
        "at",
        "on",
        "am",
        "pm",
        "year",
        "code",
        "reference",
        "ref",
        "confirmation",
        "appointment",
        "slot",
        "room",
        "january",
        "february",
        "march",
        "april",
        "may",
        "june",
        "july",
        "august",
        "september",
        "october",
        "november",
        "december",
    }
)

_AFFIRMATIVE_PATTERNS = re.compile(
    r"\b(?:yes|yeah|yep|yup|correct|right|confirmed?|confirm|affirmative|exactly|"
    r"that\s+is\s+right|that's\s+right|haan|han|ji|ji\s+haan|bilkul|sahi\s+hai|sahi)\b",
    re.IGNORECASE,
)
_EXPLICIT_NUMBER_CONFIRM_PATTERNS = re.compile(
    r"\b(?:correct|confirmed?|confirm|exactly|exact|sahi|bilkul|"
    r"that\s+is\s+right|that's\s+right|sounds\s+right|you\s+got\s+it|"
    r"my\s+number|this\s+number|that\s+number|my\s+phone|that\s+is\s+it)\b",
    re.IGNORECASE,
)
_UNRELATED_TOPIC_WORDS = frozenset(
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
_NEGATIVE_PATTERNS = re.compile(
    r"\b(?:no|nope|nah|wrong|incorrect|not\s+right|not\s+correct|change|instead|wait|"
    r"nahi|galat|don't|dont|cannot|can't|cant|won't|wont)\b",
    re.IGNORECASE,
)
_AMBIGUOUS_PATTERNS = re.compile(
    r"\b(?:maybe|perhaps|think|guess|probably|hold\s+on|one\s+second|not\s+sure)\b",
    re.IGNORECASE,
)
_CORRECTION_HINT_PATTERNS = re.compile(
    r"\b(?:wrong|change|actually|not\s+that|instead|correct\s+it|new\s+number|"
    r"different\s+number|last\s+digits?|first\s+digits?)\b",
    re.IGNORECASE,
)


@dataclass(frozen=True)
class ExtractedPhoneCandidate:
    """Normalized Indian E.164 phone candidate with masked display format."""

    raw_fragment: str
    digits_10: str
    e164: str
    masked: str
    spaced_digits: str


@dataclass(frozen=True)
class PhoneExtractionOutcome:
    """Result of scanning a caller utterance for Indian mobile number candidates."""

    candidates: tuple[ExtractedPhoneCandidate, ...]
    partial_digit_sequences: tuple[str, ...]
    ambiguous: bool

    @property
    def has_single_candidate(self) -> bool:
        return len(self.candidates) == 1 and not self.ambiguous

    @property
    def primary_candidate(self) -> ExtractedPhoneCandidate | None:
        return self.candidates[0] if self.has_single_candidate else None


def normalize_indian_phone_number(raw_value: str) -> ExtractedPhoneCandidate | None:
    """Normalize a raw digit/spoken Indian phone string into +91XXXXXXXXXX if valid."""
    tokens = _tokenize_digit_stream(raw_value)
    digits = "".join(digits for digits, _ in _collapse_digit_runs(tokens))
    # Reject arbitrarily long merged streams cleanly unless we inspect runs separately.
    return _digits_to_indian_candidate(digits, raw_fragment=raw_value.strip())


def extract_phone_candidates(utterance: str) -> PhoneExtractionOutcome:
    """Extract Indian 10-digit mobile numbers from spoken/typed utterances safely."""
    if not utterance or not utterance.strip():
        return PhoneExtractionOutcome(candidates=(), partial_digit_sequences=(), ambiguous=False)

    # First check explicit +91 / 0 / 10-digit runs separated by punctuation or prose gaps.
    runs = _extract_digit_runs(utterance)
    candidates: list[ExtractedPhoneCandidate] = []
    seen_e164: set[str] = set()
    partial_sequences: list[str] = []

    for run_digits, raw_fragment, prev_word in runs:
        if prev_word in _NON_PHONE_CONTEXT_PREFIXES and len(run_digits) < 10:
            continue
        candidate = _digits_to_indian_candidate(run_digits, raw_fragment=raw_fragment)
        if candidate is not None:
            if candidate.e164 not in seen_e164:
                seen_e164.add(candidate.e164)
                candidates.append(candidate)
            continue
        # Repeated spoken numbers without pause markers (e.g. "98765 43210, 98765 43210")
        # must partition completely into valid Indian candidates with zero trailing noise.
        if len(run_digits) > 12:
            partitioned = _partition_concatenated_digits(run_digits)
            if partitioned is not None:
                for chunk_digits in partitioned:
                    part_cand = _digits_to_indian_candidate(chunk_digits, raw_fragment=chunk_digits)
                    if part_cand is not None and part_cand.e164 not in seen_e164:
                        seen_e164.add(part_cand.e164)
                        candidates.append(part_cand)
                continue
        # Handle run containing partial numbers without guessing across conversational prose
        if 4 <= len(run_digits) < 10 and prev_word not in _NON_PHONE_CONTEXT_PREFIXES:
            partial_sequences.append(run_digits)

    # When multiple disjoint partial sequences are spoken across conversational prose,
    # preserve ambiguity instead of greedily guessing or concatenating them.
    ambiguous = len(candidates) > 1 or (not candidates and len(partial_sequences) > 1)
    return PhoneExtractionOutcome(
        candidates=tuple(candidates),
        partial_digit_sequences=tuple(partial_sequences),
        ambiguous=ambiguous,
    )


def contains_phone_repetition(agent_text: str, expected_e164: str) -> bool:
    """Return True only if agent_text repeats the full 10-digit candidate number."""
    expected = normalize_indian_phone_number(expected_e164)
    if expected is None:
        return False

    outcome = extract_phone_candidates(agent_text)
    if any(c.e164 == expected.e164 for c in outcome.candidates):
        return True

    # Also check contiguous spoken/digit stream across separators (e.g. "9-8-7-6-5, 4-3-2-1-0").
    all_digits = _extract_all_spoken_digits(agent_text)
    return expected.digits_10 in all_digits


def format_digits_for_repetition(e164_phone: str) -> str:
    """Format +91XXXXXXXXXX cleanly for digit-by-digit confirmation speech."""
    candidate = normalize_indian_phone_number(e164_phone)
    if candidate is None:
        return e164_phone
    return f"{candidate.digits_10[:5]} {candidate.digits_10[5:]}"


def classify_confirmation_utterance(utterance: str) -> str:
    """Classify caller confirmation response as 'CONFIRM', 'REJECT', or 'AMBIGUOUS'."""
    cleaned = utterance.strip()
    if not cleaned:
        return "AMBIGUOUS"

    if _AMBIGUOUS_PATTERNS.search(cleaned):
        return "AMBIGUOUS"

    has_negative = bool(_NEGATIVE_PATTERNS.search(cleaned))
    has_affirmative = bool(_AFFIRMATIVE_PATTERNS.search(cleaned))

    if has_negative and has_affirmative:
        return "AMBIGUOUS"
    if has_negative:
        return "REJECT"
    if not has_affirmative:
        return "AMBIGUOUS"

    # Reject unrelated affirmative replies ("Yes, tomorrow morning works") unless the caller
    # explicitly confirms the repeated number or gives a brief direct yes/haan without topic words.
    if _EXPLICIT_NUMBER_CONFIRM_PATTERNS.search(cleaned):
        return "CONFIRM"
    tokens = [t for t in re.sub(r"[^\w\s]", " ", cleaned.lower()).split() if t]
    if len(tokens) <= 3 and not any(t in _UNRELATED_TOPIC_WORDS for t in tokens):
        return "CONFIRM"
    return "AMBIGUOUS"


def caller_requests_number_change(utterance: str) -> bool:
    """Return True if caller explicitly asks to change or correct their phone number."""
    return bool(_CORRECTION_HINT_PATTERNS.search(utterance or ""))


def _tokenize_digit_stream(text: str) -> list[tuple[str, str]]:
    """Convert raw text into normalized lexical tokens preserving original chunks."""
    # Split alpha-digit boundaries cleanly while keeping time/date punctuation inspectable.
    cleaned = text.replace("-", " ").replace(",", " ").replace(".", " ")
    raw_tokens = re.findall(r"\+?\d+|[A-Za-z']+", cleaned)
    result: list[tuple[str, str]] = []
    for tok in raw_tokens:
        low = tok.lower().strip("'")
        if low.startswith("+") and low[1:].isdigit():
            result.append(("plus", "+"))
            result.append((low[1:], tok))
        else:
            result.append((low, tok))
    return result


def _is_single_digit_token(tokens: list[tuple[str, str]], idx: int) -> bool:
    """Return True if token at idx is a single-digit representation or standard digit word."""
    if idx < 0 or idx >= len(tokens):
        return False
    low, _ = tokens[idx]
    if low in _STANDARD_DIGIT_WORDS:
        return True
    if low.isdigit() and len(low) == 1:
        return True
    if low in _MULTIPLIERS and idx + 1 < len(tokens):
        nxt_low, _ = tokens[idx + 1]
        return nxt_low in _STANDARD_DIGIT_WORDS or nxt_low in _HOMOPHONE_WORDS
    return False


def _is_multi_digit_token(tokens: list[tuple[str, str]], idx: int) -> bool:
    """Return True if token at idx is a multi-digit numeric token (len >= 2)."""
    if idx < 0 or idx >= len(tokens):
        return False
    low, _ = tokens[idx]
    return low.isdigit() and len(low) > 1


def _is_homophone_valid_digit(tokens: list[tuple[str, str]], idx: int) -> bool:
    """Return True only if homophone ('for', 'won', 'ate', 'o') is in a digit sequence."""
    low, _ = tokens[idx]
    if low not in _HOMOPHONE_WORDS:
        return False
    # Preceded by multiplier ('double for' -> '44', 'triple ate' -> '888')
    if idx > 0 and tokens[idx - 1][0] in _MULTIPLIERS:
        return True
    # Adjacent to a multi-digit numeric token is conversational prose ('check for 9876543210')
    if _is_multi_digit_token(tokens, idx - 1) or _is_multi_digit_token(tokens, idx + 1):
        return False
    # Must be adjacent to a recognized single-digit word or digit token
    prev_is_digit = _is_single_digit_token(tokens, idx - 1)
    next_is_digit = _is_single_digit_token(tokens, idx + 1)
    return prev_is_digit or next_is_digit


def _collapse_digit_runs(tokens: list[tuple[str, str]]) -> list[tuple[str, str]]:
    """Expand 'double'/'triple' and digit words inside contiguous token runs."""
    out: list[tuple[str, str]] = []
    idx = 0
    while idx < len(tokens):
        low, orig = tokens[idx]
        if low in _PLUS_WORDS:
            idx += 1
            continue
        if low in _MULTIPLIERS and idx + 1 < len(tokens):
            nxt_low, _ = tokens[idx + 1]
            if nxt_low in _STANDARD_DIGIT_WORDS:
                out.append((_STANDARD_DIGIT_WORDS[nxt_low] * _MULTIPLIERS[low], orig))
                idx += 2
                continue
            if nxt_low in _HOMOPHONE_WORDS:
                out.append((_HOMOPHONE_WORDS[nxt_low] * _MULTIPLIERS[low], orig))
                idx += 2
                continue
        if low in _STANDARD_DIGIT_WORDS:
            out.append((_STANDARD_DIGIT_WORDS[low], orig))
        elif low in _HOMOPHONE_WORDS:
            if _is_homophone_valid_digit(tokens, idx):
                out.append((_HOMOPHONE_WORDS[low], orig))
        elif low.isdigit():
            out.append((low, orig))
        idx += 1
    return out


def _extract_digit_runs(utterance: str) -> list[tuple[str, str, str | None]]:
    """Extract contiguous spoken/numeric digit runs along with preceding prose word."""
    tokens = _tokenize_digit_stream(utterance)
    runs: list[tuple[str, str, str | None]] = []

    idx = 0
    prev_word: str | None = None
    while idx < len(tokens):
        low, _orig = tokens[idx]
        if not _is_digit_run_starter(tokens, idx):
            prev_word = low
            idx += 1
            continue

        run_digits: list[str] = []
        raw_parts: list[str] = []
        context_word = prev_word
        while idx < len(tokens):
            cur_low, cur_orig = tokens[idx]
            if cur_low in _PLUS_WORDS:
                if run_digits:
                    break
                raw_parts.append(cur_orig)
                idx += 1
                continue
            if cur_low in _MULTIPLIERS and idx + 1 < len(tokens):
                nxt_low, nxt_orig = tokens[idx + 1]
                if nxt_low in _STANDARD_DIGIT_WORDS:
                    run_digits.append(_STANDARD_DIGIT_WORDS[nxt_low] * _MULTIPLIERS[cur_low])
                    raw_parts.extend((cur_orig, nxt_orig))
                    idx += 2
                    continue
                if nxt_low in _HOMOPHONE_WORDS:
                    run_digits.append(_HOMOPHONE_WORDS[nxt_low] * _MULTIPLIERS[cur_low])
                    raw_parts.extend((cur_orig, nxt_orig))
                    idx += 2
                    continue
            if cur_low in _STANDARD_DIGIT_WORDS:
                run_digits.append(_STANDARD_DIGIT_WORDS[cur_low])
                raw_parts.append(cur_orig)
                idx += 1
                continue
            if cur_low in _HOMOPHONE_WORDS:
                if _is_homophone_valid_digit(tokens, idx):
                    run_digits.append(_HOMOPHONE_WORDS[cur_low])
                    raw_parts.append(cur_orig)
                    idx += 1
                    continue
                # Not a valid homophone digit; stop extracting this run
                prev_word = cur_low
                break
            if cur_low.isdigit():
                if run_digits and len("".join(run_digits)) >= 10 and len(cur_low) >= 6:
                    break
                run_digits.append(cur_low)
                raw_parts.append(cur_orig)
                idx += 1
                continue
            # Allow "and" inside natural speech like "nine eight and seven six..."
            if (
                cur_low == "and"
                and idx + 1 < len(tokens)
                and _is_digit_run_starter(tokens, idx + 1)
            ):
                raw_parts.append(cur_orig)
                idx += 1
                continue
            prev_word = cur_low
            break

        joined = "".join(run_digits)
        if joined:
            runs.append((joined, " ".join(raw_parts), context_word))

    return runs


def _is_digit_run_starter(tokens: list[tuple[str, str]], idx: int) -> bool:
    low, _ = tokens[idx]
    if low in _STANDARD_DIGIT_WORDS or low.isdigit() or low in _PLUS_WORDS:
        return True
    if low in _HOMOPHONE_WORDS:
        return _is_homophone_valid_digit(tokens, idx)
    if low in _MULTIPLIERS and idx + 1 < len(tokens):
        nxt_low, _ = tokens[idx + 1]
        return nxt_low in _STANDARD_DIGIT_WORDS or nxt_low in _HOMOPHONE_WORDS
    return False


def _extract_all_spoken_digits(text: str) -> str:
    tokens = _tokenize_digit_stream(text)
    return "".join(d for d, _ in _collapse_digit_runs(tokens))


def _partition_concatenated_digits(digits: str) -> list[str] | None:
    """Partition >12 digits cleanly into complete Indian mobile numbers without loss."""
    memo: dict[int, list[str] | None] = {}
    n = len(digits)

    def _solve(pos: int) -> list[str] | None:
        if pos == n:
            return []
        if pos in memo:
            return memo[pos]

        # Candidate chunk lengths: +91/91 (12), 0-prefixed (11), 10-digit subscriber.
        if pos + 12 <= n and digits[pos : pos + 2] == "91" and digits[pos + 2] in "6789":
            rest = _solve(pos + 12)
            if rest is not None:
                res = [digits[pos : pos + 12], *rest]
                memo[pos] = res
                return res
        if pos + 11 <= n and digits[pos] == "0" and digits[pos + 1] in "6789":
            rest = _solve(pos + 11)
            if rest is not None:
                res = [digits[pos : pos + 11], *rest]
                memo[pos] = res
                return res
        if pos + 10 <= n and digits[pos] in "6789":
            rest = _solve(pos + 10)
            if rest is not None:
                res = [digits[pos : pos + 10], *rest]
                memo[pos] = res
                return res

        memo[pos] = None
        return None

    partition = _solve(0)
    if partition is None or len(partition) < 2:
        return None
    return partition


def _digits_to_indian_candidate(
    digits: str,
    *,
    raw_fragment: str,
) -> ExtractedPhoneCandidate | None:
    """Validate Indian mobile rules: 10 digits starting [6-9], optional 91 or 0 prefix."""
    cleaned = "".join(ch for ch in digits if ch.isdigit())
    if len(cleaned) == 12 and cleaned.startswith("91"):
        cleaned = cleaned[2:]
    elif len(cleaned) == 11 and cleaned.startswith("0"):
        cleaned = cleaned[1:]

    if len(cleaned) != 10 or cleaned[0] not in "6789":
        return None

    return ExtractedPhoneCandidate(
        raw_fragment=raw_fragment,
        digits_10=cleaned,
        e164=f"+91{cleaned}",
        masked=f"+91XXXXXX{cleaned[-4:]}",
        spaced_digits=f"{cleaned[:5]} {cleaned[5:]}",
    )
