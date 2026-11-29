"""Local ASGI reverse proxy unifying MediCall API and Voice Worker behind one port."""

from __future__ import annotations

import asyncio
import contextlib
import os
from collections.abc import AsyncIterator

import httpx
import websockets
from starlette.applications import Starlette
from starlette.requests import Request
from starlette.responses import JSONResponse, Response
from starlette.routing import Route, WebSocketRoute
from starlette.websockets import WebSocket, WebSocketDisconnect
from websockets.exceptions import ConnectionClosed, InvalidStatus

_API_UPSTREAM = os.getenv("GATEWAY_API_URL", "http://127.0.0.1:18000").rstrip("/")
_WS_UPSTREAM = os.getenv("GATEWAY_WS_URL", "ws://127.0.0.1:18000").rstrip("/")
_VOICE_UPSTREAM = os.getenv("GATEWAY_VOICE_URL", "http://127.0.0.1:18001").rstrip("/")

_HOP_BY_HOP_HEADERS = frozenset(
    {
        "connection",
        "keep-alive",
        "proxy-authenticate",
        "proxy-authorization",
        "te",
        "trailers",
        "transfer-encoding",
        "upgrade",
        "host",
        "content-length",
        "content-encoding",
        "accept-encoding",
    }
)


def _resolve_http_upstream(path: str) -> str:
    """Route REST API paths to FastAPI and WebRTC/health paths to Voice Worker."""
    if path == "/api" or path.startswith("/api/") or path in {"/docs", "/redoc", "/openapi.json"}:
        return _API_UPSTREAM
    return _VOICE_UPSTREAM


def _filter_headers(headers: httpx.Headers | dict[str, str]) -> dict[str, str]:
    """Strip hop-by-hop and encoding headers before forwarding HTTP payloads."""
    return {key: value for key, value in headers.items() if key.lower() not in _HOP_BY_HOP_HEADERS}


async def _proxy_http(request: Request) -> Response:
    """Forward HTTP requests to the matching local backend service."""
    upstream = _resolve_http_upstream(request.url.path)
    target_url = f"{upstream}{request.url.path}"
    if request.url.query:
        target_url = f"{target_url}?{request.url.query}"

    body = await request.body()
    client: httpx.AsyncClient = request.app.state.http_client
    try:
        upstream_resp = await client.request(
            method=request.method,
            url=target_url,
            headers=_filter_headers(dict(request.headers)),
            content=body,
        )
    except httpx.RequestError as exc:
        return JSONResponse(
            status_code=502,
            content={
                "error": {
                    "code": "UPSTREAM_UNAVAILABLE",
                    "message": f"Local upstream service unreachable: {exc}",
                }
            },
        )

    return Response(
        content=upstream_resp.content,
        status_code=upstream_resp.status_code,
        headers=_filter_headers(upstream_resp.headers),
    )


async def _relay_ws_frames(client_ws: WebSocket, upstream_ws: websockets.ClientConnection) -> None:
    """Relay WebSocket messages bidirectionally until either peer closes."""

    async def _client_to_upstream() -> None:
        try:
            while True:
                message = await client_ws.receive()
                msg_type = message.get("type")
                if msg_type == "websocket.disconnect":
                    break
                if message.get("text") is not None:
                    await upstream_ws.send(str(message["text"]))
                elif message.get("bytes") is not None:
                    await upstream_ws.send(bytes(message["bytes"]))
        except (WebSocketDisconnect, ConnectionClosed):
            pass

    async def _upstream_to_client() -> None:
        try:
            async for payload in upstream_ws:
                if isinstance(payload, bytes):
                    await client_ws.send_bytes(payload)
                else:
                    await client_ws.send_text(str(payload))
        except (WebSocketDisconnect, ConnectionClosed):
            pass

    tasks = [
        asyncio.create_task(_client_to_upstream()),
        asyncio.create_task(_upstream_to_client()),
    ]
    _, pending = await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
    for task in pending:
        task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await task


async def _proxy_ws(websocket: WebSocket) -> None:
    """Forward WebSocket event streams while preserving browser Origin headers."""
    upstream_url = f"{_WS_UPSTREAM}{websocket.url.path}"
    if websocket.url.query:
        upstream_url = f"{upstream_url}?{websocket.url.query}"

    origin = (websocket.headers.get("origin") or "").strip()
    extra_headers = {"Origin": origin} if origin else {}
    try:
        async with websockets.connect(
            upstream_url,
            additional_headers=extra_headers,
        ) as upstream_ws:
            await websocket.accept()
            await _relay_ws_frames(websocket, upstream_ws)
    except (InvalidStatus, ConnectionClosed, OSError):
        with contextlib.suppress(RuntimeError):
            await websocket.close(code=1008)


@contextlib.asynccontextmanager
async def _lifespan(app: Starlette) -> AsyncIterator[None]:
    """Manage the shared httpx client pool cleanly across gateway startup and shutdown."""
    client = httpx.AsyncClient(timeout=httpx.Timeout(120.0, connect=5.0))
    app.state.http_client = client
    try:
        yield
    finally:
        await client.aclose()


_HTTP_METHODS = ["GET", "POST", "PUT", "PATCH", "DELETE", "OPTIONS", "HEAD"]

app = Starlette(
    lifespan=_lifespan,
    routes=[
        WebSocketRoute("/ws/{path:path}", _proxy_ws),
        Route("/", _proxy_http, methods=_HTTP_METHODS),
        Route("/{path:path}", _proxy_http, methods=_HTTP_METHODS),
    ],
)
