"""Integration test: web save triggers a full display refresh while Waitress serves."""

from __future__ import annotations

import copy
import json
import time
import urllib.request
from datetime import datetime, timezone

from helperdisplay.app import SimulatorApp
from helperdisplay.config import ConfigStore
from helperdisplay.display.simulator import SimulatorDisplay

FIXED_UTC = datetime(2026, 12, 28, 9, 15, tzinfo=timezone.utc)


def _wait_until(predicate, *, timeout: float = 6.0, message: str = "condition not met") -> None:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return
        time.sleep(0.01)
    raise AssertionError(message)


def _request(url: str, *, method: str = "GET", payload=None, headers=None):
    data = None
    request_headers = dict(headers or {})
    if payload is not None:
        data = json.dumps(payload).encode("utf-8")
        request_headers["Content-Type"] = "application/json"
    request = urllib.request.Request(url, data=data, method=method, headers=request_headers)
    with urllib.request.urlopen(request, timeout=3.0) as response:
        return response.status, response.read(), dict(response.headers)


def test_web_save_and_restore_request_full_display_refresh(tmp_path):
    store = ConfigStore(tmp_path / "config.json")
    display = SimulatorDisplay(tmp_path / "sim")
    app = SimulatorApp(
        store,
        display,
        wall_clock=lambda: FIXED_UTC,
        ntp_wait_seconds=0.0,
        web=True,
        web_host="127.0.0.1",
        web_port=0,
    )
    try:
        app.start()
        url = app.web_url
        assert url is not None
        _wait_until(lambda: app.refresh_count >= 1)
        boot_refreshes = app.refresh_count

        status, raw, _headers = _request(url + "/api/config")
        assert status == 200
        draft = json.loads(raw)
        draft["children"][0]["name"] = "Alice"
        status, raw, _headers = _request(url + "/api/config", method="PUT", payload=draft)
        assert status == 200
        assert store.config.children[0].name == "Alice"
        _wait_until(
            lambda: app.refresh_count > boot_refreshes
            and app.status()["last_refresh_reason"] == "config"
            and app.status()["last_refresh_action"] == "full"
        )

        status, raw, headers = _request(url + "/api/preview")
        assert status == 200
        assert headers.get("Content-Type", "").startswith("image/png")
        assert raw[:8] == b"\x89PNG\r\n\x1a\n"

        backup = copy.deepcopy(json.loads(_request(url + "/api/config")[1]))
        backup["children"][0]["name"] = "Bob"
        refreshes = app.refresh_count
        status, raw, _headers = _request(
            url + "/api/config/restore", method="POST", payload=backup
        )
        assert status == 200
        assert store.config.children[0].name == "Bob"
        _wait_until(
            lambda: app.refresh_count > refreshes
            and app.status()["last_refresh_reason"] == "config"
            and app.status()["last_refresh_action"] == "full"
        )
    finally:
        app.stop()
    assert app.web_server is None
    assert not app.running
