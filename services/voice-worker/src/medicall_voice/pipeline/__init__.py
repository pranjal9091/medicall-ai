"""Pipecat pipeline assembly and session management for MediCall AI."""

from medicall_voice.pipeline.builder import VoicePipelineBundle, build_voice_pipeline
from medicall_voice.pipeline.observers import AgentStateObserver, LatencySummary
from medicall_voice.pipeline.phone_gate import PhoneVerificationGateProcessor
from medicall_voice.pipeline.session_manager import CallSessionRunner, VoiceSessionManager

__all__ = [
    "AgentStateObserver",
    "CallSessionRunner",
    "LatencySummary",
    "PhoneVerificationGateProcessor",
    "VoicePipelineBundle",
    "VoiceSessionManager",
    "build_voice_pipeline",
]
