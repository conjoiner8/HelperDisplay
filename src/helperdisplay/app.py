"""Process entry point.

Phase 1 provides simulator mode only: it loads and watches ``config.json``,
renders the clearly marked placeholder frame whenever the config changes and
on each minute tick, and records frames through the simulator display adapter.
The web UI, data providers, real renderer and hardware adapter arrive in later
phases.
"""

from __future__ import annotations

import argparse
import logging
import threading
from collections.abc import Callable, Sequence
from datetime import datetime, timezone
from pathlib import Path

from .config import ConfigEvent, ConfigStore, DEFAULT_WATCH_INTERVAL_SECONDS
from .display.base import DisplayAdapter
from .display.simulator import SimulatorDisplay
from .render.placeholder import render_placeholder_frame

logger = logging.getLogger(__name__)

DEV_STATE_DIR = Path(".helperdisplay-dev")
DEFAULT_DEV_CONFIG_PATH = DEV_STATE_DIR / "config.json"
DEFAULT_DEV_OUTPUT_DIR = DEV_STATE_DIR / "simulator"


class SimulatorApp:
    """Development runner: config store + watcher + placeholder renderer + simulator.

    ``run(once=True)`` loads (bootstrapping config if needed), paints a single
    full-refresh frame and exits. Long-running mode paints a partial refresh
    each minute and a full refresh whenever a valid config change is applied
    (web save or valid direct file edit). Invalid direct edits do not trigger a
    repaint: the last painted frame stays, matching the approved failure rule.
    """

    def __init__(
        self,
        store: ConfigStore,
        display: DisplayAdapter,
        *,
        wall_clock: Callable[[], datetime] | None = None,
        max_frames: int | None = None,
    ) -> None:
        if max_frames is not None and max_frames < 1:
            raise ValueError("max_frames must be at least 1")
        self.store = store
        self.display = display
        self._wall_clock = wall_clock or (lambda: datetime.now(timezone.utc))
        self._max_frames = max_frames
        self._stop_event = threading.Event()
        self._wake = threading.Event()
        self._pending_full = False
        self._started = False
        self._listener_added = False
        self._refresh_count = 0

    @property
    def refresh_count(self) -> int:
        return self._refresh_count

    @property
    def running(self) -> bool:
        return self._started

    def _on_config_event(self, event: ConfigEvent) -> None:
        # Runs on whichever thread changed the config. Only flag work for the
        # main loop; the display adapter must not be touched from here.
        if event.kind == "applied":
            self._pending_full = True
            self._wake.set()
        # Rejected edits are already logged and exposed via store.external_error.

    def _paint(self, *, full_refresh: bool) -> None:
        config = self.store.config
        frame = render_placeholder_frame(
            config,
            now=self._wall_clock(),
            revision=self.store.revision,
            source=self.store.last_applied_source or "boot",
        )
        self.display.refresh(frame, full_refresh=full_refresh)
        self._refresh_count += 1
        logger.info(
            "simulator frame %d (%s, revision %d)",
            self._refresh_count,
            "full" if full_refresh else "partial",
            self.store.revision,
        )

    def _seconds_to_next_minute(self) -> float:
        now = self._wall_clock().astimezone(timezone.utc)
        remaining = 60.0 - (now.second + now.microsecond / 1_000_000)
        # Avoid a tight loop when the clock lands exactly on a boundary.
        return max(0.05, remaining)

    def start(self) -> None:
        if self._started:
            raise RuntimeError("SimulatorApp is already running")
        self._stop_event.clear()
        self._wake.clear()
        self._pending_full = False
        self._refresh_count = 0

        self.store.load()
        self.display.initialize()
        self.store.add_listener(self._on_config_event)
        self._listener_added = True
        try:
            self.store.start_watching()
            self._started = True
            self._paint(full_refresh=True)
        except BaseException:
            self.store.stop_watching()
            if self._listener_added:
                self.store.remove_listener(self._on_config_event)
                self._listener_added = False
            try:
                self.display.close()
            finally:
                self._started = False
            raise

    def run(self, *, once: bool = False) -> None:
        self.start()
        try:
            if once:
                return
            while not self._stop_event.is_set():
                if self._max_frames is not None and self._refresh_count >= self._max_frames:
                    break
                if self._pending_full:
                    self._pending_full = False
                    self._wake.clear()
                    self._paint(full_refresh=True)
                    continue
                woken = self._wake.wait(self._seconds_to_next_minute())
                if self._stop_event.is_set():
                    break
                if self._pending_full:
                    continue
                self._wake.clear()
                if woken:
                    continue
                self._paint(full_refresh=False)
        finally:
            self.stop()

    def request_stop(self) -> None:
        self._stop_event.set()
        self._wake.set()

    def stop(self) -> None:
        if not self._started:
            return
        self._stop_event.set()
        self.store.stop_watching()
        if self._listener_added:
            self.store.remove_listener(self._on_config_event)
            self._listener_added = False
        try:
            self.display.close()
        finally:
            self._started = False


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="helperdisplay",
        description="HelperDisplay kitchen dashboard (Phase 1: simulator mode).",
    )
    parser.add_argument(
        "--simulator",
        action="store_true",
        help="run with the simulator display adapter and placeholder frame (required in Phase 1)",
    )
    parser.add_argument(
        "--config",
        type=Path,
        default=DEFAULT_DEV_CONFIG_PATH,
        help=f"config.json path (default: {DEFAULT_DEV_CONFIG_PATH})",
    )
    parser.add_argument(
        "--output",
        type=Path,
        default=DEFAULT_DEV_OUTPUT_DIR,
        help=f"simulator artifact directory (default: {DEFAULT_DEV_OUTPUT_DIR})",
    )
    parser.add_argument(
        "--watch-interval",
        type=float,
        default=DEFAULT_WATCH_INTERVAL_SECONDS,
        help=f"seconds between config file polls (default: {DEFAULT_WATCH_INTERVAL_SECONDS})",
    )
    parser.add_argument("--once", action="store_true", help="render one frame and exit")
    parser.add_argument(
        "--max-frames",
        type=int,
        default=None,
        help="stop after this many frames (useful for smoke tests)",
    )
    parser.add_argument(
        "--log-level",
        default="INFO",
        choices=["DEBUG", "INFO", "WARNING", "ERROR"],
        help="logging level (default: INFO)",
    )
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    if not args.simulator:
        parser.error("Phase 1 supports only simulator mode; pass --simulator")
    if args.watch_interval <= 0:
        parser.error("--watch-interval must be positive")
    if args.max_frames is not None and args.max_frames < 1:
        parser.error("--max-frames must be at least 1")

    logging.basicConfig(
        level=getattr(logging, args.log_level),
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    )

    store = ConfigStore(args.config, watch_interval=args.watch_interval)
    display = SimulatorDisplay(args.output)
    app = SimulatorApp(store, display, max_frames=args.max_frames)
    logger.info("simulator output: %s", args.output)
    try:
        app.run(once=args.once)
    except KeyboardInterrupt:
        app.request_stop()
    return 0


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())
