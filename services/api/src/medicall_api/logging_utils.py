"""Structured logging helpers with automatic phone-number PII masking."""

import logging
import re

_INDIAN_PHONE_LOG_RE = re.compile(
    r"(?<![A-Za-z0-9-])(?:\+?91(?:[,\s.-]|\s*,\s*)?|0)?([6-9](?:(?:[,\s.-]|\s*,\s*)\d|\d){5,11})(?![A-Za-z0-9-])"
)
_SPOKEN_PHONE_LOG_RE = re.compile(
    r"\b((?:plus\s+)?(?:nine\s+one\s+|zero\s+)?(?:(?:double|triple)\s+)?"
    r"(?:zero|oh|one|two|three|four|five|six|seven|eight|nine)"
    r"(?:(?:[,\s.-]|\s*,\s*)+(?:(?:double|triple)\s+)?"
    r"(?:zero|oh|one|two|three|four|five|six|seven|eight|nine)){5,11})\b",
    re.IGNORECASE,
)
_SPOKEN_DIGITS: dict[str, str] = {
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


def mask_indian_phone(e164_or_digits: str) -> str:
    """Mask an Indian phone number, preserving only country prefix and last 4 digits."""
    digits = re.sub(r"\D", "", e164_or_digits)
    if len(digits) >= 10:
        last4 = digits[-4:]
        return f"+91 ••••••{last4}"
    if 6 <= len(digits) <= 9 and digits[0] in "6789":
        return f"+91 ••••••{digits[-4:]}"
    return "***"


def _decode_spoken_log_digits(phrase: str) -> str:
    tokens = re.findall(r"[A-Za-z]+", phrase.lower())
    out: list[str] = []
    idx = 0
    while idx < len(tokens):
        tok = tokens[idx]
        if tok == "plus":
            idx += 1
            continue
        if tok in {"double", "triple"} and idx + 1 < len(tokens):
            mult = 2 if tok == "double" else 3
            nxt = tokens[idx + 1]
            if nxt in _SPOKEN_DIGITS:
                out.append(_SPOKEN_DIGITS[nxt] * mult)
                idx += 2
                continue
        if tok in _SPOKEN_DIGITS:
            out.append(_SPOKEN_DIGITS[tok])
        idx += 1
    return "".join(out)


def mask_phone_in_text(text: str) -> str:
    """Redact numeric, chunked, and spoken Indian mobile numbers embedded in text."""

    def _replace_spoken(match: re.Match[str]) -> str:
        raw = match.group(0)
        digits = _decode_spoken_log_digits(raw)
        if len(digits) == 12 and digits.startswith("91") and digits[2] in "6789":
            return mask_indian_phone(digits[2:])
        if len(digits) == 11 and digits.startswith("0") and digits[1] in "6789":
            return mask_indian_phone(digits[1:])
        if 6 <= len(digits) <= 10 and digits[0] in "6789":
            return mask_indian_phone(digits)
        return raw

    def _replace_digits(match: re.Match[str]) -> str:
        raw = match.group(0)
        digits = re.sub(r"\D", "", raw)
        if len(digits) == 12 and digits.startswith("91") and digits[2] in "6789":
            return mask_indian_phone(digits[2:])
        if len(digits) == 11 and digits.startswith("0") and digits[1] in "6789":
            return mask_indian_phone(digits[1:])
        if 6 <= len(digits) <= 10 and digits[0] in "6789":
            return mask_indian_phone(digits)
        return raw

    masked = _SPOKEN_PHONE_LOG_RE.sub(_replace_spoken, text)
    return _INDIAN_PHONE_LOG_RE.sub(_replace_digits, masked)


class PhoneRedactingFilter(logging.Filter):
    """Logging filter that masks phone numbers inside formatted log messages."""

    def filter(self, record: logging.LogRecord) -> bool:
        message = record.getMessage()
        redacted = mask_phone_in_text(message)
        if redacted != message:
            record.msg = redacted
            record.args = ()
        return True


def configure_logging(level: str = "INFO") -> logging.Logger:
    """Configure root structured logger for MediCall AI API."""
    logger = logging.getLogger("medicall_api")
    if not logger.handlers:
        handler = logging.StreamHandler()
        formatter = logging.Formatter("%(asctime)s | %(levelname)s | %(name)s | %(message)s")
        handler.setFormatter(formatter)
        handler.addFilter(PhoneRedactingFilter())
        logger.addHandler(handler)
    logger.setLevel(getattr(logging, level.upper(), logging.INFO))
    logger.propagate = False
    return logger
