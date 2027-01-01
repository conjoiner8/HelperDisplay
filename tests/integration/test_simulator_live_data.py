"""Integration tests for simulator mode with optional live data wired in.

All upstream providers are faked in-process, so these tests never touch the
network. The default simulator remains offline (covered by the existing
test_simulator_app.py suite).
"""

from __future__ import annotations

import copy
import json
import threading
import time
from datetime import datetime, timezone
from types import SimpleNamespace

import httpx
import pytest

import helperdisplay.app as app_module
from helperdisplay.app import (
    DEFAULT_DEV_STATE_PATH,
    DEFAULT_DEV_STATUS_PATH,
    SimulatorApp,
    build_parser,
    main,
)
from helperdisplay.config import ConfigStore
from helperdisplay.display.simulator import SimulatorDisplay
from helperdisplay.providers.http import JsonHttpClient
from helperdisplay.providers.postcodes import PostcodeService
from helperdisplay.providers.service import DataService
from helperdisplay.providers.trains_darwin import LDBWS_USER_AGENT, TrainService
from helperdisplay.providers.weather_openmeteo import WeatherService
from helperdisplay.state import StateStore

from conftest import load_fixture

pytestmark = pytest.mark.simulator

SECRET = "integration-sim-rdm-key-do-not-leak-54321"
TRAIN_BASE = "https://ldbws.example.test/api/20220120"
POSTCODES = {
    "SM6XXX": "postcodes_sm6_xxx.json",
    "SE19SP": "postcodes_se1_9sp.json",
}
HOME_LAT = 51.362261
CENTRAL_LAT = 51.504676


def wait_until(predicate, *, timeout: float = 5.0, message: str = "condition not met") -> None:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return
        time.sleep(0.01)
    raise AssertionError(message)


class OfflineProviders:
    """One fake HTTP transport covering postcodes.io, Open-Meteo and LDBWS."""

    def __init__(self) -> None:
        self.lock = threading.Lock()
        self.requests: list[httpx.Request] = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        with self.lock:
            self.requests.append(request)
        host = request.url.host
        if host == "api.postcodes.io":
            compact = request.url.path.rstrip("/").rsplit("/", 1)[-1]
            name = POSTCODES.get(compact)
            if name is None:
                return httpx.Response(404)
            return httpx.Response(200, json=load_fixture(name))
        if host == "api.open-meteo.com":
            latitude = float(request.url.params["latitude"])
            name = (
                "openmeteo_home.json"
                if abs(latitude - HOME_LAT) < 0.02
                else "openmeteo_central.json"
            )
            return httpx.Response(200, json=load_fixture(name))
        if host == "ldbws.example.test":
            crs = request.url.path.rstrip("/").rsplit("/", 1)[-1]
            if crs == "WLT":
                return httpx.Response(200, json=load_fixture("ldbws_wlt_board.json"))
            if crs == "CSH":
                return httpx.Response(200, json=load_fixture("ldbws_csh_board.json"))
            return httpx.Response(404)
        return httpx.Response(500)

    def count(self, host: str, suffix: str | None = None) -> int:
        with self.lock:
            return sum(
                1
                for request in self.requests
                if request.url.host == host
                and (suffix is None or request.url.path.endswith(suffix))
            )


def make_data_service(
    tmp_path,
    *,
    key: str = SECRET,
    network: OfflineProviders | None = None,
    state_path=None,
    status_path=None,
):
    state_path = state_path or (tmp_path / "state.json")
    status_path = status_path or (tmp_path / "status.json")
    store = StateStore(state_path)
    store.load()
    net = network or OfflineProviders()

    def http(**kwargs) -> JsonHttpClient:
        options = {
            "transport": httpx.MockTransport(net),
            "max_attempts": 1,
            "sleep": lambda _: None,
            "connect_timeout": 1.0,
            "read_timeout": 1.0,
        }
        options.update(kwargs)
        return JsonHttpClient(**options)

    real_now = {"value": datetime.now(timezone.utc)}

    def clock() -> datetime:
        return real_now["value"]

    postcodes = PostcodeService(store, http(), clock=clock)
    weather = WeatherService(store, http(), clock=clock)
    trains = TrainService(
        store,
        http(user_agent=LDBWS_USER_AGENT),
        clock=clock,
        api_key=key,
        env={},
        base_url=TRAIN_BASE,
        poll_deadline_seconds=1.0,
    )
    data = DataService(
        store,
        postcodes,
        weather,
        trains,
        clock=clock,
        train_poll_seconds=0.1,
        train_deadline_seconds=1.0,
        weather_recheck_seconds=0.05,
        status_path=status_path,
    )
    return SimpleNamespace(
        service=data,
        store=store,
        network=net,
        state_path=state_path,
        status_path=status_path,
    )


def test_simulator_defaults_stay_offline_without_data_service(tmp_path):
    store = ConfigStore(tmp_path / "config.json")
    display = SimulatorDisplay(tmp_path / "sim")
    app = SimulatorApp(store, display)
    assert app.data_service is None
    app.run(once=True)
    assert app.refresh_count == 1
    assert not (tmp_path / "state.json").exists()
    assert not (tmp_path / "status.json").exists()


def test_one_shot_with_data_service_refreshes_synchronously(tmp_path):
    world = make_data_service(tmp_path)
    store = ConfigStore(tmp_path / "config.json")
    display = SimulatorDisplay(tmp_path / "sim")
    app = SimulatorApp(store, display, data_service=world.service)

    app.run(once=True)

    assert app.refresh_count == 1
    assert not app.running
    assert world.service.runtime_running is False
    assert world.network.count("api.postcodes.io") == 2
    assert world.network.count("api.open-meteo.com") == 2
    assert world.network.count("ldbws.example.test") == 2

    state = world.store.state
    assert set(state.geocoding) == {"SM6 XXX", "SE1 9SP"}
    assert set(state.weather) == {"home", "central_london"}
    assert set(state.trains) == {"WLT", "CSH"}
    assert state.trains["CSH"].departures[1].destination_display == (
        "St Albans City (via St Pancras)"
    )

    status = json.loads(world.status_path.read_text(encoding="utf-8"))
    assert status["weather"]["home"]["status"] == "fresh"
    assert status["weather"]["home"]["snapshot"]["current_temp_c"] == 8.4
    assert status["trains"]["configured"] is True
    assert status["trains"]["stations"]["WLT"]["status"] == "live"
    assert status["trains"]["stations"]["CSH"]["snapshot"]["departures"][1]["via_hub"] == "STP"

    for path in (world.state_path, world.status_path):
        assert SECRET not in path.read_text(encoding="utf-8")
    assert not world.service.runtime_running


def test_one_shot_without_train_key_still_works_and_reports_not_configured(tmp_path):
    world = make_data_service(tmp_path, key="")
    store = ConfigStore(tmp_path / "config.json")
    display = SimulatorDisplay(tmp_path / "sim")
    app = SimulatorApp(store, display, data_service=world.service)

    app.run(once=True)

    assert world.network.count("ldbws.example.test") == 0
    assert world.store.state.trains == {}
    status = json.loads(world.status_path.read_text(encoding="utf-8"))
    assert status["weather"]["home"]["status"] == "fresh"
    assert status["trains"]["configured"] is False
    for crs in ("WLT", "CSH"):
        assert status["trains"]["stations"][crs]["status"] == "not_configured"
        assert status["trains"]["stations"][crs]["snapshot"] is None


def test_long_running_simulator_starts_and_stops_data_runtime(tmp_path):
    world = make_data_service(tmp_path)
    store = ConfigStore(tmp_path / "config.json", watch_interval=0.02)
    display = SimulatorDisplay(tmp_path / "sim")
    app = SimulatorApp(store, display, data_service=world.service)
    errors: list[BaseException] = []

    def target() -> None:
        try:
            app.run()
        except BaseException as error:  # noqa: BLE001 - surfaced by the test
            errors.append(error)

    thread = threading.Thread(target=target, daemon=True)
    thread.start()
    try:
        wait_until(
            lambda: world.status_path.exists()
            and world.store.state.weather.get("home") is not None
            and world.store.state.trains.get("WLT") is not None
            and "CSH" in world.store.state.trains,
            message="boot data refresh did not complete",
        )
        assert app.refresh_count >= 1
        assert world.service.runtime_running is True
        status = json.loads(world.status_path.read_text(encoding="utf-8"))
        assert status["trains"]["stations"]["WLT"]["status"] == "live"
        assert world.network.count("api.postcodes.io") == 2
        initial_weather = world.network.count("api.open-meteo.com")

        # A valid config save (web-style or direct edit) is picked up by the
        # data runtime and triggers a fresh weather fetch without re-geocoding.
        draft = copy.deepcopy(store.config.model_dump(mode="json"))
        draft["weather"]["locations"]["home"]["label"] = "Live Data Home"
        store.save(draft)
        wait_until(
            lambda: world.store.state.weather["home"].resolved_label == "Live Data Home"
            and world.network.count("api.open-meteo.com") == initial_weather + 2
            and app.refresh_count >= 2
            and json.loads(world.status_path.read_text(encoding="utf-8"))["weather"]["home"][
                "snapshot"
            ]["resolved_label"]
            == "Live Data Home",
            message="config save did not trigger a data refresh",
        )
        assert world.network.count("api.postcodes.io") == 2
        assert app.refresh_count >= 2
        latest = json.loads(world.status_path.read_text(encoding="utf-8"))
        assert latest["weather"]["home"]["snapshot"]["resolved_label"] == "Live Data Home"
        assert SECRET not in world.state_path.read_text(encoding="utf-8")
        assert SECRET not in world.status_path.read_text(encoding="utf-8")
    finally:
        app.request_stop()
        thread.join(timeout=5.0)

    assert not thread.is_alive()
    assert errors == []
    assert not app.running
    assert world.service.runtime_running is False


def test_cli_live_data_once_wires_injected_service_offline(tmp_path, monkeypatch):
    config_path = tmp_path / "config" / "config.json"
    output_dir = tmp_path / "out"
    state_path = tmp_path / "data" / "state.json"
    status_path = tmp_path / "data" / "status.json"
    world = make_data_service(tmp_path, state_path=state_path, status_path=status_path)
    captured: dict[str, object] = {}

    def fake_build(state_store, *, status_path=None, **kwargs):
        captured["state_path"] = state_store.path
        captured["status_path"] = status_path
        assert state_store.path == state_path
        assert status_path == world.status_path
        return world.service

    monkeypatch.setattr(app_module, "build_data_service", fake_build)
    result = main(
        [
            "--simulator",
            "--live-data",
            "--once",
            "--config",
            str(config_path),
            "--output",
            str(output_dir),
            "--state",
            str(state_path),
            "--status",
            str(status_path),
            "--log-level",
            "WARNING",
        ]
    )
    assert result == 0
    assert captured["state_path"] == state_path
    assert captured["status_path"] == status_path
    assert state_path.exists()
    assert status_path.exists()
    assert (output_dir / "latest.png").exists()
    status = json.loads(status_path.read_text(encoding="utf-8"))
    assert status["weather"]["central_london"]["status"] == "fresh"
    assert status["trains"]["stations"]["CSH"]["status"] == "live"
    assert SECRET not in state_path.read_text(encoding="utf-8")
    assert SECRET not in status_path.read_text(encoding="utf-8")


def test_cli_without_live_data_does_not_create_state_or_call_builder(tmp_path, monkeypatch):
    def fail_build(*args, **kwargs):  # pragma: no cover - must not be called
        raise AssertionError("build_data_service must not run without --live-data")

    monkeypatch.setattr(app_module, "build_data_service", fail_build)
    config_path = tmp_path / "config.json"
    output_dir = tmp_path / "out"
    result = main(
        [
            "--simulator",
            "--once",
            "--config",
            str(config_path),
            "--output",
            str(output_dir),
            "--log-level",
            "WARNING",
        ]
    )
    assert result == 0
    assert not (tmp_path / "state.json").exists()
    assert not (tmp_path / "status.json").exists()
    records = [
        json.loads(line)
        for line in (output_dir / "manifest.jsonl").read_text(encoding="utf-8").splitlines()
        if line
    ]
    assert len(records) == 1


def test_parser_defaults_and_live_flag_validation(tmp_path, capsys):
    defaults = build_parser().parse_args(["--simulator"])
    assert defaults.live_data is False
    assert defaults.state is None
    assert defaults.status is None
    assert DEFAULT_DEV_STATE_PATH.parts == (".helperdisplay-dev", "state.json")
    assert DEFAULT_DEV_STATUS_PATH.parts == (".helperdisplay-dev", "status.json")

    live = build_parser().parse_args(
        ["--simulator", "--live-data", "--state", "a.json", "--status", "b.json"]
    )
    assert live.live_data is True
    assert str(live.state) == "a.json"
    assert str(live.status) == "b.json"

    for argv in (
        ["--simulator", "--state", str(tmp_path / "state.json"), "--once"],
        ["--simulator", "--status", str(tmp_path / "status.json"), "--once"],
    ):
        with pytest.raises(SystemExit) as error:
            main(argv)
        assert error.value.code == 2
        assert "--live-data" in capsys.readouterr().err
