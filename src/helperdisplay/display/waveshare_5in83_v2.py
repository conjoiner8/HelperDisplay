"""Waveshare 5.83" e-Paper HAT V2 (648 x 480) display adapter.

This is the only module that imports the vendored Waveshare driver and its
``spidev``/``gpiozero`` hardware dependencies, and even those imports are
deferred until :meth:`initialize` so development/test machines can import and
exercise this adapter with a fake panel.

The vendor driver's ``ReadBusy`` is an unbounded loop. This adapter replaces it
on its own ``EPD`` instance with a monotonic bounded wait and raises
:class:`PanelBusyTimeout` if the BUSY line never releases, so the coordinator's
bounded recovery can reinitialise the panel instead of hanging forever.

Refresh flow (matching the vendor V2 driver):

* full refresh: ``init()`` + ``display(buffer)`` (0x10/0x13 + full waveform)
* partial refresh: ``init_Part()`` + ``display_Partial(buffer)`` (full-frame
  partial window, no narrow zone windows in V1)
"""

from __future__ import annotations

import logging
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any, Literal

from .base import DisplayAdapter, Frame, PANEL_HEIGHT, PANEL_WIDTH

logger = logging.getLogger(__name__)

DEFAULT_BUSY_TIMEOUT_SECONDS = 15.0
BUSY_POLL_SECONDS = 0.01
MAX_RECORDED_TIMINGS = 20
_EXPECTED_BUFFER_BYTES = (PANEL_WIDTH // 8) * PANEL_HEIGHT


class PanelBusyTimeout(TimeoutError):
    """The panel BUSY line stayed asserted past the configured deadline."""


@dataclass(frozen=True)
class PanelRefreshTiming:
    """Measured duration of one real panel refresh for hardware bring-up."""

    mode: Literal["full", "partial"]
    duration_ms: float
    at: datetime


class Waveshare5in83V2Display(DisplayAdapter):
    """Sole owner of the SPI panel; all refreshes are serialised."""

    def __init__(
        self,
        *,
        epd_factory: Callable[[], Any] | None = None,
        epdconfig: Any | None = None,
        busy_timeout_seconds: float = DEFAULT_BUSY_TIMEOUT_SECONDS,
        sleep: Callable[[float], None] = time.sleep,
        monotonic: Callable[[], float] = time.monotonic,
    ) -> None:
        if busy_timeout_seconds <= 0:
            raise ValueError("busy_timeout_seconds must be positive")
        self._epd_factory = epd_factory
        self._epdconfig = epdconfig
        self._busy_timeout_seconds = float(busy_timeout_seconds)
        self._sleep = sleep
        self._monotonic = monotonic
        self._lock = threading.RLock()
        self._epd: Any | None = None
        self._mode: Literal["full", "partial"] | None = None
        self._initialized = False
        self._timings: list[PanelRefreshTiming] = []
        self._last_duration_ms: float | None = None

    @property
    def initialized(self) -> bool:
        return self._initialized

    @property
    def timings(self) -> tuple[PanelRefreshTiming, ...]:
        """Most recent measured panel refresh timings, oldest first."""

        with self._lock:
            return tuple(self._timings)

    @property
    def last_duration_ms(self) -> float | None:
        with self._lock:
            return self._last_duration_ms

    # -- driver loading ------------------------------------------------------

    def _load_driver(self) -> tuple[Callable[[], Any], Any]:
        if self._epd_factory is not None and self._epdconfig is not None:
            return self._epd_factory, self._epdconfig
        # Hardware-only imports: safe on dev machines until initialize() is called.
        try:
            from .waveshare_epd import epd5in83_V2, epdconfig
        except (ImportError, RuntimeError) as error:
            raise RuntimeError(
                "Waveshare V2 panel requires a Raspberry Pi with SPI enabled and "
                "the hardware extras installed (pip install -e '.[hardware]')"
            ) from error
        return epd5in83_V2.EPD, epdconfig

    def _bind_bounded_busy_wait(self, epd: Any, config: Any) -> None:
        """Replace the vendor's unbounded busy loop with a bounded wait."""

        def read_busy() -> None:
            deadline = self._monotonic() + self._busy_timeout_seconds
            while config.digital_read(epd.busy_pin) == 0:
                if self._monotonic() >= deadline:
                    raise PanelBusyTimeout(
                        f"panel BUSY line did not release within {self._busy_timeout_seconds:g}s"
                    )
                self._sleep(BUSY_POLL_SECONDS)

        epd.ReadBusy = read_busy

    # -- lifecycle -----------------------------------------------------------

    def initialize(self) -> None:
        """Open SPI, power the panel and establish a full-refresh baseline."""

        with self._lock:
            # Recovery calls initialize() on an already-constructed adapter;
            # release SPI/GPIO before module_init() tries to open them again.
            if self._epd is not None:
                self._release()
            factory, config = self._load_driver()
            epd = factory()
            config = self._epdconfig or config
            self._bind_bounded_busy_wait(epd, config)
            self._epd = epd
            self._epdconfig = config
            self._initialized = False
            self._mode = None
            try:
                # Vendor init() returns -1 on failure and None on success.
                if epd.init() in (-1, False):
                    raise RuntimeError("Waveshare panel module_init failed")
            except BaseException:
                self._release()
                raise
            self._initialized = True
            self._mode = "full"
            logger.info(
                "Waveshare 5.83\" V2 panel initialised (%dx%d; busy timeout %.1fs)",
                PANEL_WIDTH,
                PANEL_HEIGHT,
                self._busy_timeout_seconds,
            )

    def _ensure_mode(self, mode: Literal["full", "partial"]) -> None:
        epd = self._epd
        assert epd is not None
        if self._mode == mode:
            return
        started = self._monotonic()
        result = epd.init() if mode == "full" else epd.init_Part()
        if result in (-1, False):
            raise RuntimeError(f"Waveshare panel {mode} mode init failed")
        self._mode = mode
        logger.debug(
            "panel switched to %s mode in %.1f ms",
            mode,
            (self._monotonic() - started) * 1000.0,
        )

    def refresh(self, frame: Frame, *, full_refresh: bool) -> None:
        """Present a complete frame using the full or full-frame partial path."""

        frame.validate()
        if frame.image.size != (PANEL_WIDTH, PANEL_HEIGHT):
            raise ValueError(f"frame must match the {PANEL_WIDTH}x{PANEL_HEIGHT} panel")
        with self._lock:
            if not self._initialized or self._epd is None:
                raise RuntimeError("panel is not initialised")
            mode: Literal["full", "partial"] = "full" if full_refresh else "partial"
            self._ensure_mode(mode)
            # Pillow mode '1' is row-major MSB-first, byte-aligned; PANEL_WIDTH
            # is a multiple of 8 so this matches the vendor's getbuffer() exactly.
            buffer = frame.image.tobytes()
            if len(buffer) != _EXPECTED_BUFFER_BYTES:
                raise ValueError(
                    f"frame buffer must be {_EXPECTED_BUFFER_BYTES} bytes, got {len(buffer)}"
                )
            started = self._monotonic()
            if full_refresh:
                self._epd.display(buffer)
            else:
                self._epd.display_Partial(buffer)
            duration_ms = round((self._monotonic() - started) * 1000.0, 1)
            self._last_duration_ms = duration_ms
            self._timings.append(
                PanelRefreshTiming(
                    mode=mode,
                    duration_ms=duration_ms,
                    at=datetime.now(timezone.utc),
                )
            )
            if len(self._timings) > MAX_RECORDED_TIMINGS:
                del self._timings[:-MAX_RECORDED_TIMINGS]
            logger.info("panel %s refresh took %.1f ms", mode, duration_ms)

    def _release(self) -> None:
        epd, config, was_initialized = self._epd, self._epdconfig, self._initialized
        self._epd = None
        self._mode = None
        self._initialized = False
        if epd is None or config is None:
            return
        sleep_ok = False
        if was_initialized:
            try:
                epd.sleep()  # vendor sleep() also calls module_exit()
                sleep_ok = True
            except Exception:  # noqa: BLE001 - still release SPI/GPIO
                logger.exception("panel sleep failed during release")
        if not sleep_ok:
            try:
                try:
                    config.module_exit(cleanup=True)
                except TypeError:
                    config.module_exit()
            except Exception:  # noqa: BLE001 - never block shutdown or recovery
                logger.exception("could not release panel SPI/GPIO cleanly")

    def close(self) -> None:
        """Put the panel into deep sleep and release SPI/GPIO; idempotent."""

        with self._lock:
            self._release()
