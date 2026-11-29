"""Environment configuration and validation for the MediCall voice worker."""

from __future__ import annotations

from functools import lru_cache
from typing import Literal

from aiortc import RTCIceServer
from pydantic import Field, field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict


class VoiceWorkerSettings(BaseSettings):
    """Typed runtime settings loaded cleanly from process env or .env files."""

    model_config = SettingsConfigDict(
        env_file=(".env", "services/voice-worker/.env"),
        env_file_encoding="utf-8",
        extra="ignore",
        populate_by_name=True,
    )

    # HTTP / WebRTC signaling server
    app_env: Literal["development", "test", "staging", "production"] = Field(default="development")
    voice_worker_host: str = Field(default="127.0.0.1")
    voice_worker_port: int = Field(default=8001, ge=1, le=65535)
    voice_worker_public_url: str = Field(default="http://127.0.0.1:8001")
    cors_origins_raw: str | None = Field(default=None, alias="CORS_ORIGINS")
    cors_allowed_origins_raw: str = Field(
        default="http://localhost:5173,http://127.0.0.1:5173",
        alias="CORS_ALLOWED_ORIGINS",
    )
    max_concurrent_sessions: int = Field(default=16, ge=1, le=200)
    log_level: str = Field(default="INFO")

    # Backend control-plane service contract
    backend_api_base_url: str = Field(default="http://127.0.0.1:8000")
    internal_service_token: str | None = Field(default=None)
    backend_connect_timeout_secs: float = Field(default=3.0, gt=0.1, le=15.0)
    backend_request_timeout_secs: float = Field(default=10.0, gt=0.5, le=60.0)
    backend_max_read_retries: int = Field(default=2, ge=0, le=5)
    backend_retry_backoff_secs: float = Field(default=0.25, ge=0.05, le=5.0)
    tool_call_timeout_secs: float = Field(default=15.0, ge=1.0, le=60.0)

    # ElevenLabs Realtime STT & TTS
    elevenlabs_api_key: str | None = Field(default=None)
    elevenlabs_stt_model: str = Field(default="scribe_v2_realtime")
    elevenlabs_tts_model: str = Field(default="eleven_flash_v2_5")
    elevenlabs_voice_id: str | None = Field(default=None)
    elevenlabs_stt_sample_rate: int = Field(default=16000, ge=8000, le=48000)
    elevenlabs_tts_sample_rate: int = Field(default=24000, ge=8000, le=48000)
    elevenlabs_stt_language: str = Field(default="en")

    # Google Gemini LLM
    gemini_api_key: str | None = Field(default=None)
    google_api_key: str | None = Field(default=None)
    gemini_model: str = Field(default="gemini-2.5-flash")
    gemini_fallback_model: str | None = Field(default="gemini-3.5-flash-lite")
    gemini_max_transient_retries: int = Field(default=2, ge=0, le=5)
    gemini_temperature: float = Field(default=0.2, ge=0.0, le=2.0)
    gemini_thinking_budget: int = Field(default=0, ge=0, le=24576)
    llm_stream_idle_timeout_secs: float = Field(default=20.0, gt=1.0, le=120.0)

    # VAD, Turn Management, and Timeouts
    pipecat_vad_confidence: float = Field(default=0.7, ge=0.1, le=1.0)
    pipecat_vad_start_secs: float = Field(default=0.2, ge=0.05, le=2.0)
    pipecat_vad_stop_secs: float = Field(default=0.2, ge=0.05, le=2.0)
    pipecat_vad_min_volume: float = Field(default=0.6, ge=0.0, le=1.0)
    smart_turn_cpu_count: int = Field(default=1, ge=1, le=8)
    user_turn_stop_timeout_secs: float = Field(default=4.0, ge=0.5, le=30.0)
    user_waiting_timeout_secs: float = Field(default=10.0, ge=1.0, le=60.0)
    user_idle_timeout_secs: float = Field(default=20.0, ge=2.0, le=120.0)
    pipeline_idle_timeout_secs: float = Field(default=300.0, ge=30.0, le=3600.0)
    pipeline_cancel_timeout_secs: float = Field(default=10.0, ge=1.0, le=60.0)
    pipeline_enable_metrics: bool = Field(default=True)

    # Clinic / Domain Defaults
    clinic_name: str = Field(default="MediCall Clinic")
    clinic_timezone: str = Field(default="Asia/Kolkata")

    # WebRTC ICE Servers
    webrtc_stun_urls: str | None = Field(default=None)
    webrtc_stun_url: str | None = Field(default="stun:stun.l.google.com:19302")
    webrtc_turn_url: str | None = Field(default=None)
    webrtc_turn_username: str | None = Field(default=None)
    webrtc_turn_credential: str | None = Field(default=None)
    webrtc_connection_mode: Literal["single", "multiple"] = Field(default="multiple")

    @field_validator(
        "internal_service_token",
        "elevenlabs_api_key",
        "elevenlabs_voice_id",
        "gemini_api_key",
        "google_api_key",
        "gemini_fallback_model",
        "webrtc_stun_urls",
        "webrtc_stun_url",
        "webrtc_turn_url",
        "webrtc_turn_username",
        "webrtc_turn_credential",
        mode="before",
    )
    @classmethod
    def _normalize_optional_secret(cls, value: str | None) -> str | None:
        if value is None:
            return None
        cleaned = value.strip()
        if (
            not cleaned
            or cleaned.startswith("replace-with-")
            or cleaned.startswith("change_me_")
            or cleaned.startswith("your_")
        ):
            return None
        return cleaned

    @property
    def effective_gemini_api_key(self) -> str | None:
        return self.gemini_api_key or self.google_api_key

    @property
    def cors_allowed_origins(self) -> list[str]:
        raw = self.cors_origins_raw or self.cors_allowed_origins_raw
        origins = [item.strip() for item in raw.split(",") if item.strip()]
        return origins or ["http://localhost:5173"]

    @property
    def normalized_backend_url(self) -> str:
        return self.backend_api_base_url.rstrip("/")

    def ice_servers(self) -> list[RTCIceServer]:
        """Build ordered STUN/TURN ICE server configuration for SmallWebRTC."""
        servers: list[RTCIceServer] = []
        raw_stun = self.webrtc_stun_urls or self.webrtc_stun_url or ""
        stun_urls = [item.strip() for item in raw_stun.split(",") if item.strip()]
        if stun_urls:
            servers.append(RTCIceServer(urls=stun_urls))
        if self.webrtc_turn_url:
            servers.append(
                RTCIceServer(
                    urls=self.webrtc_turn_url,
                    username=self.webrtc_turn_username,
                    credential=self.webrtc_turn_credential,
                )
            )
        return servers

    def secret_values(self) -> tuple[str, ...]:
        """Collect all configured secret strings for log/event redaction."""
        candidates = (
            self.elevenlabs_api_key,
            self.gemini_api_key,
            self.google_api_key,
            self.internal_service_token,
            self.webrtc_turn_credential,
        )
        return tuple(value for value in candidates if value)

    def is_internal_token_safe(self) -> bool:
        """Return True if internal token is non-empty and not an insecure default in prod."""
        token = (self.internal_service_token or "").strip()
        if not token:
            return False
        return not (
            self.app_env in {"staging", "production"} and token == "dev-internal-token-change-me"
        )

    def missing_required_config(self) -> list[str]:
        """Return names of mandatory runtime settings missing before handling live calls."""
        missing: list[str] = []
        if not self.normalized_backend_url:
            missing.append("BACKEND_API_BASE_URL")
        if not self.is_internal_token_safe():
            missing.append("INTERNAL_SERVICE_TOKEN")
        if not self.elevenlabs_api_key:
            missing.append("ELEVENLABS_API_KEY")
        if not self.elevenlabs_voice_id:
            missing.append("ELEVENLABS_VOICE_ID")
        if not self.effective_gemini_api_key:
            missing.append("GEMINI_API_KEY")
        return missing

    @property
    def is_live_pipeline_configured(self) -> bool:
        return len(self.missing_required_config()) == 0


@lru_cache(maxsize=1)
def get_voice_settings() -> VoiceWorkerSettings:
    """Return cached voice worker settings instance."""
    return VoiceWorkerSettings()
