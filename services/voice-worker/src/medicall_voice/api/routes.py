"""FastAPI WebRTC signaling, health, and readiness routes for the MediCall voice worker."""

from __future__ import annotations

import asyncio
import hmac
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from fastapi import APIRouter, HTTPException, Request, Response, status
from fastapi.responses import HTMLResponse, JSONResponse
from pipecat.transports.smallwebrtc.request_handler import (
    IceCandidate,
    SmallWebRTCPatchRequest,
    SmallWebRTCRequest,
)
from pydantic import BaseModel, ConfigDict, Field, ValidationError, field_validator

from medicall_voice.clients.backend_client import BackendApiClient
from medicall_voice.config import VoiceWorkerSettings
from medicall_voice.errors import (
    BackendAuthError,
    BackendClientError,
    SessionLimitExceededError,
    WorkerConfigurationError,
)
from medicall_voice.logging_utils import sanitize_text
from medicall_voice.pipeline.session_manager import VoiceSessionManager

router = APIRouter(tags=["voice-worker"])


class _OfferPayload(BaseModel):
    model_config = ConfigDict(populate_by_name=True, extra="ignore")

    sdp: str = Field(min_length=1)
    type: str = Field(min_length=1)
    pc_id: str | None = Field(default=None)
    restart_pc: bool | None = Field(default=None)
    request_data: Any | None = Field(default=None, alias="requestData")

    @field_validator("sdp")
    @classmethod
    def validate_sdp_syntax(cls, v: str) -> str:
        cleaned = v.strip()
        if not (cleaned.startswith("v=0") or "\nv=0" in cleaned or "\r\nv=0" in cleaned):
            raise ValueError("Malformed WebRTC SDP: missing RFC mandatory 'v=0' version line.")
        return v


class _IceCandidatePayload(BaseModel):
    model_config = ConfigDict(populate_by_name=True, extra="ignore")

    candidate: str
    sdp_mid: str = Field(default="", alias="sdpMid")
    sdp_mline_index: int = Field(default=0, alias="sdpMLineIndex")

    @field_validator("candidate")
    @classmethod
    def validate_candidate_syntax(cls, v: str) -> str:
        cleaned = v.strip()
        # Empty string is valid in WebRTC (end-of-candidates indication)
        if cleaned and not cleaned.startswith("candidate:"):
            msg = f"Malformed ICE candidate syntax: {cleaned[:30]}"
            raise ValueError(msg)
        return v


class _PatchPayload(BaseModel):
    pc_id: str = Field(min_length=1)
    candidates: list[_IceCandidatePayload]


def _get_settings(request: Request) -> VoiceWorkerSettings:
    return request.app.state.settings  # type: ignore[no-any-return]


def _get_backend_client(request: Request) -> BackendApiClient:
    return request.app.state.backend_client  # type: ignore[no-any-return]


def _get_session_manager(request: Request) -> VoiceSessionManager:
    return request.app.state.session_manager  # type: ignore[no-any-return]


def _check_internal_auth(request: Request) -> JSONResponse | None:
    settings = _get_settings(request)
    token = settings.internal_service_token
    if not settings.is_internal_token_safe() or not token:
        return JSONResponse(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            content={
                "error": {
                    "code": "INTERNAL_AUTH_NOT_CONFIGURED",
                    "message": "Internal service authentication is not safely configured.",
                }
            },
        )
    provided = request.headers.get("X-Internal-Token")
    if not provided:
        return JSONResponse(
            status_code=status.HTTP_401_UNAUTHORIZED,
            content={
                "error": {
                    "code": "UNAUTHORIZED_INTERNAL_CALL",
                    "message": "Missing X-Internal-Token header.",
                }
            },
        )
    if not hmac.compare_digest(provided.strip().encode("utf-8"), token.strip().encode("utf-8")):
        return JSONResponse(
            status_code=status.HTTP_401_UNAUTHORIZED,
            content={
                "error": {
                    "code": "UNAUTHORIZED_INTERNAL_CALL",
                    "message": "Invalid internal service credentials.",
                }
            },
        )
    return None


def _resolve_client_html_path() -> Path | None:
    root_from_file = Path(__file__).resolve().parents[5]
    for candidate in (
        root_from_file / "apps" / "web" / "dist" / "index.html",
        Path.cwd() / "apps" / "web" / "dist" / "index.html",
        root_from_file / "apps" / "web" / "index.html",
        Path.cwd() / "apps" / "web" / "index.html",
    ):
        if candidate.is_file():
            return candidate
    return None


_CLIENT_HTML_PATH = _resolve_client_html_path()


@router.get("/client", response_class=HTMLResponse)
async def get_web_client() -> HTMLResponse:
    """Serve the MediCall AI browser voice assistant test client."""
    if _CLIENT_HTML_PATH is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Browser client index.html was not found on worker server.",
        )
    html_content = await asyncio.to_thread(_CLIENT_HTML_PATH.read_text, encoding="utf-8")
    return HTMLResponse(content=html_content, status_code=status.HTTP_200_OK)


@router.get("/health")
async def health_check(request: Request) -> dict[str, Any]:
    """Liveness check reporting active sessions and non-secret configuration diagnostics."""
    settings = _get_settings(request)
    session_manager = _get_session_manager(request)
    missing = settings.missing_required_config()
    return {
        "status": "ok",
        "service": "medicall-voice-worker",
        "version": "0.1.0",
        "timestamp_utc": datetime.now(UTC).isoformat(),
        "active_sessions": session_manager.active_session_count,
        "max_concurrent_sessions": settings.max_concurrent_sessions,
        "webrtc_connection_mode": settings.webrtc_connection_mode,
        "live_pipeline_configured": len(missing) == 0,
        "missing_config": missing,
        "llm_model": settings.gemini_model,
        "stt_model": settings.elevenlabs_stt_model,
        "tts_model": settings.elevenlabs_tts_model,
    }


@router.get("/readiness")
async def readiness_check(request: Request, response: Response) -> dict[str, Any]:
    """Strict readiness probe verifying mandatory secrets, config, and backend reachability."""
    settings = _get_settings(request)
    backend_client = _get_backend_client(request)
    session_manager = _get_session_manager(request)

    missing = settings.missing_required_config()
    backend_ready = False
    backend_status = "unreachable"

    try:
        backend_info = await backend_client.check_readiness()
        backend_ready = backend_info.get("status") == "ready"
        backend_status = str(backend_info.get("status", "unknown"))
    except Exception as exc:
        backend_status = exc.__class__.__name__

    ready = len(missing) == 0 and backend_ready
    if not ready:
        response.status_code = status.HTTP_503_SERVICE_UNAVAILABLE

    return {
        "status": "ready" if ready else "not_ready",
        "service": "medicall-voice-worker",
        "timestamp_utc": datetime.now(UTC).isoformat(),
        "active_sessions": session_manager.active_session_count,
        "checks": {
            "provider_config_complete": len(missing) == 0,
            "missing_config": missing,
            "backend_reachable": backend_ready,
            "backend_status": backend_status,
        },
    }


@router.get("/sessions")
async def list_active_sessions(request: Request) -> Response:
    """Return PII-safe status summary of currently active voice call pipelines."""
    auth_err = _check_internal_auth(request)
    if auth_err is not None:
        return auth_err
    session_manager = _get_session_manager(request)
    return JSONResponse(
        status_code=status.HTTP_200_OK,
        content={
            "active_sessions": session_manager.active_session_count,
            "items": session_manager.active_sessions_summary(),
        },
    )


@router.post("/webrtc/offer")
async def handle_webrtc_offer(request: Request) -> Response:
    """Handle SmallWebRTC SDP offer and spin up an isolated per-call Pipecat pipeline."""
    session_manager = _get_session_manager(request)

    try:
        raw_payload = await request.json()
        parsed_offer = _OfferPayload.model_validate(raw_payload)
        if parsed_offer.restart_pc:
            return JSONResponse(
                status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
                content={
                    "error": {
                        "code": "UNSUPPORTED_RESTART_PC",
                        "message": (
                            "Peer connection restart (restart_pc=True) is not supported; "
                            "please initiate a new call session with a fresh offer without pc_id."
                        ),
                    }
                },
            )
        req_data = (
            parsed_offer.request_data
            if parsed_offer.request_data is not None
            else (raw_payload.get("request_data") if isinstance(raw_payload, dict) else None)
        )
        webrtc_request = SmallWebRTCRequest(
            sdp=parsed_offer.sdp,
            type=parsed_offer.type,
            pc_id=parsed_offer.pc_id,
            restart_pc=parsed_offer.restart_pc,
            request_data=req_data,
        )
    except (ValueError, ValidationError, TypeError) as exc:
        return JSONResponse(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            content={"error": {"code": "INVALID_WEBRTC_OFFER", "message": str(exc)}},
        )

    try:
        answer = await session_manager.handle_webrtc_offer(webrtc_request)
        return JSONResponse(status_code=status.HTTP_200_OK, content=answer)
    except WorkerConfigurationError as exc:
        return JSONResponse(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            content={
                "error": {
                    "code": exc.code.value,
                    "message": exc.message,
                    "missing_config": exc.missing_fields,
                }
            },
        )
    except SessionLimitExceededError as exc:
        return JSONResponse(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            content={"error": {"code": exc.code.value, "message": exc.message}},
        )
    except BackendAuthError as exc:
        return JSONResponse(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            content={"error": {"code": exc.code.value, "message": exc.message}},
        )
    except BackendClientError as exc:
        return JSONResponse(
            status_code=status.HTTP_502_BAD_GATEWAY,
            content={"error": {"code": exc.code.value, "message": exc.message}},
        )
    except (ValueError, TypeError) as exc:
        safe_msg = sanitize_text(str(exc), _get_settings(request).secret_values())
        return JSONResponse(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            content={
                "error": {
                    "code": "INVALID_WEBRTC_OFFER",
                    "message": f"Malformed WebRTC SDP offer: {safe_msg}",
                }
            },
        )
    except Exception as exc:
        safe_msg = sanitize_text(str(exc), _get_settings(request).secret_values())
        return JSONResponse(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            content={
                "error": {
                    "code": "WEBRTC_SETUP_ERROR",
                    "message": f"WebRTC connection negotiation failed: {safe_msg}",
                }
            },
        )


@router.patch("/webrtc/offer")
async def handle_webrtc_patch(request: Request) -> Response:
    """Handle trickle ICE candidate updates for an existing SmallWebRTC peer connection."""
    session_manager = _get_session_manager(request)
    try:
        raw_payload = await request.json()
        parsed_patch = _PatchPayload.model_validate(raw_payload)
        patch_request = SmallWebRTCPatchRequest(
            pc_id=parsed_patch.pc_id,
            candidates=[
                IceCandidate(
                    candidate=c.candidate,
                    sdp_mid=c.sdp_mid,
                    sdp_mline_index=c.sdp_mline_index,
                )
                for c in parsed_patch.candidates
            ],
        )
    except (ValueError, ValidationError, TypeError) as exc:
        return JSONResponse(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            content={"error": {"code": "INVALID_ICE_CANDIDATE", "message": str(exc)}},
        )

    try:
        await session_manager.handle_webrtc_patch(patch_request)
        return JSONResponse(status_code=status.HTTP_200_OK, content={"status": "ok"})
    except HTTPException as exc:
        return JSONResponse(
            status_code=exc.status_code,
            content={
                "error": {
                    "code": "PEER_CONNECTION_NOT_FOUND",
                    "message": str(exc.detail),
                }
            },
        )
    except (ValueError, TypeError) as exc:
        safe_msg = sanitize_text(str(exc), _get_settings(request).secret_values())
        return JSONResponse(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            content={
                "error": {
                    "code": "INVALID_ICE_CANDIDATE",
                    "message": f"Malformed ICE candidate: {safe_msg}",
                }
            },
        )
