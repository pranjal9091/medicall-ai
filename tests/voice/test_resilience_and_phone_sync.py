"""Regression tests for Gemini 503 retry/fallback and offer call_id synchronization."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
from typing import Any

from pipecat.processors.aggregators.llm_context import LLMContext
from pipecat.services.google.llm import GoogleLLMService, GoogleLLMSettings

from medicall_voice.pipeline.builder import (
    ResilientGoogleLLMService,
    _format_user_friendly_llm_error,
    _is_retryable_llm_exception,
)


class _TransientCapacityError(RuntimeError):
    def __init__(self, code: int = 503, status: str = "UNAVAILABLE") -> None:
        super().__init__(
            f"{code} Service Unavailable. This model is currently experiencing high demand."
        )
        self.code = code
        self.status = status


def test_resilient_google_llm_retries_503_and_falls_back_cleanly(monkeypatch: Any) -> None:
    svc = ResilientGoogleLLMService(
        api_key="test-gemini-key",
        settings=GoogleLLMSettings(
            model="gemini-3.1-flash-lite",
            system_instruction="test",
            temperature=0.2,
        ),
        fallback_models=("gemini-3.5-flash-lite",),
        max_transient_retries=2,
    )
    attempted_models: list[str] = []

    async def fake_super_stream(
        _self: GoogleLLMService,
        _context: LLMContext,
    ) -> AsyncIterator[dict[str, str]]:
        attempted_models.append(str(svc._settings.model))  # type: ignore[attr-defined]
        if svc._settings.model == "gemini-3.1-flash-lite":  # type: ignore[attr-defined]
            raise _TransientCapacityError(503, "UNAVAILABLE")
        yield {"ok": "fallback_succeeded"}

    monkeypatch.setattr(GoogleLLMService, "_stream_response", fake_super_stream)

    async def _run() -> list[dict[str, str]]:
        out: list[dict[str, str]] = []
        async for chunk in svc._stream_response(LLMContext()):
            out.append(chunk)
        return out

    chunks = asyncio.run(_run())
    assert chunks == [{"ok": "fallback_succeeded"}]
    assert attempted_models == [
        "gemini-3.1-flash-lite",
        "gemini-3.1-flash-lite",
        "gemini-3.5-flash-lite",
    ]
    assert svc._settings.model == "gemini-3.1-flash-lite"  # type: ignore[attr-defined]


def test_resilient_google_llm_generation_params_across_models() -> None:
    svc_g3 = ResilientGoogleLLMService(
        api_key="test-gemini-key",
        settings=GoogleLLMSettings(
            model="gemini-3.1-flash-lite",
            system_instruction="test",
            temperature=0.2,
        ),
        fallback_models=("gemini-3.5-flash-lite",),
    )
    params = svc_g3._build_generation_params(system_instruction="test")
    assert params["temperature"] == 0.2

    svc_g25 = ResilientGoogleLLMService(
        api_key="test-gemini-key",
        settings=GoogleLLMSettings(
            model="gemini-2.5-flash",
            system_instruction="test",
            thinking=GoogleLLMService.ThinkingConfig(thinking_budget=0),
        ),
        fallback_models=("gemini-3.5-flash-lite",),
    )
    params25 = svc_g25._build_generation_params(system_instruction="test")
    assert params25["thinking_config"] == {"thinking_budget": 0}


def test_retryable_classifier_and_friendly_error_message() -> None:
    err_503 = _TransientCapacityError(503, "UNAVAILABLE")
    assert _is_retryable_llm_exception(err_503) is True
    friendly = _format_user_friendly_llm_error(err_503, "Unknown error occurred: {'message': ...}")
    assert "Temporary AI model capacity delay" in friendly
    assert "{'message'" not in friendly

    fatal = ValueError("Invalid argument: bad schema")
    assert _is_retryable_llm_exception(fatal) is False
    assert _format_user_friendly_llm_error(fatal, "Invalid argument") == "Invalid argument"
