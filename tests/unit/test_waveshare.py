"""Hardware-free tests for the Waveshare 5.83" V2 adapter and smoke sequence.

The real vendored upstream ``epd5in83_V2.EPD`` driver is exercised against a
fake ``epdconfig`` module (SPI/GPIO/BUSY), so command sequences and the
getbuffer() bit layout are checked against the actual vendor code without a Pi.
"""

from __future__ import annotations

import importlib
import sys
import time
from datetime import datetime, timezone
from pathlib import Path
from types import ModuleType

import pytest
from PIL import Image, ImageDraw

from helperdisplay.app import run_panel_smoke, build_parser, main
from helperdisplay.config import ConfigStore
from helperdisplay.display.base import Frame, Zone
from helperdisplay.display.waveshare_5in83_v2 import (
    PanelBusyTimeout,
    Waveshare5in83V2Display,
)
from helperdisplay.render import layout
from helperdisplay.scheduler import RefreshCoordinator

FIXED = datetime(2026, 12, 28, 14, 30, 0, tzinfo=timezone.utc)


class FakeEpdConfig:
    """In-memory stand-in for the vendor's spidev/gpiozero module."""

    RST_PIN = 17
    DC_PIN = 25
    CS_PIN = 8
    BUSY_PIN = 24
    PWR_PIN = 18

    def __init__(self, *, ready: bool = True) -> None:
        self.ready = ready
        self.events: list[tuple] = []
        self.spi_bytes: list[int] = []
        self.display_buffers: list[list[int]] = []
        self.module_init_count = 0
        self.module_exit_calls: list[bool] = []
        self.fail_spi_next = False
        self.always_fail_spi = False

    def module_init(self, cleanup: bool = False) -> int:
        self.module_init_count += 1
        self.events.append(("module_init",))
        return 0

    def module_exit(self, cleanup: bool = False) -> None:
        self.module_exit_calls.append(cleanup)
        self.events.append(("module_exit",))

    def digital_write(self, pin: int, value: int) -> None:
        self.events.append(("digital_write", pin, value))

    def digital_read(self, pin: int) -> int:
        return 1 if self.ready else 0

    def delay_ms(self, ms: float) -> None:
        self.events.append(("delay_ms", ms))

    def spi_writebyte(self, data: list[int]) -> None:
        self.spi_bytes.extend(data)
        self.events.append(("spi", list(data)))

    def spi_writebyte2(self, data: list[int]) -> None:
        if self.always_fail_spi or self.fail_spi_next:
            self.fail_spi_next = False
            self.events.append(("spi_fail",))
            raise OSError("simulated SPI error")
        self.spi_bytes.extend(data)
        self.display_buffers.append(list(data))
        self.events.append(("spi2", len(data)))


@pytest.fixture
def vendored_epd(monkeypatch):
    """Load the real vendor EPD class bound to a fake epdconfig."""

    config = FakeEpdConfig()
    fake_module = ModuleType("helperdisplay.display.waveshare_epd.epdconfig")
    for name in ("RST_PIN", "DC_PIN", "CS_PIN", "BUSY_PIN", "PWR_PIN"):
        setattr(fake_module, name, getattr(config, name))
    for name in (
        "module_init",
        "module_exit",
        "digital_write",
        "digital_read",
        "delay_ms",
        "spi_writebyte",
        "spi_writebyte2",
    ):
        setattr(fake_module, name, getattr(config, name))
    epd_name = "helperdisplay.display.waveshare_epd.epd5in83_V2"
    monkeypatch.setitem(sys.modules, fake_module.__name__, fake_module)
    sys.modules.pop(epd_name, None)
    try:
        epd_module = importlib.import_module(epd_name)
        yield epd_module.EPD, config
    finally:
        sys.modules.pop(epd_name, None)


def make_frame(*, shifted: bool = False) -> Frame:
    image = Image.new("1", (648, 480), 1)
    draw = ImageDraw.Draw(image)
    draw.rectangle((0, 0, 647, 40), fill=1)
    draw.line((0, 20, 647, 20), fill=0)
    draw.rectangle((16 + (8 if shifted else 0), 8, 60 + (8 if shifted else 0), 30), fill=0)
    draw.text((80, 8), "14:30", fill=0)
    draw.rectangle((16, 64, 200, 200), fill=0)
    draw.rectangle((220, 64, 400, 200), outline=0)
    return Frame(image=image, zones=dict(layout.ZONES), label="dashboard")


def commands(events: list[tuple]) -> list[int]:
    """Extract SPI command bytes (DC low) from a fake config event log."""

    result: list[int] = []
    dc = 1
    for event in events:
        if event[0] == "digital_write" and event[1] == 25:
            dc = event[2]
        elif event[0] == "spi" and dc == 0:
            result.extend(event[1])
    return result


# ---------------------------------------------------------------------------
# Import isolation and bit layout
# ---------------------------------------------------------------------------


def test_adapter_import_does_not_touch_hardware():
    import helperdisplay.display.waveshare_5in83_v2  # noqa: F401

    assert "spidev" not in sys.modules
    assert "gpiozero" not in sys.modules
    assert "helperdisplay.display.waveshare_epd.epdconfig" not in sys.modules


def test_frame_tobytes_matches_vendor_getbuffer(vendored_epd):
    epd_class, _config = vendored_epd
    epd = epd_class()
    frame = make_frame()
    assert len(frame.image.tobytes()) == 648 // 8 * 480
    assert bytes(epd.getbuffer(frame.image)) == frame.image.tobytes()


# ---------------------------------------------------------------------------
# Adapter lifecycle and refresh flow
# ---------------------------------------------------------------------------


def test_adapter_full_and_partial_refresh_flow(vendored_epd):
    epd_class, config = vendored_epd
    display = Waveshare5in83V2Display(epd_factory=epd_class, epdconfig=config)
    display.initialize()
    assert display.initialized is True
    assert config.module_init_count == 1

    display.refresh(make_frame(), full_refresh=True)
    assert config.module_init_count == 1  # initialize() established full mode
    cmds_full = commands(config.events)
    assert 0x10 in cmds_full and 0x13 in cmds_full and 0x12 in cmds_full
    assert 0x92 not in cmds_full

    display.refresh(make_frame(shifted=True), full_refresh=False)
    assert config.module_init_count == 2  # init_Part() for partial mode
    display.refresh(make_frame(shifted=True), full_refresh=False)
    assert config.module_init_count == 2  # no redundant init on consecutive partials
    cmds_partial = commands(config.events)
    assert cmds_partial.count(0x91) == 2  # SetWindow on each display_Partial()
    assert cmds_partial.count(0x90) == 2
    assert cmds_partial.count(0x92) == 2
    assert [t.mode for t in display.timings] == ["full", "partial", "partial"]
    assert all(t.duration_ms >= 0 for t in display.timings)
    assert display.last_duration_ms == display.timings[-1].duration_ms


def test_adapter_switches_back_to_full_mode(vendored_epd):
    epd_class, config = vendored_epd
    display = Waveshare5in83V2Display(epd_factory=epd_class, epdconfig=config)
    display.initialize()
    display.refresh(make_frame(), full_refresh=False)
    display.refresh(make_frame(), full_refresh=True)
    assert config.module_init_count == 3  # init(), init_Part(), init()
    assert [t.mode for t in display.timings] == ["partial", "full"]


def test_adapter_uses_fast_frame_bytes(vendored_epd):
    epd_class, config = vendored_epd
    display = Waveshare5in83V2Display(epd_factory=epd_class, epdconfig=config)
    display.initialize()
    frame = make_frame(shifted=True)
    display.refresh(frame, full_refresh=False)
    assert config.display_buffers == [list(frame.image.tobytes())]


def test_adapter_busy_timeout_is_bounded_and_releases_spi(vendored_epd):
    epd_class, config = vendored_epd
    config.ready = False
    clock = {"now": 0.0}
    sleeps: list[float] = []

    def sleep(seconds: float) -> None:
        sleeps.append(seconds)
        clock["now"] += seconds

    display = Waveshare5in83V2Display(
        epd_factory=epd_class,
        epdconfig=config,
        busy_timeout_seconds=0.2,
        monotonic=lambda: clock["now"],
        sleep=sleep,
    )
    with pytest.raises(PanelBusyTimeout, match="BUSY line"):
        display.initialize()
    assert len(sleeps) <= 21
    assert config.module_exit_calls  # release SPI/GPIO even after a busy timeout
    assert display.initialized is False


def test_adapter_reinitialise_releases_previous_panel(vendored_epd):
    epd_class, config = vendored_epd
    display = Waveshare5in83V2Display(epd_factory=epd_class, epdconfig=config)
    display.initialize()
    display.refresh(make_frame(), full_refresh=True)
    display.initialize()  # coordinator recovery path
    assert config.module_exit_calls == [False]  # vendor sleep() calls module_exit()
    assert config.module_init_count == 2
    assert config.events.index(("module_exit",)) < config.events.index(("module_init",), 1)


def test_adapter_rejects_invalid_frames(vendored_epd):
    epd_class, config = vendored_epd
    display = Waveshare5in83V2Display(epd_factory=epd_class, epdconfig=config)
    display.initialize()
    before = len(config.spi_bytes)
    with pytest.raises(ValueError, match="1-bit"):
        display.refresh(Frame(image=Image.new("RGB", (648, 480)), zones=dict(layout.ZONES)), full_refresh=True)
    with pytest.raises(ValueError, match="648x480"):
        display.refresh(Frame(image=Image.new("1", (648, 472))), full_refresh=True)
    assert len(config.spi_bytes) == before

    with pytest.raises(RuntimeError, match="not initialised"):
        Waveshare5in83V2Display(epd_factory=epd_class, epdconfig=config).refresh(
            make_frame(), full_refresh=True
        )


def test_adapter_close_is_idempotent(vendored_epd):
    epd_class, config = vendored_epd
    display = Waveshare5in83V2Display(epd_factory=epd_class, epdconfig=config)
    display.initialize()
    display.close()
    display.close()
    assert display.initialized is False
    assert config.module_exit_calls == [False]  # vendor sleep() calls module_exit()
    assert 0x50 in commands(config.events)  # DEEP_SLEEP command
    assert 0x07 in commands(config.events)


def test_adapter_rejects_non_positive_busy_timeout():
    with pytest.raises(ValueError, match="busy_timeout_seconds"):
        Waveshare5in83V2Display(busy_timeout_seconds=0)


def test_adapter_explains_missing_hardware_dependencies(monkeypatch):
    monkeypatch.setitem(sys.modules, "helperdisplay.display.waveshare_epd.epdconfig", None)
    sys.modules.pop("helperdisplay.display.waveshare_epd.epd5in83_V2", None)
    try:
        with pytest.raises(RuntimeError, match="hardware extras"):
            Waveshare5in83V2Display().initialize()
    finally:
        sys.modules.pop("helperdisplay.display.waveshare_epd.epd5in83_V2", None)


# ---------------------------------------------------------------------------
# Coordinator recovery and real-panel smoke sequence
# ---------------------------------------------------------------------------


def test_coordinator_recovers_from_spi_failure_on_waveshare_adapter(vendored_epd):
    epd_class, config = vendored_epd
    display = Waveshare5in83V2Display(epd_factory=epd_class, epdconfig=config)
    coordinator = RefreshCoordinator(
        render=lambda now, synced: make_frame(),
        shutdown_frame=lambda now: make_frame(),
        display=display,
        full_refresh_minutes=lambda: 10,
        ntp_wait_seconds=0,
    )
    config.fail_spi_next = True
    coordinator.start()
    try:
        deadline = time.monotonic() + 2.0
        while coordinator.refresh_count < 1 and time.monotonic() < deadline:
            time.sleep(0.01)
        assert coordinator.refresh_count == 1
        assert coordinator.status()["last_error"] is None
        assert coordinator.status()["last_refresh_action"] == "full"
        assert [t.mode for t in display.timings] == ["full"]  # failed attempt not timed
        assert config.module_init_count >= 2  # boot + bounded reinitialise
    finally:
        coordinator.stop()


def test_run_panel_smoke_exercises_full_partial_and_shutdown(vendored_epd, tmp_path):
    epd_class, config = vendored_epd
    display = Waveshare5in83V2Display(epd_factory=epd_class, epdconfig=config)
    clock = {"now": FIXED}
    store = ConfigStore(tmp_path / "config.json", watch_interval=0.02)
    summary = run_panel_smoke(
        store,
        display,
        wall_clock=lambda: clock["now"],
        ntp_wait_seconds=0,
        step_timeout_seconds=3.0,
        sleep=lambda _: None,
    )
    assert summary["actions"] == ["full", "partial", "partial", "full", "full (shutdown)"]
    assert summary["status"]["refresh_count"] == 5
    assert summary["status"]["shutdown_complete"] is True
    assert summary["status"]["panel_unhealthy"] is False
    assert [t["mode"] for t in summary["timings"]] == [
        "full",
        "partial",
        "partial",
        "full",
        "full",
    ]


def test_panel_smoke_detects_repeated_panel_failure(vendored_epd, tmp_path):
    epd_class, config = vendored_epd
    config.always_fail_spi = True
    display = Waveshare5in83V2Display(epd_factory=epd_class, epdconfig=config)
    store = ConfigStore(tmp_path / "config.json", watch_interval=0.02)
    with pytest.raises(RuntimeError, match="panel reported unhealthy"):
        run_panel_smoke(
            store,
            display,
            wall_clock=lambda: FIXED,
            ntp_wait_seconds=0,
            step_timeout_seconds=3.0,
            sleep=lambda _: None,
        )


# ---------------------------------------------------------------------------
# CLI flags
# ---------------------------------------------------------------------------


def test_cli_hardware_mode_flags():
    args = build_parser().parse_args(["--hardware", "--panel-smoke", "--busy-timeout", "25"])
    assert args.hardware is True
    assert args.simulator is False
    assert args.panel_smoke is True
    assert args.busy_timeout == 25.0
    assert args.config.parts == (".helperdisplay-dev", "config.json")

    for argv in (
        ["--simulator", "--hardware"],
        ["--simulator", "--panel-smoke"],
        ["--simulator", "--busy-timeout", "20"],
        ["--hardware", "--panel-smoke", "--live-data"],
        ["--hardware", "--busy-timeout", "0", "--once"],
        ["--once"],
    ):
        with pytest.raises(SystemExit) as error:
            main(argv)
        assert error.value.code == 2
