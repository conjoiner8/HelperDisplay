"""Process entry point and simulator runner.

This phase wires the config store, optional live ``DataService``, pure dashboard
renderer, refresh coordinator (3C) and simulator display adapter together. The
coordinator owns the minute clock, full/partial/no-op policy, NTP waiting state
and the clean-shutdown frame. Plain simulator runs stay offline; hardware
(Waveshare V2) and the LAN web UI arrive in 3D and Phase 4.
"""

from __future__ import annotations

import argparse
import logging
import signal
import socket
from collections.abc import Callable, Sequence
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from .config import ConfigEvent, ConfigStore, DEFAULT_WATCH_INTERVAL_SECONDS
from .display.base import DisplayAdapter, Frame
from .display.simulator import SimulatorDisplay
from .providers.service import DataService, build_data_service
from .render.dashboard import render_dashboard_frame, render_shutdown_frame
from .scheduler import DEFAULT_NTP_WAIT_SECONDS, RefreshCoordinator
from .state import StateStore

logger = logging.getLogger(__name__)

DEV_STATE_DIR = Path(".helperdisplay-dev")
DEFAULT_DEV_CONFIG_PATH = DEV_STATE_DIR / "config.json"
DEFAULT_DEV_OUTPUT_DIR = DEV_STATE_DIR / "simulator"
DEFAULT_DEV_STATE_PATH = DEV_STATE_DIR / "state.json"
DEFAULT_DEV_STATUS_PATH = DEV_STATE_DIR / "status.json"


def detect_lan_url(port: int) -> str | None:
    """Return ``http://<primary-LAN-IP>:<port>``, or None when offline.

    A UDP connect does not send packets; it only asks the OS which local
    interface would reach the internet, which is the usual primary LAN address.
    """

    address: str | None = None
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as probe:
            probe.connect(("8.8.8.8", 80))
            address = probe.getsockname()[0]
    except OSError:
        address = None
    if not address or address.startswith("127."):
        address = None
        try:
            for info in socket.getaddrinfo(socket.gethostname(), None, socket.AF_INET):
                candidate = info[4][0]
                if candidate and not candidate.startswith("127."):
                    address = candidate
                    break
        except OSError:
            pass
    if address is None:
        return None
    return f"http://{address}:{port}"


class SimulatorApp:
    """Development runner: config store + watcher + renderer + coordinator.

    ``run(once=True)`` loads (bootstrapping config if needed), paints a single
    full-refresh frame and exits. Long-running mode uses the refresh coordinator
    for wall-clock minute ticks, partial updates with periodic full refreshes,
    full refreshes after applied config changes, and the safe-to-power-off frame
    on clean shutdown. Invalid direct edits do not trigger a repaint.

    When ``data_service`` is supplied, one-shot mode performs one synchronous
    refresh (resolve postcodes, fetch weather and trains, write state/status)
    after painting, and long-running mode runs the service's background
    schedule. Without it no provider code or network access is involved.
    """

    def __init__(
        self,
        store: ConfigStore,
        display: DisplayAdapter,
        *,
        wall_clock: Callable[[], datetime] | None = None,
        monotonic: Callable[[], float] | None = None,
        max_frames: int | None = None,
        data_service: DataService | None = None,
        clock_synced: Callable[[], bool] | bool = True,
        ntp_wait_seconds: float = DEFAULT_NTP_WAIT_SECONDS,
        ntp_poll_seconds: float | None = None,
        coordinator: RefreshCoordinator | None = None,
    ) -> None:
        self.store = store
        self.display = display
        self.data_service = data_service
        self._wall_clock = wall_clock or (lambda: datetime.now(timezone.utc))
        self._started = False
        self._listener_added = False

        if coordinator is not None:
            self.coordinator = coordinator
        else:
            kwargs: dict[str, Any] = {
                "render": self._render,
                "shutdown_frame": self._render_shutdown_frame,
                "display": display,
                "full_refresh_minutes": self._full_refresh_minutes,
                "wall_clock": self._wall_clock,
                "clock_synced": clock_synced,
                "ntp_wait_seconds": ntp_wait_seconds,
                "max_frames": max_frames,
            }
            if monotonic is not None:
                kwargs["monotonic"] = monotonic
            if ntp_poll_seconds is not None:
                kwargs["ntp_poll_seconds"] = ntp_poll_seconds
            self.coordinator = RefreshCoordinator(**kwargs)

    # -- state / metrics ----------------------------------------------------

    @property
    def refresh_count(self) -> int:
        return self.coordinator.refresh_count

    @property
    def running(self) -> bool:
        return self._started and self.coordinator.running

    def status(self) -> dict[str, Any]:
        """JSON-safe refresh/status metrics for diagnostics and Phase 4."""

        return self.coordinator.status()

    # -- rendering ----------------------------------------------------------

    def _full_refresh_minutes(self) -> int:
        return self.store.config.display.full_refresh_minutes

    def _render(self, now: datetime, clock_synced: bool) -> Frame:
        config = self.store.config
        state = self.data_service.state_store.state if self.data_service is not None else None
        status = self.data_service.status(config) if self.data_service is not None else None
        return render_dashboard_frame(
            config,
            now=now,
            state=state,
            status=status,
            web_address=detect_lan_url(config.web.port),
            clock_synced=clock_synced,
            trains_configured=self.data_service.trains.configured
            if self.data_service is not None
            else False,
        )

    def _render_shutdown_frame(self, now: datetime) -> Frame:
        return render_shutdown_frame(
            now=now,
            web_address=detect_lan_url(self.store.config.web.port),
        )

    def _on_config_event(self, event: ConfigEvent) -> None:
        # Runs on whichever thread changed the config. Only flag work for the
        # coordinator; the display adapter must not be touched from here.
        if event.kind == "applied":
            self.coordinator.request_refresh(full=True, reason="config")
        # Rejected edits are already logged and exposed via store.external_error.

    def _on_data_change(self) -> None:
        # Weather refresh, postcode resolution or train poll produced new data;
        # the normal refresh policy decides full/partial/no-op.
        self.coordinator.request_refresh(reason="data")

    # -- lifecycle ----------------------------------------------------------

    def start(self, *, once: bool = False) -> None:
        if self._started and self.coordinator.running:
            raise RuntimeError("SimulatorApp is already running")
        self.store.load()
        self._started = True
        self.store.add_listener(self._on_config_event)
        self._listener_added = True
        try:
            self.store.start_watching()
            if self.data_service is not None:
                self.data_service.set_data_change_callback(self._on_data_change)
            self.coordinator.start(once=once)
            if self.data_service is not None:
                if once:
                    config = self.store.config
                    if config is not None:
                        self.data_service.refresh_all(config)
                else:
                    self.data_service.start_runtime(self.store)
        except BaseException:
            self._cleanup()
            raise

    def run(self, *, once: bool = False) -> None:
        try:
            self.start(once=once)
            if once:
                return
            self.coordinator.join()
        except KeyboardInterrupt:
            self.request_shutdown()
            self.coordinator.join(timeout=15.0)
        finally:
            self.stop()

    def request_refresh(self, *, full: bool = False, reason: str = "manual") -> None:
        """Request an immediate refresh cycle (e.g. the Phase 4 'Refresh now')."""

        self.coordinator.request_refresh(full=full, reason=reason)

    def request_shutdown(self) -> None:
        """Signal a clean shutdown; safe to call from a signal handler."""

        self.coordinator.request_shutdown()

    def shutdown(self, *, timeout: float = 15.0) -> None:
        """Perform the clean-shutdown sequence and stop the app."""

        self.coordinator.shutdown(timeout=timeout)
        self.stop()

    def request_stop(self) -> None:
        self.coordinator.stop()

    def _cleanup(self) -> None:
        self._started = False
        self.store.stop_watching()
        if self._listener_added:
            self.store.remove_listener(self._on_config_event)
            self._listener_added = False
        try:
            if self.data_service is not None:
                self.data_service.set_data_change_callback(None)
                self.data_service.stop_runtime()
        finally:
            self.coordinator.stop()

    def stop(self) -> None:
        if not self._started:
            return
        self._cleanup()


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="helperdisplay",
        description="HelperDisplay kitchen dashboard (simulator mode with optional live data).",
    )
    parser.add_argument(
        "--simulator",
        action="store_true",
        help="run with the simulator display adapter and dashboard renderer (required)",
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
        "--ntp-wait",
        type=float,
        default=DEFAULT_NTP_WAIT_SECONDS,
        help=f"seconds to wait for NTP sync on boot before showing the waiting state (default: {DEFAULT_NTP_WAIT_SECONDS})",
    )
    parser.add_argument(
        "--live-data",
        action="store_true",
        help="fetch postcode, weather and train data (off by default; requires network)",
    )
    parser.add_argument(
        "--state",
        type=Path,
        default=None,
        help=f"state.json path used with --live-data (default: {DEFAULT_DEV_STATE_PATH})",
    )
    parser.add_argument(
        "--status",
        type=Path,
        default=None,
        help=f"data status JSON path used with --live-data (default: {DEFAULT_DEV_STATUS_PATH})",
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
        parser.error("Only simulator mode is available; pass --simulator")
    if args.watch_interval <= 0:
        parser.error("--watch-interval must be positive")
    if args.ntp_wait < 0:
        parser.error("--ntp-wait must be non-negative")
    if args.max_frames is not None and args.max_frames < 1:
        parser.error("--max-frames must be at least 1")
    if not args.live_data and (args.state is not None or args.status is not None):
        parser.error("--state and --status are only used with --live-data")

    logging.basicConfig(
        level=getattr(logging, args.log_level),
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    )

    data_service: DataService | None = None
    if args.live_data:
        state_path = args.state or DEFAULT_DEV_STATE_PATH
        status_path = args.status or DEFAULT_DEV_STATUS_PATH
        state_store = StateStore(state_path)
        data_service = build_data_service(state_store, status_path=status_path)
        logger.info(
            "live data enabled: state=%s status=%s trains=%s",
            state_path,
            status_path,
            "configured" if data_service.trains.configured else "not configured",
        )

    store = ConfigStore(args.config, watch_interval=args.watch_interval)
    display = SimulatorDisplay(args.output)
    app = SimulatorApp(
        store,
        display,
        max_frames=args.max_frames,
        data_service=data_service,
        ntp_wait_seconds=args.ntp_wait,
    )
    logger.info("simulator output: %s", args.output)

    # SIGTERM is what systemd sends on clean shutdown; only set the shutdown
    # event here so the coordinator paints the safe-to-power-off frame.
    if hasattr(signal, "SIGTERM"):
        signal.signal(signal.SIGTERM, lambda *_signum: app.request_shutdown())
    try:
        app.run(once=args.once)
    except KeyboardInterrupt:
        app.request_shutdown()
        app.shutdown()
    return 0


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())
