"""Unit tests for the unified local development reverse-proxy gateway."""

from __future__ import annotations

import importlib.util
import sys
from pathlib import Path
from types import ModuleType

from starlette.testclient import TestClient


def _load_gateway_module() -> ModuleType:
    gateway_path = Path(__file__).resolve().parents[2] / "deploy" / "local_gateway.py"
    spec = importlib.util.spec_from_file_location("local_gateway", gateway_path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules["local_gateway"] = module
    spec.loader.exec_module(module)
    return module


def test_local_gateway_routes_paths_and_filters_headers() -> None:
    gateway = _load_gateway_module()

    assert gateway._resolve_http_upstream("/api/v1/health") == gateway._API_UPSTREAM
    assert gateway._resolve_http_upstream("/api/v1/appointments") == gateway._API_UPSTREAM
    assert gateway._resolve_http_upstream("/health") == gateway._VOICE_UPSTREAM
    assert gateway._resolve_http_upstream("/webrtc/offer") == gateway._VOICE_UPSTREAM

    filtered = gateway._filter_headers(
        {
            "Content-Type": "application/json",
            "Content-Length": "128",
            "Content-Encoding": "gzip",
            "Access-Control-Allow-Origin": "https://medicall-ai.vercel.app",
            "Transfer-Encoding": "chunked",
        }
    )
    assert filtered == {
        "Content-Type": "application/json",
        "Access-Control-Allow-Origin": "https://medicall-ai.vercel.app",
    }


def test_local_gateway_returns_json_502_when_upstream_unavailable() -> None:
    gateway = _load_gateway_module()
    gateway._API_UPSTREAM = "http://127.0.0.1:59991"

    with TestClient(gateway.app) as client:
        resp = client.get("/api/v1/health")
        assert resp.status_code == 502
        payload = resp.json()
        assert payload["error"]["code"] == "UPSTREAM_UNAVAILABLE"
