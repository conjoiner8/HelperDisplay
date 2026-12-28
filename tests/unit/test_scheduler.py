"""Unit and integration tests for the 3C refresh policy and coordinator."""

from __future__ import annotations

import json
import threading
import time
from datetime import datetime, timedelta, timezone

import pytest
from PIL import Image, ImageDraw

from helperdisplay.app import SimulatorApp
from helperdisplay.config import ConfigStore, load_default_config
from helperdisplay.display.base import DisplayAdapter, Frame
from helperdisplay.display.simulator import SimulatorDisplay
from helperdisplay.render import layout
from helperdisplay.render.dashboard import render_dashboard_frame, render_shutdown_frame
from helperdisplay.render.canvas import Canvas
from helperdisplay.scheduler import (
    MAX_PANEL_REINIT_ATTEMPTS,
    RefreshCoordinator,
    RefreshRequest,
    changed_zones,
    decide_refresh,
    minute_bucket,
    seconds_until_next_minute,
    zone_pixels,
)

FIXED_UTC = datetime(2026, 12, 26, 14, 32, 5, tzinfo=timezone.utc)


def blank_frame(*, label: str = "dashboard") -> Frame:
    return Canvas().finish(layout.ZONES, label=label)


def paint_zone(frame: Frame, zone_name: str, *, x: int = 20, y: int = 8) -> Frame:
    """Return a copy of ``frame`` with a small black mark inside ``zone_name``."""

    zone = frame.zones[zone_name]
    image = frame.image.copy()
    draw = ImageDraw.Draw(image)
    draw.rectangle(
        (zone.left + x, zone.top + y, zone.left + x + 6, zone.top + y + 4),
        fill=0,
    )
    return Frame(image=image, zones=dict(frame.zones), label=frame.label, warnings=frame.warnings)


class RecordingDisplay(DisplayAdapter):
    """Fake panel that records refreshes and can simulate busy/failing operations."""

    def __init__(self, *, block_first: threading.Event | None = None) -> None:
        self.block_first = block_first
        self.lock = threading.Lock()
        self.calls: list[tuple[Frame, bool]] = []
        self.active = 0
        self.max_concurrent = 0
        self.initialize_count = 0
        self.close_count = 0
        self.fail_next = False
        self.always_fail = False
        self.attempts = 0

    @property
    def initialized(self) -> bool:
        return self.initialize_count > self.close_count

    def initialize(self) -> None:
        with self.lock:
            self.initialize_count += 1

    def refresh(self, frame: Frame, *, full_refresh: bool) -> None:
        frame.validate()
        with self.lock:
            self.active += 1
            self.max_concurrent = max(self.max_concurrent, self.active)
        try:
            if self.block_first is not None and len(self.calls) == 0:
                self.block_first.wait(5.0)
            with self.lock:
                self.attempts += 1
            if self.always_fail or self.fail_next:
                self.fail_next = False
                raise RuntimeError("simulated SPI failure")
            with self.lock:
                self.calls.append((frame, full_refresh))
        finally:
            with self.lock:
                self.active -= 1

    def close(self) -> None:
        with self.lock:
            self.close_count += 1


def wait_until(predicate, *, timeout: float = 4.0, message: str = "condition not met") -> None:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return
        time.sleep(0.005)
    raise AssertionError(message)


# ---------------------------------------------------------------------------
# Pure policy helpers
# ---------------------------------------------------------------------------


def test_minute_clock_helpers_align_utc_across_dst_and_boundaries():
    assert seconds_until_next_minute(FIXED_UTC) == pytest.approx(55.0)
    assert seconds_until_next_minute(datetime(2026, 3, 29, 0, 59, 30, tzinfo=timezone.utc)) == pytest.approx(30.0)
    # 2026-03-29 01:00 UTC is 02:00 BST; 2026-10-25 01:00 UTC is 02:00 BST.
    bst = datetime(2026, 7, 1, 12, 0, 0, 250_000, tzinfo=timezone(timedelta(hours=1)))
    assert seconds_until_next_minute(bst) == pytest.approx(59.75)
    assert minute_bucket(bst) == datetime(2026, 7, 1, 11, 0, tzinfo=timezone.utc)
    assert minute_bucket(FIXED_UTC) == datetime(2026, 12, 26, 14, 32, tzinfo=timezone.utc)
    with pytest.raises(ValueError):
        seconds_until_next_minute(datetime(2026, 12, 26, 14, 32))


def test_changed_zones_compares_exact_pixels_per_zone():
    base = blank_frame()
    header = paint_zone(base, "header")
    kids = paint_zone(header, "kids")
    assert changed_zones(header, base) == ("header",)
    assert changed_zones(kids, header) == ("kids",)
    assert changed_zones(base, base) == ()
    assert zone_pixels(kids, "header") != zone_pixels(base, "header")
    assert zone_pixels(kids, "weather") == zone_pixels(base, "weather")


def test_decide_refresh_policy_matrix():
    base = blank_frame()
    header = paint_zone(base, "header")
    weather = paint_zone(base, "weather")
    kids = paint_zone(base, "kids")
    common = {
        "frame": header,
        "previous": base,
        "reason": "minute",
        "monotonic_now": 650.0,
        "last_full_monotonic": 400.0,
        "partial_since_full": 3,
        "full_refresh_minutes": 10,
    }

    # First boot frame: always full.
    assert decide_refresh(**{**common, "frame": base, "previous": None, "reason": "boot"}).action == "full"

    # Applied config / shutdown always use a full refresh, even when pixels match.
    config = decide_refresh(**{**common, "frame": base, "previous": base, "reason": "config"})
    assert (config.action, config.changed_zones, config.partial_since_full) == ("full", (), 0)
    assert decide_refresh(**{**common, "frame": base, "previous": base, "reason": "shutdown"}).action == "full"

    # Unchanged minute tick is a no-op; nothing is sent to the panel.
    noop = decide_refresh(**{**common, "frame": base, "previous": base, "reason": "minute"})
    assert (noop.action, noop.changed_zones, noop.partial_since_full) == ("noop", (), 3)

    # Clock-only and data updates are partial refreshes.
    partial = decide_refresh(**{**common, "reason": "minute"})
    assert (partial.action, partial.reason, partial.partial_since_full) == ("partial", "minute", 4)
    data = decide_refresh(**{**common, "frame": weather, "reason": "minute"})
    assert (data.action, data.changed_zones) == ("partial", ("weather",))

    # Periodic clean-up by elapsed time or partial count.
    timed = decide_refresh(**{**common, "monotonic_now": 400.0 + 601.0, "partial_since_full": 0})
    assert timed.periodic_due is True
    assert (timed.action, timed.reason, timed.periodic_due, timed.partial_since_full) == (
        "full", "periodic", True, 0,
    )
    counted = decide_refresh(**{**common, "partial_since_full": 10})
    assert (counted.action, counted.reason, counted.periodic_due) == ("full", "periodic", True)

    # Midnight rollover with a changed rota uses a full refresh.
    midnight = decide_refresh(**{**common, "frame": kids, "reason": "minute", "weekday_changed": True})
    assert (midnight.action, midnight.reason, midnight.changed_zones) == ("full", "midnight", ("kids",))
    # Midnight with only the clock changed stays partial.
    ordinary = decide_refresh(**{**common, "reason": "minute", "weekday_changed": True})
    assert (ordinary.action, ordinary.reason) == ("partial", "minute")


# ---------------------------------------------------------------------------
# Coordinator lifecycle
# ---------------------------------------------------------------------------


def test_coordinator_boot_tick_noop_and_periodic_full():
    clock = {"now": FIXED_UTC}
    mono = {"value": 1000.0}
    frames: list[tuple[datetime, bool]] = []
    display = RecordingDisplay()

    def render(now: datetime, synced: bool) -> Frame:
        frames.append((now, synced))
        # Draw the current minute in the header so minute ticks change pixels.
        image = Image.new("1", (648, 480), 1)
        draw = ImageDraw.Draw(image)
        draw.rectangle((16 + now.minute * 4, 8, 20 + now.minute * 4, 20), fill=0)
        if not synced:
            draw.rectangle((16, 100, 40, 120), fill=0)
        return Frame(image=image, zones=dict(layout.ZONES), label="dashboard")

    coordinator = RefreshCoordinator(
        render=render,
        shutdown_frame=lambda now: blank_frame(label="shutdown"),
        display=display,
        full_refresh_minutes=lambda: 10,
        wall_clock=lambda: clock["now"],
        monotonic=lambda: mono["value"],
        ntp_wait_seconds=0,
    )
    try:
        coordinator.start()
        wait_until(lambda: coordinator.refresh_count == 1)
        assert [full for _, full in display.calls] == [True]
        assert coordinator.status()["last_refresh_reason"] == "boot"

        # A minute tick with a new clock paints a partial refresh.
        clock["now"] = FIXED_UTC + timedelta(minutes=1)
        mono["value"] = 1060.0
        coordinator.request_refresh(reason="minute")
        wait_until(lambda: coordinator.refresh_count == 2)
        assert [full for _, full in display.calls] == [True, False]
        assert coordinator.partial_since_full == 1

        # A manual cycle with no changed pixels makes no panel operation.
        coordinator.request_refresh(reason="manual")
        wait_until(lambda: coordinator.status()["noop_count"] == 1)
        assert coordinator.refresh_count == 2
        assert len(display.calls) == 2

        # Config save forces a full refresh even though the frame is unchanged.
        coordinator.request_refresh(full=True, reason="config")
        wait_until(lambda: coordinator.refresh_count == 3)
        assert [full for _, full in display.calls] == [True, False, True]
        assert coordinator.partial_since_full == 0

        # Elapsed periodic clean-up triggers a full refresh on the next change.
        clock["now"] = FIXED_UTC + timedelta(minutes=2)
        mono["value"] = 1060.0 + 601.0
        coordinator.request_refresh(reason="minute")
        wait_until(lambda: coordinator.refresh_count == 4)
        assert [full for _, full in display.calls] == [True, False, True, True]
        assert coordinator.status()["last_refresh_reason"] == "periodic"
        assert coordinator.status()["last_changed_zones"] == ["header"]
        assert coordinator.status()["running"] is True
        assert coordinator.status()["clock_synced"] is True
    finally:
        coordinator.stop()

    assert display.initialized is False
    assert display.close_count == 1
    assert coordinator.status()["shutdown_complete"] is False


def test_coordinator_coalesces_queued_requests_and_never_overlaps():
    gate = threading.Event()
    display = RecordingDisplay(block_first=gate)
    frame = blank_frame()
    counter = {"n": 0}

    def render(now: datetime, synced: bool) -> Frame:
        counter["n"] += 1
        return paint_zone(frame, "header", x=10 + counter["n"] * 8)

    coordinator = RefreshCoordinator(
        render=render,
        shutdown_frame=lambda now: blank_frame(label="shutdown"),
        display=display,
        full_refresh_minutes=lambda: 10,
        ntp_wait_seconds=0,
    )
    coordinator.start()
    try:
        wait_until(lambda: display.active == 1, message="boot refresh did not start")
        for _ in range(5):
            coordinator.request_refresh(reason="manual")
        coordinator.request_refresh(full=True, reason="config")
        gate.set()
        wait_until(lambda: len(display.calls) == 2, message="coalesced request was not painted")
        time.sleep(0.05)
        assert len(display.calls) == 2
        assert [full for _, full in display.calls] == [True, True]
        assert counter["n"] == 2  # queued duplicates were replaced, not rendered
        assert display.max_concurrent == 1
    finally:
        gate.set()
        coordinator.stop()


def test_coordinator_ntp_wait_and_sync_transition_repaint():
    synced = {"value": False}
    seen: list[bool] = []
    display = RecordingDisplay()

    def render(now: datetime, clock_synced: bool) -> Frame:
        seen.append(clock_synced)
        image = Image.new("1", (648, 480), 1)
        draw = ImageDraw.Draw(image)
        draw.rectangle((16, 10 if clock_synced else 30, 40, 26 if clock_synced else 46), fill=0)
        return Frame(image=image, zones=dict(layout.ZONES), label="dashboard")

    coordinator = RefreshCoordinator(
        render=render,
        shutdown_frame=lambda now: blank_frame(label="shutdown"),
        display=display,
        full_refresh_minutes=lambda: 10,
        clock_synced=lambda: synced["value"],
        ntp_wait_seconds=0.0,
        ntp_poll_seconds=0.01,
    )
    coordinator.start()
    try:
        wait_until(lambda: coordinator.refresh_count == 1)
        assert seen == [False]
        assert [full for _, full in display.calls] == [True]

        synced["value"] = True
        wait_until(lambda: coordinator.refresh_count == 2, message="clock sync did not repaint")
        assert seen == [False, True]
        assert [full for _, full in display.calls] == [True, False]
        assert coordinator.status()["clock_synced"] is True
        assert coordinator.status()["clock_synced_at"] is not None
    finally:
        coordinator.stop()


def test_coordinator_waits_for_early_ntp_sync_before_first_frame():
    synced = {"value": False}
    seen: list[bool] = []
    display = RecordingDisplay()

    def render(now: datetime, clock_synced: bool) -> Frame:
        seen.append(clock_synced)
        return blank_frame()

    coordinator = RefreshCoordinator(
        render=render,
        shutdown_frame=lambda now: blank_frame(label="shutdown"),
        display=display,
        full_refresh_minutes=lambda: 10,
        clock_synced=lambda: synced["value"],
        ntp_wait_seconds=5.0,
        ntp_poll_seconds=0.01,
    )

    def flip_sync() -> None:
        time.sleep(0.05)
        synced["value"] = True

    thread = threading.Thread(target=flip_sync, daemon=True)
    thread.start()
    started = time.monotonic()
    try:
        coordinator.start()
        wait_until(lambda: coordinator.refresh_count == 1)
        assert time.monotonic() - started < 1.0
        assert seen == [True]
    finally:
        thread.join(timeout=1.0)
        coordinator.stop()


def test_coordinator_shutdown_paints_shutdown_frame_full_and_closes():
    display = RecordingDisplay()
    coordinator = RefreshCoordinator(
        render=lambda now, synced: paint_zone(blank_frame(), "header"),
        shutdown_frame=lambda now: blank_frame(label="shutdown"),
        display=display,
        full_refresh_minutes=lambda: 10,
        ntp_wait_seconds=0,
    )
    coordinator.start()
    try:
        wait_until(lambda: coordinator.refresh_count == 1)
        coordinator.request_shutdown()
        coordinator.join(timeout=4.0)
        assert coordinator.status()["shutdown_complete"] is True
        assert len(display.calls) == 2
        assert display.calls[-1][0].label == "shutdown"
        assert display.calls[-1][1] is True
        assert display.initialized is False
        assert display.close_count == 1
    finally:
        coordinator.stop()


def test_coordinator_survives_render_and_panel_failures():
    display = RecordingDisplay()
    display.fail_next = True
    state = {"render_failure": False}

    def render(now: datetime, synced: bool) -> Frame:
        if state["render_failure"]:
            state["render_failure"] = False
            raise ValueError("bad fixture")
        return paint_zone(blank_frame(), "header")

    coordinator = RefreshCoordinator(
        render=render,
        shutdown_frame=lambda now: blank_frame(label="shutdown"),
        display=display,
        full_refresh_minutes=lambda: 10,
        ntp_wait_seconds=0,
    )
    coordinator.start()
    try:
        wait_until(lambda: coordinator.refresh_count == 1)
        assert display.initialize_count >= 2  # boot + bounded reinitialise
        assert display.attempts == 2
        assert [full for _, full in display.calls] == [True]
        assert coordinator.status()["last_error"] is None
        assert coordinator.status()["panel_unhealthy"] is False
        assert coordinator.status()["last_refresh_action"] == "full"

        state["render_failure"] = True
        coordinator.request_refresh(full=True, reason="config")
        wait_until(lambda: "render failed" in (coordinator.status()["last_error"] or ""))
        assert coordinator.refresh_count == 1

        coordinator.request_refresh(full=True, reason="config")
        wait_until(lambda: coordinator.refresh_count == 2)
        assert coordinator.status()["last_error"] is None
        assert [full for _, full in display.calls] == [True, True]
    finally:
        coordinator.stop()


def test_coordinator_bounds_recovery_on_persistent_panel_failure():
    display = RecordingDisplay()
    display.always_fail = True
    coordinator = RefreshCoordinator(
        render=lambda now, synced: paint_zone(blank_frame(), "header"),
        shutdown_frame=lambda now: blank_frame(label="shutdown"),
        display=display,
        full_refresh_minutes=lambda: 10,
        ntp_wait_seconds=0,
    )
    coordinator.start()
    try:
        wait_until(lambda: coordinator.status()["panel_unhealthy"] is True)
        coordinator.join(timeout=2.0)
        assert not coordinator.running
        assert "panel recovery failed" in (coordinator.status()["last_error"] or "")
        assert display.attempts == 1 + MAX_PANEL_REINIT_ATTEMPTS
        assert display.calls == []
        assert display.close_count == 1
    finally:
        coordinator.stop()


def test_coordinator_ntp_timeout_paints_waiting_state_then_recovers():
    synced = {"value": False}
    seen: list[bool] = []
    display = RecordingDisplay()

    def render(now: datetime, clock_synced: bool) -> Frame:
        seen.append(clock_synced)
        image = Image.new("1", (648, 480), 1)
        draw = ImageDraw.Draw(image)
        draw.rectangle((16, 10 if clock_synced else 30, 40, 26 if clock_synced else 46), fill=0)
        return Frame(image=image, zones=dict(layout.ZONES), label="dashboard")

    coordinator = RefreshCoordinator(
        render=render,
        shutdown_frame=lambda now: blank_frame(label="shutdown"),
        display=display,
        full_refresh_minutes=lambda: 10,
        clock_synced=lambda: synced["value"],
        ntp_wait_seconds=0.05,
        ntp_poll_seconds=0.01,
    )
    coordinator.start()
    try:
        wait_until(lambda: coordinator.refresh_count == 1)
        assert seen == [False]
        assert coordinator.status()["clock_synced"] is False
        assert coordinator.status()["clock_synced_at"] is None
        assert [full for _, full in display.calls] == [True]

        synced["value"] = True
        wait_until(lambda: coordinator.refresh_count == 2)
        assert seen == [False, True]
        assert coordinator.status()["clock_synced"] is True
        assert coordinator.status()["last_refresh_reason"] == "clock_sync"
    finally:
        coordinator.stop()


def test_coordinator_periodic_full_by_partial_count():
    clock = {"now": FIXED_UTC}
    display = RecordingDisplay()

    def render(now: datetime, synced: bool) -> Frame:
        image = Image.new("1", (648, 480), 1)
        draw = ImageDraw.Draw(image)
        draw.rectangle((16 + now.minute * 4, 8, 20 + now.minute * 4, 20), fill=0)
        return Frame(image=image, zones=dict(layout.ZONES), label="dashboard")

    coordinator = RefreshCoordinator(
        render=render,
        shutdown_frame=lambda now: blank_frame(label="shutdown"),
        display=display,
        full_refresh_minutes=lambda: 3,
        wall_clock=lambda: clock["now"],
        ntp_wait_seconds=0,
    )
    try:
        coordinator.start()
        wait_until(lambda: coordinator.refresh_count == 1)
        assert [full for _, full in display.calls] == [True]

        for count in range(1, 5):
            clock["now"] = FIXED_UTC + timedelta(minutes=count)
            coordinator.request_refresh(reason="minute")
            wait_until(lambda: coordinator.refresh_count == count + 1)
        # Three partials, then the fourth change triggers the periodic full.
        assert [full for _, full in display.calls] == [True, False, False, False, True]
        assert coordinator.status()["last_refresh_reason"] == "periodic"
        assert coordinator.partial_since_full == 0
    finally:
        coordinator.stop()


def test_coordinator_midnight_weekday_rollover_full_refresh():
    # 23:59 UTC on Sunday is 23:59 GMT (sun); 00:00 UTC Monday is mon.
    clock = {"now": datetime(2026, 12, 27, 23, 59, 0, tzinfo=timezone.utc)}
    display = RecordingDisplay()
    config = load_default_config()
    coordinator = RefreshCoordinator(
        render=lambda now, synced: render_dashboard_frame(config, now=now, clock_synced=synced),
        shutdown_frame=lambda now: render_shutdown_frame(now=now),
        display=display,
        full_refresh_minutes=lambda: 60,
        wall_clock=lambda: clock["now"],
        ntp_wait_seconds=0,
    )
    try:
        coordinator.start()
        wait_until(lambda: coordinator.refresh_count == 1)
        assert display.calls[0][1] is True

        clock["now"] = datetime(2026, 12, 28, 0, 0, 0, tzinfo=timezone.utc)
        coordinator.request_refresh(reason="minute")
        wait_until(lambda: coordinator.refresh_count == 2)
        assert display.calls[1][1] is True
        assert coordinator.status()["last_refresh_reason"] == "midnight"
        assert "kids" in coordinator.status()["last_changed_zones"]
    finally:
        coordinator.stop()


def test_request_priority_coalesces_data_minute_and_config():
    coordinator = RefreshCoordinator(
        render=lambda now, synced: blank_frame(),
        shutdown_frame=lambda now: blank_frame(label="shutdown"),
        display=RecordingDisplay(),
        full_refresh_minutes=lambda: 10,
        ntp_wait_seconds=0,
    )
    coordinator.request_refresh(reason="minute")
    coordinator.request_refresh(reason="data")
    assert coordinator._take_pending() == RefreshRequest(reason="data")
    coordinator.request_refresh(reason="data")
    coordinator.request_refresh(full=True, reason="config")
    coordinator.request_refresh(reason="minute")
    assert coordinator._take_pending() == RefreshRequest(reason="config", full=True)


# ---------------------------------------------------------------------------
# SimulatorApp integration
# ---------------------------------------------------------------------------


def test_simulator_app_status_and_clean_shutdown_frame(tmp_path):
    store = ConfigStore(tmp_path / "config.json")
    display = SimulatorDisplay(tmp_path / "sim")
    app = SimulatorApp(store, display, wall_clock=lambda: FIXED_UTC, ntp_wait_seconds=0)
    errors: list[BaseException] = []

    def target() -> None:
        try:
            app.run()
        except BaseException as error:  # noqa: BLE001
            errors.append(error)

    thread = threading.Thread(target=target, daemon=True)
    thread.start()
    try:
        wait_until(lambda: app.refresh_count >= 1)
        status = app.status()
        assert status["full_refresh_count"] == 1
        assert status["last_refresh_reason"] == "boot"
        app.request_shutdown()
    finally:
        thread.join(timeout=5.0)

    assert not thread.is_alive()
    assert errors == []
    assert not app.running
    assert not display.initialized
    records = [
        json.loads(line)
        for line in (tmp_path / "sim" / "manifest.jsonl").read_text(encoding="utf-8").splitlines()
        if line
    ]
    assert len(records) == 2
    assert records[-1]["label"] == "shutdown"
    assert records[-1]["full_refresh"] is True
    zones = json.loads((tmp_path / "sim" / "zones.json").read_text(encoding="utf-8"))
    assert zones["label"] == "shutdown"
    assert app.status()["shutdown_complete"] is True


def test_simulator_app_once_does_not_paint_shutdown_frame(tmp_path):
    store = ConfigStore(tmp_path / "config.json")
    display = SimulatorDisplay(tmp_path / "sim")
    app = SimulatorApp(store, display, wall_clock=lambda: FIXED_UTC, ntp_wait_seconds=0)
    app.run(once=True)
    records = [
        json.loads(line)
        for line in (tmp_path / "sim" / "manifest.jsonl").read_text(encoding="utf-8").splitlines()
        if line
    ]
    assert [record["label"] for record in records] == ["dashboard"]
    assert app.status()["shutdown_complete"] is False
