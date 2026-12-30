"""Unit tests for the Phase 4A web server skeleton and request guards."""

from __future__ import annotations

import threading
from datetime import datetime, timezone

from helperdisplay.app import SimulatorApp
from helperdisplay.config import ConfigStore
from helperdisplay.display.simulator import SimulatorDisplay
from helperdisplay.web.server import WebServer, create_app

FIXED_UTC = datetime(2026, 12, 28, 9, 15, tzinfo=timezone.utc)


def _make_runtime(tmp_path):
    store = ConfigStore(tmp_path / "config.json")
    store.load()
    app = SimulatorApp(store, SimulatorDisplay(tmp_path / "sim"), wall_clock=lambda: FIXED_UTC)
    return store, app


def test_status_page_uses_only_local_assets(tmp_path):
    _, app = _make_runtime(tmp_path)
    client = create_app(app.store, app).test_client()

    response = client.get("/")
    body = response.get_data(as_text=True)

    assert response.status_code == 200
    assert "HelperDisplay" in body
    assert "Web address" in body
    assert "/static/style.css" in body
    assert "/static/app.js" in body
    assert "cdn." not in body.lower()
    assert "https://" not in body
    assert client.get("/static/style.css").status_code == 200
    assert client.get("/static/app.js").status_code == 200


def test_security_headers_and_no_cors(tmp_path):
    _, app = _make_runtime(tmp_path)
    client = create_app(app.store, app).test_client()

    response = client.get("/")

    assert response.headers["X-Content-Type-Options"] == "nosniff"
    assert response.headers["X-Frame-Options"] == "DENY"
    assert response.headers["Referrer-Policy"] == "same-origin"
    assert response.headers["Cache-Control"] == "no-store"
    assert "Access-Control-Allow-Origin" not in response.headers


def test_write_requests_reject_non_json_and_cross_origin(tmp_path):
    _, app = _make_runtime(tmp_path)
    client = create_app(app.store, app).test_client()

    form = client.post("/", data="a=b", content_type="application/x-www-form-urlencoded")
    assert form.status_code == 415
    assert form.get_json()["error"]["code"] == "unsupported_media_type"

    cross_origin = client.post("/", json={}, headers={"Origin": "http://evil.example"})
    assert cross_origin.status_code == 403
    assert cross_origin.get_json()["error"]["code"] == "forbidden_origin"

    cross_referer = client.post("/", json={}, headers={"Referer": "http://evil.example/form"})
    assert cross_referer.status_code == 403

    same_origin = client.post("/", json={}, headers={"Origin": "http://localhost"})
    assert same_origin.status_code == 405  # passed the guard; / is GET-only in 4A


def test_api_errors_return_json(tmp_path):
    _, app = _make_runtime(tmp_path)
    client = create_app(app.store, app).test_client()

    missing = client.get("/api/not-there")
    assert missing.status_code == 404
    assert missing.get_json()["error"]["code"] == "not_found"

    disallowed = client.delete("/api/config")
    assert disallowed.status_code == 415


def test_web_server_lifecycle_with_injected_factory():
    calls = []

    class FakeWaitress:
        effective_port = "8123"

        def __init__(self, wsgi_app, **kwargs):
            calls.append((wsgi_app, kwargs))
            self._stop = threading.Event()

        def run(self):
            calls.append("run")
            self._stop.wait(timeout=5.0)

        def close(self):
            calls.append("close")
            self._stop.set()

    wsgi = object()
    server = WebServer(wsgi, host="127.0.0.1", port=8123, server_factory=FakeWaitress)
    assert server.host == "127.0.0.1"
    assert server.port == 8123
    assert not server.running

    server.start()
    assert server.running
    assert calls[-1] == "run"
    assert calls[0][1]["clear_untrusted_proxy_headers"] is True
    assert calls[0][1]["expose_tracebacks"] is False

    server.stop()
    assert not server.running
    assert calls[-1] == "close"

    try:
        server.start()
    except RuntimeError:
        pass
    else:
        raise AssertionError("restarting a stopped WebServer must be rejected")
