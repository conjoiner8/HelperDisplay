"""Integration tests for Phase 4A web server wiring and CLI flags."""

from __future__ import annotations

import socket
import time
import urllib.error
import urllib.request
from datetime import datetime, timezone

import pytest

from helperdisplay.app import SimulatorApp, build_parser, main
from helperdisplay.config import ConfigStore
from helperdisplay.display.simulator import SimulatorDisplay

FIXED_UTC = datetime(2026, 12, 28, 9, 15, tzinfo=timezone.utc)


def _get(url: str, *, timeout: float = 2.0) -> tuple[int, str]:
    with urllib.request.urlopen(url, timeout=timeout) as response:
        return response.status, response.read().decode("utf-8")


def _wait_until(predicate, *, timeout: float = 5.0, message: str = "condition not met") -> None:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return
        time.sleep(0.01)
    raise AssertionError(message)


def test_cli_web_flags():
    args = build_parser().parse_args(["--simulator", "--web", "--web-port", "8091"])
    assert args.web is True
    assert args.web_port == 8091

    default = build_parser().parse_args(["--simulator"])
    assert default.web is False
    assert default.web_port is None

    for argv in (
        ["--simulator", "--web-port", "8091"],
        ["--simulator", "--web", "--web-port", "70000"],
    ):
        with pytest.raises(SystemExit) as error:
            main(argv)
        assert error.value.code == 2


def test_waitress_serves_status_while_coordinator_paints(tmp_path):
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
        assert app.web_server is not None
        url = app.web_url
        assert url is not None
        status, body = _get(url + "/")
        assert status == 200
        assert "HelperDisplay" in body
        assert "Web server skeleton" in body

        _wait_until(lambda: app.refresh_count >= 1, message="coordinator did not paint")
        assert (tmp_path / "sim" / "latest.png").exists()
        assert app.status()["running"] is True
    finally:
        app.stop()

    assert app.web_server is None
    assert not app.running
    with pytest.raises((OSError, urllib.error.URLError)):
        _get(url + "/")


def test_web_bind_failure_cleans_up(tmp_path):
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as blocker:
        blocker.bind(("127.0.0.1", 0))
        blocker.listen(1)
        port = blocker.getsockname()[1]

        store = ConfigStore(tmp_path / "config.json")
        app = SimulatorApp(
            store,
            SimulatorDisplay(tmp_path / "sim"),
            wall_clock=lambda: FIXED_UTC,
            ntp_wait_seconds=0.0,
            web=True,
            web_host="127.0.0.1",
            web_port=port,
        )
        with pytest.raises(OSError):
            app.start()

        assert app.web_server is None
        assert not app.running
        assert not store.watching
