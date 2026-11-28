"""Outbox-ready event publisher protocol and bounded in-memory WebSocket hub."""

from __future__ import annotations

import asyncio
import contextlib
from dataclasses import dataclass, field
from typing import Any, Protocol

from fastapi import WebSocket

from medicall_api.db.base import new_uuid, utc_now
from medicall_api.logging_utils import (
    configure_logging,
    mask_indian_phone,
    mask_phone_in_text,
)
from medicall_api.schemas.events import RealtimeEventEnvelope, RealtimeEventType

_SENSITIVE_KEY_TOKENS = (
    "token",
    "secret",
    "password",
    "api_key",
    "apikey",
    "authorization",
    "credential",
)


def sanitize_event_payload(value: Any) -> Any:
    """Recursively mask raw phone numbers and redact secrets before broadcasting or persisting."""
    if isinstance(value, dict):
        sanitized: dict[str, Any] = {}
        for raw_key, item in value.items():
            key_str = str(raw_key)
            key_lower = key_str.lower()
            if any(tok in key_lower for tok in _SENSITIVE_KEY_TOKENS):
                sanitized[key_str] = "[REDACTED]"
            elif key_lower in {"caller_phone_e164", "caller_phone", "phone", "raw_phone"}:
                sanitized[key_str] = (
                    mask_indian_phone(item) if isinstance(item, str) and item else item
                )
            else:
                sanitized[key_str] = sanitize_event_payload(item)
        return sanitized
    if isinstance(value, list):
        return [sanitize_event_payload(v) for v in value]
    if isinstance(value, str):
        return mask_phone_in_text(value)
    return value


class DomainEventPublisher(Protocol):
    """Outbox-ready interface for publishing post-commit domain and telemetry events."""

    async def publish(self, event: RealtimeEventEnvelope) -> None:
        """Publish a sanitized event after durable persistence succeeds."""


class NullEventPublisher:
    """No-op event publisher useful in isolated unit tests."""

    async def publish(self, event: RealtimeEventEnvelope) -> None:
        return None


@dataclass(slots=True)
class _WebSocketClient:
    client_id: str
    websocket: WebSocket
    queue: asyncio.Queue[str]
    sender_task: asyncio.Task[None] | None = field(default=None)


class InMemoryWebSocketEventHub:
    """Single-process bounded WebSocket broadcast hub.

    Reliability note:
    - Delivery is best-effort for active connections in the current process.
    - Slow clients whose outbound queue reaches `max_queue_size` are disconnected
      with code 1008 to protect healthy clients and memory bounds.
    - Reconnecting clients recover missed state from REST snapshot endpoints.
    """

    def __init__(
        self,
        *,
        max_queue_size: int = 100,
        send_timeout_secs: float = 2.0,
        heartbeat_interval_secs: float = 20.0,
    ) -> None:
        self._max_queue_size = max_queue_size
        self._send_timeout_secs = send_timeout_secs
        self._heartbeat_interval_secs = heartbeat_interval_secs
        self._clients: dict[str, _WebSocketClient] = {}
        self._lock = asyncio.Lock()
        self._logger = configure_logging()

    @property
    def connection_count(self) -> int:
        return len(self._clients)

    @property
    def heartbeat_interval_secs(self) -> float:
        return self._heartbeat_interval_secs

    async def connect(self, websocket: WebSocket) -> str:
        """Accept and register a WebSocket client with a bounded outbound queue."""
        await websocket.accept()
        client_id = new_uuid()
        client = _WebSocketClient(
            client_id=client_id,
            websocket=websocket,
            queue=asyncio.Queue(maxsize=self._max_queue_size),
        )
        client.sender_task = asyncio.create_task(
            self._sender_loop(client),
            name=f"ws-sender-{client_id[:8]}",
        )
        async with self._lock:
            self._clients[client_id] = client
        return client_id

    async def disconnect(self, client_id: str, *, code: int = 1000) -> None:
        """Unregister client, cancel its sender loop, and close its WebSocket safely."""
        async with self._lock:
            client = self._clients.pop(client_id, None)
        if client is None:
            return
        if client.sender_task is not None and not client.sender_task.done():
            current = asyncio.current_task()
            if client.sender_task is not current:
                client.sender_task.cancel()
                with contextlib.suppress(asyncio.CancelledError):
                    await client.sender_task
        with contextlib.suppress(Exception):
            await client.websocket.close(code=code)

    async def publish(self, event: RealtimeEventEnvelope) -> None:
        """Sanitize and enqueue an event for all active clients without blocking."""
        sanitized_event = event.model_copy(update={"data": sanitize_event_payload(event.data)})
        payload_text = sanitized_event.model_dump_json()

        async with self._lock:
            snapshot = list(self._clients.values())

        slow_clients: list[str] = []
        for client in snapshot:
            try:
                client.queue.put_nowait(payload_text)
            except asyncio.QueueFull:
                slow_clients.append(client.client_id)

        for cid in slow_clients:
            self._logger.warning("Disconnecting slow WebSocket client %s (queue full)", cid)
            await self.disconnect(cid, code=1008)

    async def send_direct(self, client_id: str, event: RealtimeEventEnvelope) -> None:
        """Send an envelope to one specific client if connected."""
        sanitized_event = event.model_copy(update={"data": sanitize_event_payload(event.data)})
        await self.send_direct_text(client_id, sanitized_event.model_dump_json())

    async def send_direct_text(self, client_id: str, payload_text: str) -> None:
        """Enqueue raw JSON text onto a specific client's single-writer outbound queue."""
        async with self._lock:
            client = self._clients.get(client_id)
        if client is None:
            return
        try:
            client.queue.put_nowait(payload_text)
        except asyncio.QueueFull:
            await self.disconnect(client_id, code=1008)

    async def emit_heartbeat(self, client_id: str) -> None:
        """Push a structured HEARTBEAT frame to an idle client."""
        await self.send_direct(
            client_id,
            RealtimeEventEnvelope(
                event_type=RealtimeEventType.HEARTBEAT,
                timestamp=utc_now(),
                call_id=None,
                data={"status": "alive"},
            ),
        )

    async def close_all(self) -> None:
        """Gracefully terminate all connected WebSocket clients during shutdown."""
        async with self._lock:
            client_ids = list(self._clients.keys())
        for cid in client_ids:
            await self.disconnect(cid, code=1001)

    async def _sender_loop(self, client: _WebSocketClient) -> None:
        try:
            while True:
                payload = await client.queue.get()
                await asyncio.wait_for(
                    client.websocket.send_text(payload),
                    timeout=self._send_timeout_secs,
                )
        except asyncio.CancelledError:
            raise
        except Exception:
            await self.disconnect(client.client_id, code=1001)
