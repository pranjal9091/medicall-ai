# MediCall AI — Milestone 3 Remediation Round 3 Report

- **Date:** 2026-11-27
- **Scope:** Targeted remediation and regression verification of Canonical High-Severity defects:
  - **`F-03` (HIGH):** Spoken phone extraction homophone pollution (`"for"`, `"won"`, `"ate"`, `"o"`), greedy cross-prose fragment concatenation, and `VERIFIED` state deadlock on number change.
  - **`F-04` (HIGH):** Loguru tool argument PII stderr leakage, comma/interim 6-9 digit phone regex gaps, and unredacted spoken-word numbers.
  - **`F-05` (HIGH):** macOS `uv` `.pth` `UF_HIDDEN` packaging attribute breaking bare `import medicall_voice`.
- **Preflight & Invariants:** Verified `F-01` (booking idempotency) and `F-02` (verification synchronization barrier) remain completely intact and passing. Milestone 4 has not started.

---

## 1. Executive Summary & Status

| Finding ID | Severity | Description | Status |
|:---:|:---:|---|:---:|
| **`F-03`** | **HIGH** | Spoken phone extraction homophone pollution, greedy prose concatenation, & `VERIFIED` state number change deadlock | **VERIFIED FIXED** |
| **`F-04`** | **HIGH** | Loguru stderr sink PII tool arg leakage, comma/interim 6-9 digit phone regex, and spoken-word numbers | **VERIFIED FIXED** |
| **`F-05`** | **HIGH** | macOS `uv` editable `.pth` `UF_HIDDEN` flag breaking bare `import medicall_voice` | **VERIFIED FIXED** |

---

## 2. Root Cause Analysis & Implementations

### Finding F-03 — Spoken Phone Extraction & Verified Number Replacement

#### Root Causes:
1. **Homophone Pollution:** `_SPOKEN_DIGIT_WORDS` in `extractor.py` mapped `"for": "4"`, `"won": "1"`, `"ate": "8"`, `"o": "0"`, and `_extract_digit_runs` treated them as unconditional digit starters/absorbers. When a caller said `"Can you check for 9876543210"` or `"My number is 9876543210 for booking"`, `"for"` was prepended or appended to the 10-digit number, creating an 11-digit invalid number (`49876543210` or `98765432104`), causing extraction to drop the candidate completely (`candidates=[]`).
2. **Greedy Conversational Prose Concatenation:** `extract_phone_candidates` performed `"".join(partial_sequences)` if `len(partial_sequences) >= 2`. Conversational prose like `"from 8000 to 123456"` was greedily concatenated into `+918000123456`.
3. **`VERIFIED` State Deadlock:** In `coordinator.py:549-557`, `handle_caller_utterance` required `caller_requests_number_change(cleaned)` (`wrong|change|actually...`) before allowing number replacement. Utterances like `"Please book under 9811122233"` or `"My number is 9811122233"` were ignored, permanently locking the session onto the old verified number.

#### Implemented Fix:
- **`services/voice-worker/src/medicall_voice/phone/extractor.py`:**
  - Separated `_STANDARD_DIGIT_WORDS` from `_HOMOPHONE_WORDS`.
  - Added `_is_single_digit_token`, `_is_multi_digit_token`, and `_is_homophone_valid_digit`. A homophone token is recognized as a digit *only* if preceded by a multiplier (`"double for"`) or flanked by single-digit words in a genuine spoken digit sequence, and never when adjacent to multi-digit numbers (`len >= 2`) or conversational prose.
  - Removed greedy cross-prose partial concatenation in `extract_phone_candidates`. If multiple partial digit sequences are separated by prose, ambiguity is preserved (`ambiguous = True`) rather than guessed.
- **`services/voice-worker/src/medicall_voice/phone/coordinator.py`:**
  - In `_handle_caller_utterance_internal`, when `state == "VERIFIED"`:
    - If a distinct valid 10-digit candidate is spoken (`candidate.e164 != verified_phone_e164`), it triggers `_reset_and_submit(candidate)`, unconfirming the session (`phone_confirmed=False`, `verified_phone_e164=None`) and transitioning to `AWAITING_REPETITION`.
    - Partial digits (`extraction.partial_digit_sequences`) do *not* replace the verified number.
    - Explicit rejection (`decision == "REJECT"` without numbers) cleanly unconfirms the session to `NOT_PROVIDED`.
    - `_reset_backend` advances `_min_valid_turn_token` to ensure obsolete asynchronous responses cannot overwrite the newer state.

---

### Finding F-04 — Multi-Vector PII Redaction & Loguru Stderr Sink Protection

#### Root Causes:
1. **Loguru Tool Argument Stderr Leak:** Pipecat logs LLM function calls via `loguru.logger` to `stderr`. `configure_logging()` previously only attached `PIIRedactingFilter` to stdlib `logging.getLogger("medicall_voice")`, leaving Pipecat's `loguru` default stderr handler emitting raw arguments like `{'caller_phone': '+919876543210'}`.
2. **Phone Regex Separator Gap:** `_INDIAN_PHONE_REGEX` used `[\s.-]?`, failing on comma-separated formats like `"98765, 43210"` or `"+91, 98765, 43210"`.
3. **Interim and Spoken Numbers Gaps:** Interim 6–9 digit sequences (e.g. `"987654321"`) in `InterimTranscriptionFrame` and 10-token spoken words (e.g. `"nine eight seven six five four three two one zero"`) bypassed numeric regexes, sending raw numbers to transcripts and WebSocket events.

#### Implemented Fix:
- **`services/voice-worker/src/medicall_voice/logging_utils.py`:**
  - Updated `_INDIAN_PHONE_REGEX` to support comma-separated formats with optional whitespace (`(?:[,\s.-]|\s*,\s*)`) and interim 6–9 digit prefixes starting with `[6-9]`.
  - Added `_SPOKEN_PHONE_REGEX` and `_decode_spoken_phrase` to match and redact spoken-word number sequences (full 10-12 digits and interim 6-9 digits).
  - Added `SanitizingSink` wrapping any output stream (`sys.stderr`, `io.StringIO`) so every byte written by Loguru is guaranteed to pass through `sanitize_text`.
  - Added `install_loguru_pii_filter` and `_loguru_pii_patcher` via `logger.configure(patcher=...)` to sanitize `record["message"]` and `record["extra"]`.
  - Updated `configure_logging()` to install the Loguru patcher and sanitizing sink alongside stdlib `PIIRedactingFilter`.

---

### Finding F-05 — macOS Editable Workspace Packaging & UF_HIDDEN Flag

#### Root Causes:
On macOS APFS, the virtual environment directory `.venv` or files starting with `_` can inherit or have the BSD `hidden` (`UF_HIDDEN`) flag set. Python 3.13's `site.py:177` explicitly checks `st.st_flags & stat.UF_HIDDEN` and skips `.pth` files with `UF_HIDDEN`, preventing `_editable_impl_medicall_voice.pth` from adding `services/voice-worker/src` to `sys.path`. Consequently, running `python -c "import medicall_voice"` failed with `ModuleNotFoundError` unless `PYTHONPATH` was manually supplied.

#### Implemented Fix:
- **`Makefile`:**
  - Added a conditional, safe `unhide-venv` target that checks `uname -s == Darwin` and runs `chflags -R nohidden .venv 2>/dev/null || true`.
  - Integrated `unhide-venv` into `sync` and added `bare-import-check`.
  - Ensured Linux compatibility (no-op on Linux) and eliminated minor-version-specific path hardcoding.
  - Verified bare import: `uv run --no-sync python -c "import medicall_voice, medicall_api; print('BARE_IMPORTS_OK')"` exits `0`.

---

## 3. Files Modified and Created

- `Makefile`: Added conditional Darwin `unhide-venv` target and `bare-import-check`.
- `services/voice-worker/src/medicall_voice/phone/extractor.py`: Homophone isolation, multi-word spoken rules, and greedy cross-prose concatenation prevention.
- `services/voice-worker/src/medicall_voice/phone/coordinator.py`: Verified-state number replacement, partial number preservation, and obsolete turn token shielding on reset.
- `services/voice-worker/src/medicall_voice/logging_utils.py`: Comma-separated regex, interim 6-9 digit masking, spoken-word masking, Loguru `SanitizingSink`, and PII patcher.
- `tests/voice/test_m3_r3_f03_f04_f05.py`: 22 new comprehensive unit and integration regression tests.
- `docs/audits/M3_REMEDIATION_ROUND_3.md`: This report.
- `SUMMARY.md`: Updated root project status.

---

## 4. Verification Evidence & Quality Gate Results

All static checks, linters, and tests executed cleanly with zero errors:

| Check | Command | Exit Code | Result Summary |
|---|---|:---:|---|
| **Ruff Lint** | `uv run --no-sync ruff check services/api services/voice-worker tests` | `0` | All checks passed! |
| **Ruff Format** | `uv run --no-sync ruff format --check services/api services/voice-worker tests` | `0` | 86 files already formatted |
| **Mypy Typecheck** | `uv run --no-sync mypy services/api/src services/voice-worker/src` | `0` | Success: no issues found in 65 source files |
| **Bare Import (no PYTHONPATH)** | `uv run --no-sync python -c "import medicall_voice, medicall_api; print('BARE_IMPORTS_OK')"` | `0` | `BARE_IMPORTS_OK` |
| **Round 3 Test Suite** | `uv run --no-sync pytest -v tests/voice/test_m3_r3_f03_f04_f05.py` | `0` | 22 passed in 0.23s |
| **Full Workspace Test Suite** | `uv run --no-sync pytest -v` | `0` | **145 passed in 7.78s** (0 failures, 0 skips) |

---

## 5. Supported PII Redaction Coverage & Remaining Limitations

### Supported Redaction Coverage:
1. **Indian Mobile Formats:** Standard (`+919876543210`, `09876543210`, `9876543210`), formatted with hyphens/spaces (`91-98765-43210`, `98765 43210`), comma-separated (`98765, 43210`, `+91, 98765, 43210`), and spaced digits (`9 8 7 6 5 4 3 2 1 0`).
2. **Interim Fragments:** Interim sequences of 6 to 9 digits starting with `[6-9]` (e.g., `987654321` -> `+91XXXXXX4321`).
3. **Spoken Sequences:** Contiguous spoken-word sequences of 6 to 12 words (`"nine eight seven six five four three two one zero"` -> `+91XXXXXX3210`), including multipliers (`"double nine"`).
4. **Loguru & Stdlib Sinks:** All formatted messages, structured tool arguments (`caller_phone`), and exception tracebacks written to `stderr` or configured sinks.
5. **Configured Secrets:** Any API keys (`ELEVENLABS_API_KEY`, `GEMINI_API_KEY`), internal tokens (`INTERNAL_SERVICE_TOKEN`), bearer tokens, and generic key patterns.

### Known Limitations:
1. **Non-Indian International Phone Numbers:** Redaction is tuned for Indian mobile numbering rules (+91, 10 digits starting with 6-9). US (+1) or UK (+44) numbers in free-form prose without sensitive key hints are not masked.
2. **Ambiguous Fragmented Numbers Across Distant Turns:** If a caller speaks 3 digits, pauses for several turns, and speaks 3 more digits, single-digit chunks without context are not masked until they form 6+ digits.

---

## 6. Next Recommended Milestone

With `F-01`, `F-02`, `F-03`, `F-04`, `F-05`, and `F-08` verified fixed, the core appointment integrity, verification state machine, PII protection, and workspace packaging are fully hardened.

**Remaining Open Audit Findings:**
- `F-06` (HIGH): WebRTC real media/ICE in-process loopback test.
- `F-07` (MEDIUM): Polite turn interruption counting & repetition desync.
- `F-09` (MEDIUM): WebRTC route 500 error handling & session desync.
- `F-10` (MEDIUM): Tool timeout budget starvation & cancel lookup recovery.
- `F-11` (LOW): `/sessions` authentication & dropped slot details.
- **Operational Gate:** Live Provider Integration with actual user API keys.

**Recommendation:** Proceed to **Remediation Round 4** (`F-06`, `F-07`, `F-09`, `F-10`, `F-11`) before final live provider validation. **Do not begin M4 frontend work.**
