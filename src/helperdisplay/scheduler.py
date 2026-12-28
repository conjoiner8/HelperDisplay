"""Refresh policy and display coordinator.

This module owns the minute clock and every panel operation. It decides whether
a frame needs a **full** refresh, a **partial** refresh or **no panel operation**
at all, coalesces duplicate requests so refreshes never overlap, and handles the
boot NTP-wait and clean-shutdown sequences described in docs/ARCHITECTURE.md §4.

The coordinator is deliberately independent of config parsing, provider code and
display hardware: ``app.py`` supplies a ``render`` callable producing a
:class:`~helperdisplay.display.base.Frame`, a ``full_refresh_minutes`` callable
reading the active config, and a ``shutdown_frame`` callable for the
safe-to-power-off screen. That keeps the policy unit-testable with fake clocks
and fake display adapters.
"""

from __future__ import annotations

import logging
import threading
import time
from collections.abc import Callable, Mapping
from dataclasses import dataclass, replace
from datetime import datetime, timedelta, timezone
from typing import Any, Literal

from .display.base import DisplayAdapter, Frame
from .render import layout

logger = logging.getLogger(__name__)

DEFAULT_NTP_WAIT_SECONDS = 20.0
NTP_POLL_SECONDS = 0.25
MIN_WAIT_SECONDS = 0.05
MAX_PANEL_REINIT_ATTEMPTS = 2

RefreshReason = Literal[
    "boot", "config", "minute", "periodic", "clock_sync", "data", "manual", "shutdown"
]
RefreshAction = Literal["full", "partial", "noop"]

# Higher priority wins when several requests are queued while the panel is busy.
_REASON_PRIORITY: Mapping[str, int] = {
    "minute": 1,
    "data": 2,
    "manual": 2,
    "clock_sync": 3,
    "config": 4,
    "boot": 5,
    "shutdown": 6,
}


def _require_aware_utc(value: datetime, name: str) -> datetime:
    if not isinstance(value, datetime) or value.tzinfo is None or value.utcoffset() is None:
        raise ValueError(f"{name} must be a timezone-aware datetime")
    return value.astimezone(timezone.utc)


def seconds_until_next_minute(now: datetime) -> float:
    """Seconds remaining until the next wall-clock minute boundary (UTC-based).

    Scheduler waits are computed from UTC so Europe/London DST transitions never
    produce a duplicate or skipped minute tick.
    """

    utc = _require_aware_utc(now, "now")
    remaining = 60.0 - (utc.second + utc.microsecond / 1_000_000)
    return max(MIN_WAIT_SECONDS, min(60.0, remaining))


def minute_bucket(now: datetime) -> datetime:
    """UTC minute containing ``now`` (for tick/deduplication checks)."""

    return _require_aware_utc(now, "now").replace(second=0, microsecond=0)


def zone_pixels(frame: Frame, name: str) -> bytes:
    """Raw 1-bit pixels of one named zone, used for exact change detection."""

    zone = frame.zones[name]
    return frame.image.crop((zone.left, zone.top, zone.right, zone.bottom)).tobytes()


def changed_zones(frame: Frame, previous: Frame | None) -> tuple[str, ...]:
    """Names of zones whose pixels differ from the last painted frame."""

    if previous is None:
        return tuple(frame.zones)
    if frame.zones != previous.zones or frame.image.size != previous.image.size:
        return tuple(frame.zones)
    return tuple(
        name for name in frame.zones if zone_pixels(frame, name) != zone_pixels(previous, name)
    )


@dataclass(frozen=True)
class RefreshDecision:
    """Outcome of evaluating one candidate frame against the refresh policy."""

    action: RefreshAction
    reason: str
    changed_zones: tuple[str, ...] = ()
    periodic_due: bool = False
    partial_since_full: int = 0


def decide_refresh(
    *,
    frame: Frame,
    previous: Frame | None,
    reason: str,
    monotonic_now: float,
    last_full_monotonic: float | None,
    partial_since_full: int,
    full_refresh_minutes: int,
    weekday_changed: bool = False,
) -> RefreshDecision:
    """Apply the approved e-ink refresh policy to one rendered frame.

    * Boot, applied config changes and shutdown always use a full refresh.
    * No pixel change in any zone means no panel operation (a config save still
      forces a full refresh so new text is clean).
    * A full refresh is due when ``full_refresh_minutes`` have elapsed since the
      last full refresh, or when the number of partials since then reaches the
      same threshold; both counters reset on a full refresh.
    * A midnight rollover that changes the children's rota uses a full refresh.
    * Everything else (normally the header clock, or updated weather/trains) is
      a partial refresh.
    """

    changed = changed_zones(frame, previous)
    interval = max(1, int(full_refresh_minutes))
    periodic_due = (
        last_full_monotonic is None
        or monotonic_now - last_full_monotonic >= interval * 60.0
        or partial_since_full >= interval
    )

    if previous is None or reason in ("boot", "config", "shutdown"):
        action: RefreshAction = "full"
    elif not changed:
        return RefreshDecision(
            action="noop",
            reason=reason,
            changed_zones=(),
            periodic_due=False,
            partial_since_full=partial_since_full,
        )
    elif periodic_due:
        action = "full"
        reason = "periodic"
    elif weekday_changed and "kids" in changed:
        action = "full"
        reason = "midnight"
    else:
        action = "partial"

    resulting_partials = 0 if action == "full" else partial_since_full + 1
    return RefreshDecision(
        action=action,
        reason=reason,
        changed_zones=changed,
        periodic_due=periodic_due,
        partial_since_full=resulting_partials,
    )


@dataclass(frozen=True)
class RefreshRequest:
    reason: str
    full: bool = False


@dataclass(frozen=True)
class RefreshRecord:
    """One completed panel operation (or a deliberate no-op)."""

    action: RefreshAction
    reason: str
    changed_zones: tuple[str, ...]
    refreshed_at: datetime
    duration_ms: float
    warnings: tuple[str, ...] = ()


class RefreshCoordinator:
    """Single owner of panel refreshes and the wall-clock minute tick.

    All ``display`` access happens on one worker thread, so refreshes can never
    overlap. Requests arriving while a refresh is in flight are coalesced into
    a single pending request; the highest-priority (or full-refresh) request
    wins. A new desired frame replaces any queued-but-not-started frame.
    """

    def __init__(
        self,
        *,
        render: Callable[[datetime, bool], Frame],
        shutdown_frame: Callable[[datetime], Frame],
        display: DisplayAdapter,
        full_refresh_minutes: Callable[[], int],
        wall_clock: Callable[[], datetime] | None = None,
        monotonic: Callable[[], float] = time.monotonic,
        clock_synced: Callable[[], bool] | bool = True,
        ntp_wait_seconds: float = DEFAULT_NTP_WAIT_SECONDS,
        ntp_poll_seconds: float = NTP_POLL_SECONDS,
        max_frames: int | None = None,
    ) -> None:
        if max_frames is not None and max_frames < 1:
            raise ValueError("max_frames must be at least 1")
        if ntp_wait_seconds < 0 or ntp_poll_seconds <= 0:
            raise ValueError("NTP timings must be non-negative and poll positive")
        self._render = render
        self._shutdown_frame = shutdown_frame
        self._display = display
        self._full_refresh_minutes = full_refresh_minutes
        self._wall_clock = wall_clock or (lambda: datetime.now(timezone.utc))
        self._monotonic = monotonic
        self._clock_synced = clock_synced
        self._ntp_wait_seconds = float(ntp_wait_seconds)
        self._ntp_poll_seconds = float(ntp_poll_seconds)
        self._max_frames = max_frames

        self._guard = threading.RLock()
        self._wake = threading.Event()
        self._stop_event = threading.Event()
        self._shutdown_event = threading.Event()
        self._pending: RefreshRequest | None = None
        self._thread: threading.Thread | None = None
        self._display_initialized = False
        self._display_closed = False

        self._last_frame: Frame | None = None
        self._last_weekday: str | None = None
        self._last_full_monotonic: float | None = None
        self._partial_since_full = 0
        self._refresh_count = 0
        self._full_count = 0
        self._partial_count = 0
        self._noop_count = 0
        self._last_record: RefreshRecord | None = None
        self._last_error: str | None = None
        self._panel_unhealthy = False
        self._last_synced: bool = self._is_synced()
        self._synced_at: datetime | None = self._wall_clock() if self._last_synced else None
        self._shutdown_complete = False

    # -- state / metrics ----------------------------------------------------

    @property
    def running(self) -> bool:
        thread = self._thread
        return thread is not None and thread.is_alive()

    @property
    def refresh_count(self) -> int:
        with self._guard:
            return self._refresh_count

    @property
    def partial_since_full(self) -> int:
        with self._guard:
            return self._partial_since_full

    @property
    def last_frame(self) -> Frame | None:
        with self._guard:
            return self._last_frame

    def status(self) -> dict[str, Any]:
        """JSON-safe refresh metrics for logs and the Phase 4 status API."""

        with self._guard:
            now = self._wall_clock()
            last = self._last_record
            return {
                "running": self.running,
                "clock_synced": self._last_synced,
                "clock_synced_at": self._synced_at.isoformat() if self._synced_at else None,
                "refresh_count": self._refresh_count,
                "full_refresh_count": self._full_count,
                "partial_refresh_count": self._partial_count,
                "noop_count": self._noop_count,
                "partial_since_full": self._partial_since_full,
                "full_refresh_minutes": int(self._full_refresh_minutes()),
                "next_refresh_at": (
                    (minute_bucket(now) + timedelta(minutes=1))
                    .isoformat()
                    .replace("+00:00", "Z")
                ),
                "last_refresh_at": last.refreshed_at.isoformat().replace("+00:00", "Z")
                if last is not None
                else None,
                "last_refresh_action": last.action if last is not None else None,
                "last_refresh_reason": last.reason if last is not None else None,
                "last_changed_zones": list(last.changed_zones) if last is not None else [],
                "last_duration_ms": last.duration_ms if last is not None else None,
                "last_warnings": list(last.warnings) if last is not None else [],
                "last_error": self._last_error,
                "panel_unhealthy": self._panel_unhealthy,
                "shutdown_complete": self._shutdown_complete,
            }

    # -- requests -----------------------------------------------------------

    def request_refresh(self, *, full: bool = False, reason: str = "manual") -> None:
        """Request a refresh; coalesce with any queued-but-not-started request."""

        incoming = RefreshRequest(reason=reason, full=full)
        with self._guard:
            existing = self._pending
            if existing is None or _REASON_PRIORITY.get(reason, 0) > _REASON_PRIORITY.get(
                existing.reason, 0
            ):
                self._pending = RefreshRequest(
                    reason=reason,
                    full=existing.full or incoming.full if existing is not None else incoming.full,
                )
        self._wake.set()

    def request_shutdown(self) -> None:
        """Signal the worker to paint the safe-to-power-off frame and close."""

        self._shutdown_event.set()
        self._wake.set()

    # -- lifecycle ----------------------------------------------------------

    def start(self, *, once: bool = False) -> None:
        if self.running:
            raise RuntimeError("RefreshCoordinator is already running")
        with self._guard:
            self._wake.clear()
            self._stop_event.clear()
            self._shutdown_event.clear()
            self._pending = None
            self._last_frame = None
            self._last_weekday = None
            self._last_full_monotonic = None
            self._partial_since_full = 0
            self._refresh_count = 0
            self._full_count = 0
            self._partial_count = 0
            self._noop_count = 0
            self._last_record = None
            self._last_error = None
            self._panel_unhealthy = False
            self._last_synced = self._is_synced()
            self._synced_at = self._wall_clock() if self._last_synced else None
            self._shutdown_complete = False
        self._display_initialized = False
        self._display_closed = False
        self._display.initialize()
        self._display_initialized = True
        thread = threading.Thread(
            target=self._worker,
            kwargs={"once": once},
            name="helperdisplay-refresh",
            daemon=True,
        )
        self._thread = thread
        thread.start()
        if once:
            thread.join()

    def run(self, *, once: bool = False) -> None:
        self.start(once=once)
        try:
            thread = self._thread
            if thread is not None and thread is not threading.current_thread():
                thread.join()
        finally:
            self.stop()

    def join(self, timeout: float | None = None) -> None:
        thread = self._thread
        if thread is not None and thread is not threading.current_thread():
            thread.join(timeout=timeout)

    def stop(self, *, timeout: float = 10.0) -> None:
        """Stop scheduling, let any in-flight refresh finish, then close panel."""

        self._stop_event.set()
        self._wake.set()
        self.join(timeout=timeout)
        self._close_display()

    def shutdown(self, *, timeout: float = 10.0) -> None:
        """Perform the approved clean-shutdown sequence synchronously."""

        self.request_shutdown()
        self.join(timeout=timeout)
        self._close_display()

    def _close_display(self) -> None:
        with self._guard:
            if self._display_closed or not self._display_initialized:
                return
            self._display_closed = True
        try:
            self._display.close()
        except Exception:  # noqa: BLE001 - shutdown must never be blocked
            logger.exception("could not close display cleanly")

    # -- worker -------------------------------------------------------------

    def _is_synced(self) -> bool:
        value = self._clock_synced
        return bool(value() if callable(value) else value)

    def _wait_for_clock_sync(self) -> None:
        """Wait up to ~20 s for NTP before painting the first frame."""

        deadline = self._monotonic() + self._ntp_wait_seconds
        while not self._is_synced():
            if self._stop_event.is_set() or self._shutdown_event.is_set():
                return
            remaining = deadline - self._monotonic()
            if remaining <= 0:
                return
            self._wake.wait(min(self._ntp_poll_seconds, remaining))
            self._wake.clear()

    def _take_pending(self) -> RefreshRequest | None:
        with self._guard:
            pending = self._pending
            self._pending = None
        return pending

    def _worker(self, *, once: bool) -> None:
        try:
            self._wait_for_clock_sync()
            if self._shutdown_event.is_set() or self._stop_event.is_set():
                return
            with self._guard:
                self._last_synced = self._is_synced()
                self._synced_at = self._wall_clock() if self._last_synced else None

            # First frame after boot is always a full refresh, even when the
            # clock is still waiting for NTP.
            self._paint(
                RefreshRequest(reason="boot", full=True),
                synced=self._is_synced(),
            )
            if once:
                return

            while not self._stop_event.is_set() and not self._shutdown_event.is_set():
                if self._panel_unhealthy:
                    # Bounded recovery exhausted; let systemd restart with backoff
                    # instead of stressing the panel in a tight retry loop.
                    logger.error("panel unusable after bounded reinitialise; exiting for restart")
                    break
                self._check_clock_sync()
                pending = self._take_pending()
                if pending is not None:
                    self._paint(pending, synced=self._is_synced())
                    continue
                if self._max_frames is not None and self.refresh_count >= self._max_frames:
                    break
                if self._painting_stop_requested():
                    break
                wait = self._wait_seconds()
                self._wake.wait(wait)
                self._wake.clear()
        except Exception:  # noqa: BLE001 - one bad cycle must not kill the app
            logger.exception("refresh coordinator worker failed")
            with self._guard:
                self._last_error = "refresh coordinator failed unexpectedly"
        finally:
            if self._shutdown_event.is_set():
                self._paint_shutdown_frame()
            self._close_display()

    def _check_clock_sync(self) -> None:
        synced = self._is_synced()
        with self._guard:
            changed = synced != self._last_synced
            if changed:
                self._last_synced = synced
                if synced:
                    self._synced_at = self._wall_clock()
        if changed:
            logger.info("system clock %s", "synced" if synced else "unsynced")
            self.request_refresh(reason="clock_sync")

    def _painting_stop_requested(self) -> bool:
        if self._stop_event.is_set() or self._shutdown_event.is_set():
            return True
        if self._max_frames is not None and self.refresh_count >= self._max_frames:
            return True
        return False

    def _wait_seconds(self) -> float:
        if not self._last_synced:
            return min(self._ntp_poll_seconds, seconds_until_next_minute(self._wall_clock()))
        return seconds_until_next_minute(self._wall_clock())

    def _paint(self, request: RefreshRequest, *, synced: bool) -> None:
        if self._painting_stop_requested() and request.reason != "shutdown":
            return

        started = self._monotonic()
        now = self._wall_clock()
        try:
            frame = self._render(now, synced)
            frame.validate()
            weekday = layout.weekday_key(now)
            with self._guard:
                decision = decide_refresh(
                    frame=frame,
                    previous=self._last_frame,
                    reason=request.reason,
                    monotonic_now=started,
                    last_full_monotonic=self._last_full_monotonic,
                    partial_since_full=self._partial_since_full,
                    full_refresh_minutes=int(self._full_refresh_minutes()),
                    weekday_changed=weekday != self._last_weekday,
                )
        except Exception as error:  # noqa: BLE001 - keep the scheduler alive
            logger.exception("could not render frame for %s refresh", request.reason)
            with self._guard:
                self._last_error = f"render failed: {type(error).__name__}"
            return

        duration_ms = round((self._monotonic() - started) * 1000.0, 3)
        if decision.action == "noop":
            with self._guard:
                self._noop_count += 1
                self._last_record = RefreshRecord(
                    action="noop",
                    reason=decision.reason,
                    changed_zones=(),
                    refreshed_at=now,
                    duration_ms=duration_ms,
                    warnings=frame.warnings,
                )
            logger.debug("skipped %s refresh: no zone pixels changed", decision.reason)
            return

        if not self._attempt_display_refresh(frame, full_refresh=decision.action == "full"):
            if not self._recover_panel(frame):
                with self._guard:
                    self._panel_unhealthy = True
                return
            # A full-refresh baseline resets ghosting and the partial counter.
            decision = replace(decision, action="full", periodic_due=True)

        with self._guard:
            self._last_frame = frame
            self._last_weekday = weekday
            self._refresh_count += 1
            if decision.action == "full":
                self._full_count += 1
                self._last_full_monotonic = started
                self._partial_since_full = 0
            else:
                self._partial_count += 1
                self._partial_since_full = decision.partial_since_full
            self._last_error = None
            self._last_record = RefreshRecord(
                action=decision.action,
                reason=decision.reason,
                changed_zones=decision.changed_zones,
                refreshed_at=now,
                duration_ms=duration_ms,
                warnings=frame.warnings,
            )
        logger.info(
            "panel %s refresh (%s; zones=%s; partials_since_full=%d)",
            decision.action,
            decision.reason,
            ",".join(decision.changed_zones),
            self._partial_since_full,
        )
        if frame.warnings:
            logger.warning("layout warnings in %s frame: %s", decision.reason, "; ".join(frame.warnings))

    def _attempt_display_refresh(self, frame: Frame, *, full_refresh: bool) -> bool:
        try:
            self._display.refresh(frame, full_refresh=full_refresh)
            return True
        except Exception as error:  # noqa: BLE001 - panel errors must not crash the loop
            logger.exception("panel %s refresh failed", "full" if full_refresh else "partial")
            with self._guard:
                self._last_error = f"display refresh failed: {type(error).__name__}"
            return False

    def _recover_panel(self, frame: Frame) -> bool:
        """Bounded reinitialise + full-refresh baseline after a panel error."""

        for attempt in range(1, MAX_PANEL_REINIT_ATTEMPTS + 1):
            try:
                self._display.initialize()
            except Exception as error:  # noqa: BLE001 - keep recovery bounded
                logger.exception("panel reinitialise attempt %d failed", attempt)
                with self._guard:
                    self._last_error = f"panel reinitialise failed: {type(error).__name__}"
                continue
            try:
                self._display.refresh(frame, full_refresh=True)
                logger.warning("panel recovered after reinitialise (attempt %d)", attempt)
                return True
            except Exception as error:  # noqa: BLE001 - keep recovery bounded
                logger.exception("panel full-refresh baseline attempt %d failed", attempt)
                with self._guard:
                    self._last_error = f"panel recovery failed: {type(error).__name__}"
        return False

    def _paint_shutdown_frame(self) -> None:
        """Finish any in-flight refresh, then paint the safe-to-power-off frame."""

        try:
            frame = self._shutdown_frame(self._wall_clock())
            frame.validate()
            self._display.refresh(frame, full_refresh=True)
            with self._guard:
                self._refresh_count += 1
                self._full_count += 1
                self._last_record = RefreshRecord(
                    action="full",
                    reason="shutdown",
                    changed_zones=tuple(frame.zones),
                    refreshed_at=self._wall_clock(),
                    duration_ms=0.0,
                    warnings=frame.warnings,
                )
            logger.info("painted shutdown frame (full refresh)")
        except Exception:  # noqa: BLE001 - never block systemd poweroff
            logger.exception("could not paint shutdown frame; exiting anyway")
        finally:
            with self._guard:
                self._shutdown_complete = True
