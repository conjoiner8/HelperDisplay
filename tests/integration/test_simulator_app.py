"""Integration tests for simulator mode: app runner, minute ticks, watcher repaints, CLI."""

from __future__ import annotations

import json
import threading
import time
from datetime import datetime, timedelta, timezone

import pytest
from PIL import Image

from helperdisplay.app import DEFAULT_DEV_OUTPUT_DIR, SimulatorApp, build_parser, main
from helperdisplay.config import ConfigStore, load_default_config
from helperdisplay.display.simulator import SimulatorDisplay

pytestmark = pytest.mark.simulator

FIXED_UTC = datetime(2026, 12, 26, 14, 32, 5, tzinfo=timezone.utc)
NEAR_MINUTE_UTC = datetime(2026, 12, 26, 14, 32, 59, 900_000, tzinfo=timezone.utc)


def wait_until(predicate, *, timeout: float = 4.0, message: str = "condition not met") -> None:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return
        time.sleep(0.01)
    raise AssertionError(message)


def manifest(output_dir):
    path = output_dir / "manifest.jsonl"
    if not path.exists():
        return []
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line]


def run_in_thread(app: SimulatorApp) -> tuple[threading.Thread, list[BaseException]]:
    errors: list[BaseException] = []

    def target() -> None:
        try:
            app.run()
        except BaseException as error:  # noqa: BLE001 - surfaced by the test
            errors.append(error)

    thread = threading.Thread(target=target, daemon=True)
    thread.start()
    return thread, errors


# ---------------------------------------------------------------------------
# One-shot mode
# ---------------------------------------------------------------------------


def test_simulator_app_once_bootstraps_config_and_paints_one_full_frame(tmp_path):
    store = ConfigStore(tmp_path / "config.json")
    display = SimulatorDisplay(tmp_path / "sim")
    app = SimulatorApp(store, display, wall_clock=lambda: FIXED_UTC)

    app.run(once=True)

    assert app.refresh_count == 1
    assert not app.running
    assert not store.watching
    assert not display.initialized
    assert store.path.exists()
    assert store.config == load_default_config()
    records = manifest(tmp_path / "sim")
    assert len(records) == 1
    assert records[0]["full_refresh"] is True
    assert records[0]["label"] == "dashboard"
    assert records[0]["warnings"] == []
    with Image.open(tmp_path / "sim" / "latest.png") as image:
        assert image.size == (648, 480)
        assert image.mode == "1"
    zones = json.loads((tmp_path / "sim" / "zones.json").read_text(encoding="utf-8"))
    assert set(zones["zones"]) == {"header", "weather", "trains", "kids", "footer"}


def test_simulator_app_can_run_again_after_stopping(tmp_path):
    store = ConfigStore(tmp_path / "config.json")
    display = SimulatorDisplay(tmp_path / "sim")
    app = SimulatorApp(store, display, wall_clock=lambda: FIXED_UTC)
    app.run(once=True)
    app.run(once=True)
    records = manifest(tmp_path / "sim")
    assert [r["full_refresh"] for r in records] == [True, True]
    assert [r["sequence"] for r in records] == [1, 2]
    assert not display.initialized


# ---------------------------------------------------------------------------
# Long-running loop
# ---------------------------------------------------------------------------


def test_minute_tick_paints_partial_refresh_and_max_frames_stops(tmp_path):
    # Step the fake clock across a minute boundary so the header clock pixels
    # actually change on the tick.
    clock = {"now": NEAR_MINUTE_UTC}
    store = ConfigStore(tmp_path / "config.json", watch_interval=0.02)
    display = SimulatorDisplay(tmp_path / "sim")
    app = SimulatorApp(
        store, display, wall_clock=lambda: clock["now"], max_frames=2, ntp_wait_seconds=0
    )

    thread, errors = run_in_thread(app)
    try:
        wait_until(lambda: app.refresh_count >= 1, message="initial frame was not painted")
        clock["now"] = NEAR_MINUTE_UTC + timedelta(minutes=1)
        app.request_refresh(reason="minute")
        thread.join(timeout=4.0)
    finally:
        app.request_stop()
        thread.join(timeout=4.0)

    records = manifest(tmp_path / "sim")
    assert app.refresh_count == 2
    assert [r["full_refresh"] for r in records] == [True, False]
    assert not thread.is_alive()
    assert errors == []
    assert not app.running
    assert not store.watching


def test_valid_direct_edit_repaints_with_full_refresh_while_running(tmp_path):
    config_path = tmp_path / "config.json"
    store = ConfigStore(config_path, watch_interval=0.02)
    display = SimulatorDisplay(tmp_path / "sim")
    app = SimulatorApp(store, display, wall_clock=lambda: FIXED_UTC)

    thread, errors = run_in_thread(app)
    try:
        wait_until(lambda: app.refresh_count >= 1, message="initial frame was not painted")
        assert errors == []

        edited = json.loads(config_path.read_bytes())
        edited["weather"]["locations"]["home"]["label"] = "Direct Edit"
        edited["children"][0]["rota"]["sat"]["uniform"] = "Saturday kit"
        config_path.write_text(json.dumps(edited, indent=2), encoding="utf-8")

        wait_until(lambda: app.refresh_count >= 2, message="valid direct edit did not trigger a repaint")
        assert store.config.weather.locations.home.label == "Direct Edit"
        assert store.external_error is None
        records = manifest(tmp_path / "sim")
        assert [r["full_refresh"] for r in records] == [True, True]
    finally:
        app.request_stop()
        thread.join(timeout=4.0)

    assert not thread.is_alive()
    assert errors == []
    assert not app.running
    assert not store.watching
    assert not display.initialized


def test_invalid_direct_edit_does_not_repaint_and_working_frame_stays(tmp_path):
    config_path = tmp_path / "config.json"
    store = ConfigStore(config_path, watch_interval=0.02)
    display = SimulatorDisplay(tmp_path / "sim")
    app = SimulatorApp(store, display, wall_clock=lambda: FIXED_UTC)

    thread, errors = run_in_thread(app)
    try:
        wait_until(lambda: app.refresh_count >= 1, message="initial frame was not painted")
        latest_before = (tmp_path / "sim" / "latest.png").read_bytes()
        good_label = store.config.weather.locations.home.label

        invalid = json.loads(config_path.read_bytes())
        invalid["web"]["port"] = 70000
        invalid_text = json.dumps(invalid, indent=2)
        config_path.write_text(invalid_text, encoding="utf-8")

        wait_until(lambda: store.external_error is not None, message="invalid edit was not reported")
        time.sleep(0.15)  # allow any (incorrect) repaint to happen
        assert app.refresh_count == 1
        assert store.config.weather.locations.home.label == good_label
        assert config_path.read_text(encoding="utf-8") == invalid_text
        assert (tmp_path / "sim" / "latest.png").read_bytes() == latest_before

        # A later valid edit recovers and repaints.
        fixed = json.loads(invalid_text)
        fixed["web"]["port"] = 8080
        fixed["weather"]["locations"]["home"]["label"] = "Recovered"
        config_path.write_text(json.dumps(fixed, indent=2), encoding="utf-8")
        wait_until(lambda: app.refresh_count >= 2, message="valid edit after rejection did not repaint")
        assert store.external_error is None
        assert store.config.weather.locations.home.label == "Recovered"
        records = manifest(tmp_path / "sim")
        assert [r["full_refresh"] for r in records] == [True, True]
    finally:
        app.request_stop()
        thread.join(timeout=4.0)

    assert not thread.is_alive()
    assert errors == []


def test_web_style_save_triggers_repaint(tmp_path):
    config_path = tmp_path / "config.json"
    store = ConfigStore(config_path, watch_interval=0.02)
    display = SimulatorDisplay(tmp_path / "sim")
    app = SimulatorApp(store, display, wall_clock=lambda: FIXED_UTC)
    thread, errors = run_in_thread(app)
    try:
        wait_until(lambda: app.refresh_count >= 1, message="initial frame was not painted")
        draft = json.loads(config_path.read_bytes())
        draft["display"]["full_refresh_minutes"] = 20
        store.save(draft)
        wait_until(lambda: app.refresh_count >= 2, message="web-style save did not trigger a repaint")
        records = manifest(tmp_path / "sim")
        assert [r["full_refresh"] for r in records] == [True, True]
        assert store.revision == 1
        assert store.config.display.full_refresh_minutes == 20
    finally:
        app.request_stop()
        thread.join(timeout=4.0)
    assert not thread.is_alive()
    assert errors == []


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------


def test_cli_simulator_once_end_to_end(tmp_path):
    config_path = tmp_path / "state" / "config.json"
    output_dir = tmp_path / "out"
    result = main(
        [
            "--simulator",
            "--config",
            str(config_path),
            "--output",
            str(output_dir),
            "--once",
            "--log-level",
            "WARNING",
        ]
    )
    assert result == 0
    assert config_path.exists()
    records = manifest(output_dir)
    assert len(records) == 1
    assert records[0]["full_refresh"] is True
    assert (output_dir / "latest.png").exists()
    assert (output_dir / "zones.json").exists()


def test_cli_requires_simulator_flag_in_phase_one(capsys):
    with pytest.raises(SystemExit) as error:
        main(["--once"])
    assert error.value.code == 2
    assert "simulator" in capsys.readouterr().err


def test_cli_rejects_bad_arguments(capsys):
    for argv in (
        ["--simulator", "--watch-interval", "0", "--once"],
        ["--simulator", "--max-frames", "0"],
    ):
        with pytest.raises(SystemExit) as error:
            main(argv)
        assert error.value.code == 2


def test_parser_defaults_are_dev_paths():
    args = build_parser().parse_args(["--simulator"])
    assert args.simulator is True
    assert args.once is False
    assert args.config.parts == (".helperdisplay-dev", "config.json")
    assert (DEFAULT_DEV_OUTPUT_DIR.parts) == (".helperdisplay-dev", "simulator")
    assert args.max_frames is None
