"""PII-safe logging and telemetry redaction helpers for the MediCall voice worker."""

from __future__ import annotations

import logging
import re
import sys
from collections.abc import Iterable, Mapping
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from loguru import Record

# Sensitive key names that must never appear unmasked in logs or telemetry events.
SENSITIVE_KEY_NAMES = frozenset(
    {
        "api_key",
        "authorization",
        "caller_phone",
        "candidate_phone",
        "candidate_phone_e164",
        "client_secret",
        "credential",
        "elevenlabs_api_key",
        "gemini_api_key",
        "google_api_key",
        "internal_service_token",
        "password",
        "patient_phone",
        "phone",
        "phone_number",
        "raw_phone",
        "secret",
        "token",
        "turn_credential",
        "verified_phone",
        "verified_phone_e164",
        "x-internal-token",
        "xi-api-key",
    }
)

# Matches Indian mobile formats like +919876543210, 91-98765-43210, 09876543210, 98765 43210,
# comma-separated chunks like 98765, 43210, or spaced digits like 9 8 7 6 5 4 3 2 1 0,
# as well as 6-9 digit interim prefixes starting with [6-9].
_INDIAN_PHONE_REGEX = re.compile(
    r"(?<![A-Za-z0-9-])(?:\+?91(?:[,\s.-]|\s*,\s*)?|0)?([6-9](?:(?:[,\s.-]|\s*,\s*)\d|\d){5,11})(?![A-Za-z0-9-])"
)

# Matches spoken sequences of Indian mobile numbers, e.g.:
# "nine eight seven six five four three two one zero", "nine eight seven, six five four...",
# including multipliers like "double nine" and interim runs (6-12 words).
_SPOKEN_MAP: dict[str, str] = {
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

_SPOKEN_PHONE_REGEX = re.compile(
    r"\b((?:plus\s+)?(?:nine\s+one\s+|zero\s+)?(?:(?:double|triple)\s+)?(?:zero|oh|one|two|three|four|five|six|seven|eight|nine)(?:(?:[,\s.-]|\s*,\s*)+(?:(?:double|triple)\s+)?(?:zero|oh|one|two|three|four|five|six|seven|eight|nine)){5,11})\b",
    re.IGNORECASE,
)

_GENERIC_KEY_REGEX = re.compile(
    r"(?i)\b(bearer\s+[A-Za-z0-9._\-]{8,}|AIza[0-9A-Za-z\-_]{20,}|sk_[A-Za-z0-9\-_]{16,})\b"
)


def mask_phone_display(raw_value: str) -> str:
    """Return a masked representation retaining only the last 4 digits."""
    digits = "".join(ch for ch in raw_value if ch.isdigit())
    if len(digits) < 4:
        return "[PHONE_REDACTED]"
    last4 = digits[-4:]
    if len(digits) == 12 and digits.startswith("91"):
        return f"+91XXXXXX{last4}"
    if len(digits) == 11 and digits.startswith("0"):
        return f"+91XXXXXX{last4}"
    if len(digits) == 10 and digits[0] in "6789":
        return f"+91XXXXXX{last4}"
    if 6 <= len(digits) <= 9 and digits[0] in "6789":
        return f"+91XXXXXX{last4}"
    return f"******{last4}"


def _decode_spoken_phrase(phrase: str) -> str:
    """Convert spoken digit phrase like 'nine eight double seven...' into numeric digits string."""
    tokens = re.findall(r"[A-Za-z]+", phrase.lower())
    digits: list[str] = []
    idx = 0
    while idx < len(tokens):
        tok = tokens[idx]
        if tok == "plus":
            idx += 1
            continue
        if tok in ("double", "triple") and idx + 1 < len(tokens):
            mult = 2 if tok == "double" else 3
            nxt = tokens[idx + 1]
            if nxt in _SPOKEN_MAP:
                digits.append(_SPOKEN_MAP[nxt] * mult)
                idx += 2
                continue
        if tok in _SPOKEN_MAP:
            digits.append(_SPOKEN_MAP[tok])
        idx += 1
    return "".join(digits)


def redact_phone_numbers(text: str) -> str:
    """Mask raw Indian mobile numbers and spoken word phone numbers inside text strings."""
    if not text:
        return text

    # First redact spoken word sequences
    def _replace_spoken(match: re.Match[str]) -> str:
        candidate = match.group(0)
        digits = _decode_spoken_phrase(candidate)
        if len(digits) == 12 and digits.startswith("91") and digits[2] in "6789":
            return mask_phone_display(digits[2:])
        if len(digits) == 11 and digits.startswith("0") and digits[1] in "6789":
            return mask_phone_display(digits[1:])
        if 6 <= len(digits) <= 10 and digits[0] in "6789":
            return mask_phone_display(digits)
        return candidate

    text = _SPOKEN_PHONE_REGEX.sub(_replace_spoken, text)

    # Then redact numeric digit sequences (standard, comma-separated, interim 6-9 digits)
    def _replace_digits(match: re.Match[str]) -> str:
        candidate = match.group(0)
        digits = "".join(ch for ch in candidate if ch.isdigit())
        if len(digits) == 12 and digits.startswith("91") and digits[2] in "6789":
            return mask_phone_display(digits[2:])
        if len(digits) == 11 and digits.startswith("0") and digits[1] in "6789":
            return mask_phone_display(digits[1:])
        if 6 <= len(digits) <= 10 and digits[0] in "6789":
            return mask_phone_display(digits)
        return candidate

    return _INDIAN_PHONE_REGEX.sub(_replace_digits, text)


def redact_secrets(text: str, secret_values: Iterable[str] = ()) -> str:
    """Redact configured secrets and common bearer/API key tokens from text."""
    if not text:
        return text
    sanitized = _GENERIC_KEY_REGEX.sub("[SECRET_REDACTED]", text)
    for secret in secret_values:
        cleaned = secret.strip()
        if cleaned and len(cleaned) >= 4:
            sanitized = sanitized.replace(cleaned, "[SECRET_REDACTED]")
    return sanitized


def sanitize_text(text: str, secret_values: Iterable[str] = ()) -> str:
    """Apply both secret redaction and phone masking to log/event text."""
    return redact_phone_numbers(redact_secrets(text, secret_values))


def sanitize_value(
    value: Any,
    *,
    key_hint: str | None = None,
    secret_values: Iterable[str] = (),
) -> Any:
    """Recursively sanitize dicts, lists, and scalar values for logs and events."""
    normalized_key = (key_hint or "").strip().lower()
    if normalized_key in SENSITIVE_KEY_NAMES:
        if value is None:
            return None
        text = str(value)
        if "phone" in normalized_key or "mobile" in normalized_key:
            return mask_phone_display(text)
        return "[SECRET_REDACTED]"

    if isinstance(value, Mapping):
        return {
            str(k): sanitize_value(v, key_hint=str(k), secret_values=secret_values)
            for k, v in value.items()
        }
    if isinstance(value, (list, tuple)):
        return [sanitize_value(item, secret_values=secret_values) for item in value]
    if isinstance(value, str):
        return sanitize_text(value, secret_values=secret_values)
    return value


def sanitize_dict(
    payload: Mapping[str, Any],
    *,
    secret_values: Iterable[str] = (),
) -> dict[str, Any]:
    """Return a sanitized dictionary safe for logs and real-time events."""
    sanitized = sanitize_value(dict(payload), secret_values=secret_values)
    return dict(sanitized) if isinstance(sanitized, Mapping) else {}


class PIIRedactingFilter(logging.Filter):
    """Logging filter that strips raw phone numbers and secret tokens from log records."""

    def __init__(self, secret_values: Iterable[str] = ()) -> None:
        super().__init__()
        self._secret_values = tuple(secret_values)

    def filter(self, record: logging.LogRecord) -> bool:
        try:
            rendered = record.getMessage()
        except Exception:
            rendered = str(record.msg)
        record.msg = sanitize_text(rendered, secret_values=self._secret_values)
        record.args = ()
        return True


class SanitizingSink:
    """Loguru-compatible sink wrapper that ensures all emitted text is sanitized before write."""

    def __init__(self, target: Any, *, secret_values: Iterable[str] = ()) -> None:
        self.target = target
        self._secret_values = tuple(secret_values)

    def write(self, message: str) -> None:
        safe_msg = sanitize_text(message, self._secret_values)
        self.target.write(safe_msg)

    def flush(self) -> None:
        if hasattr(self.target, "flush"):
            self.target.flush()


def install_loguru_pii_filter(
    level: str = "INFO",
    *,
    secret_values: Iterable[str] = (),
    sink: Any = None,
) -> None:
    """Install Loguru record patcher and replace sinks with SanitizingSink."""
    try:
        from loguru import logger
    except ImportError:
        return

    sec_vals = tuple(secret_values)

    def _loguru_pii_patcher(record: Record) -> None:
        record["message"] = sanitize_text(record["message"], secret_values=sec_vals)
        extra = record.get("extra")
        if isinstance(extra, dict):
            record["extra"] = sanitize_dict(extra, secret_values=sec_vals)

    target_sink = sink if sink is not None else sys.stderr
    sanitizing_sink = SanitizingSink(target_sink, secret_values=sec_vals)

    loguru_format = (
        "<green>{time:YYYY-MM-DD HH:mm:ss.SSS}</green> | "
        "<level>{level: <8}</level> | "
        "<cyan>{name}</cyan>:<cyan>{function}</cyan>:<cyan>{line}</cyan> - "
        "<level>{message}</level>"
    )

    logger.remove()
    logger.add(
        sanitizing_sink,
        level=level.upper(),
        format=loguru_format,
    )
    logger.configure(patcher=_loguru_pii_patcher)


def configure_logging(
    level: str = "INFO",
    *,
    secret_values: Iterable[str] = (),
) -> logging.Logger:
    """Configure stdlib and Loguru loggers with PII & secret redaction filters."""
    logger = logging.getLogger("medicall_voice")
    numeric_level = getattr(logging, level.upper(), logging.INFO)
    logger.setLevel(numeric_level)

    pii_filter = PIIRedactingFilter(secret_values=secret_values)
    if not logger.handlers:
        handler = logging.StreamHandler()
        handler.setFormatter(
            logging.Formatter(
                fmt="%(asctime)s | %(levelname)-8s | %(name)s | %(message)s",
                datefmt="%Y-%m-%d %H:%M:%S",
            )
        )
        handler.addFilter(pii_filter)
        logger.addHandler(handler)
    else:
        for existing_handler in logger.handlers:
            existing_handler.filters = [
                f for f in existing_handler.filters if not isinstance(f, PIIRedactingFilter)
            ]
            existing_handler.addFilter(pii_filter)

    logger.propagate = False

    # Also configure loguru logger to sanitize Pipecat internal logs and stderr output
    install_loguru_pii_filter(level=level, secret_values=secret_values)

    return logger
