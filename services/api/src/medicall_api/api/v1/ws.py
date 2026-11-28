"""Real-time WebSocket event subscription endpoint."""

from __future__ import annotations

import asyncio
import json

from fastapi import APIRouter, WebSocket, WebSocketDisconnect, status

from medicall_api.config import Settings
from medicall_api.db.base import utc_now
from medicall_api.services.event_hub import InMemoryWebSocketEventHub

router = APIRouter(tags=["realtime"])


def _is_ws_origin_allowed(websocket: WebSocket, settings: Settings) -> bool:
    """Validate browser Origin header against configured CORS origins when present."""
    origin = (websocket.headers.get("origin") or "").strip().rstrip("/")
    if not origin:
        # Non-browser clients / ASGI test clients may omit Origin; disallow in production only
        # if browser enforcement is expected, while keeping server-to-server/CLI functional.
        return True
    allowed = {item.strip().rstrip("/") for item in settings.cors_origins}
    return "*" in allowed or origin in allowed


@router.websocket("/ws/v1/events")
async def websocket_events(websocket: WebSocket) -> None:
    """Stream real-time sanitized domain and call telemetry events to dashboard clients."""
    settings: Settings = websocket.app.state.settings
    if not _is_ws_origin_allowed(websocket, settings):
        await websocket.close(code=status.WS_1008_POLICY_VIOLATION)
        return
    hub: InMemoryWebSocketEventHub = websocket.app.state.event_hub
    client_id = await hub.connect(websocket)

    try:
        while True:
            try:
                raw_text = await asyncio.wait_for(
                    websocket.receive_text(),
                    timeout=hub.heartbeat_interval_secs,
                )
            except TimeoutError:
                await hub.emit_heartbeat(client_id)
                continue

            try:
                payload = json.loads(raw_text)
            except json.JSONDecodeError:
                await hub.send_direct_text(
                    client_id,
                    json.dumps(
                        {
                            "type": "error",
                            "code": "INVALID_WS_MESSAGE",
                            "message": "Expected valid JSON frame.",
                        }
                    ),
                )
                continue

            if not isinstance(payload, dict):
                await hub.send_direct_text(
                    client_id,
                    json.dumps(
                        {
                            "type": "error",
                            "code": "INVALID_WS_MESSAGE",
                            "message": "Expected JSON object frame.",
                        }
                    ),
                )
                continue

            if payload.get("type") == "ping":
                await hub.send_direct_text(
                    client_id,
                    json.dumps(
                        {
                            "type": "pong",
                            "timestamp": utc_now().isoformat(),
                        }
                    ),
                )
            else:
                await hub.send_direct_text(
                    client_id,
                    json.dumps(
                        {
                            "type": "error",
                            "code": "UNSUPPORTED_WS_COMMAND",
                            "message": "Only ping frames are accepted on this stream.",
                        }
                    ),
                )
    except WebSocketDisconnect:
        pass
    finally:
        await hub.disconnect(client_id)
