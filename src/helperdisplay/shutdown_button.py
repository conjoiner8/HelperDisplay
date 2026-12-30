"""Root shutdown-button daemon (Phase 5).

The momentary push button is wired between **GPIO 5** (BCM, physical pin 29)
and GND with the internal pull-up enabled (active-low). A press must be held
for three seconds before the daemon asks systemd to power off. Short presses
and contact bounce are ignored; a continued hold or repeat event after
acceptance does not request poweroff more than once. If ``systemctl poweroff``
fails, the failure is logged and there is no retry loop - a later long press
can try again.

Hardware libraries (``gpiozero``) are imported lazily so this module imports
and is unit-testable on development machines without GPIO support.
"""

from __future__ import annotations

import argparse
import logging
import signal
import subprocess
import threading
import time
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from typing import Any

logger = logging.getLogger(__name__)

DEFAULT_BUTTON_GPIO = 5
DEFAULT_PIN = DEFAULT_BUTTON_GPIO
DEFAULT_HOLD_SECONDS = 3.0
DEFAULT_DEBOUNCE_SECONDS = 0.05
DEFAULT_POLL_INTERVAL_SECONDS = 0.05
POWEROFF_COMMAND = ("systemctl", "poweroff")


def poweroff_system() -> bool:
    """Ask systemd to power off once. Returns True when the command succeeded."""

    try:
        result = subprocess.run(list(POWEROFF_COMMAND), check=False)
    except (OSError, subprocess.SubprocessError) as error:
        logger.error("could not run systemctl poweroff: %s", error)
        return False
    returncode = getattr(result, "returncode", 1)
    if returncode != 0:
        logger.error("systemctl poweroff failed with exit code %s", returncode)
        return False
    logger.info("systemctl poweroff requested")
    return True


@dataclass(frozen=True)
class ButtonEvent:
    """One meaningful state-machine event, returned for logs and tests."""

    kind: str
    at: float


class HoldDetector:
    """Debounced press/hold state machine independent of GPIO hardware.

    Feed raw active-low button state samples with a monotonic timestamp via
    :meth:`update`. The detector ignores transitions shorter than
    ``debounce_seconds``, ignores short presses, and invokes ``on_poweroff`` at
    most once per accepted hold. After the button is released it re-arms for a
    later long press (so a failed systemctl call can be retried by the user,
    without an automatic retry loop).
    """

    def __init__(
        self,
        *,
        hold_seconds: float = DEFAULT_HOLD_SECONDS,
        debounce_seconds: float = DEFAULT_DEBOUNCE_SECONDS,
        on_poweroff: Callable[[], Any] | None = None,
    ) -> None:
        if hold_seconds <= 0:
            raise ValueError("hold_seconds must be positive")
        if debounce_seconds < 0:
            raise ValueError("debounce_seconds must not be negative")
        self.hold_seconds = float(hold_seconds)
        self.debounce_seconds = float(debounce_seconds)
        self._on_poweroff = on_poweroff
        self._raw_pressed = False
        self._stable_pressed = False
        self._raw_changed_at: float | None = None
        self._pressed_at: float | None = None
        self._accepted = False
        self._initialized = False

    @property
    def stable_pressed(self) -> bool:
        return self._stable_pressed

    @property
    def accepted(self) -> bool:
        """True after poweroff has been requested for the current hold."""

        return self._accepted

    def update(self, raw_pressed: bool, now: float) -> ButtonEvent | None:
        raw_pressed = bool(raw_pressed)
        if not self._initialized:
            self._initialized = True
            self._raw_pressed = raw_pressed
            self._stable_pressed = raw_pressed
            self._raw_changed_at = now
            if raw_pressed:
                self._pressed_at = now
                logger.debug("button pressed at %.3f", now)
            return ButtonEvent("pressed", now) if raw_pressed else None

        if raw_pressed != self._raw_pressed:
            self._raw_pressed = raw_pressed
            self._raw_changed_at = now
            logger.debug(
                "button raw %s at %.3f", "pressed" if raw_pressed else "released", now
            )

        # Only accept a new level after it has been stable for the debounce
        # interval, suppressing contact bounce and brief glitches.
        epsilon = 1e-9
        if (
            self._raw_pressed != self._stable_pressed
            and self._raw_changed_at is not None
            and now - self._raw_changed_at + epsilon >= self.debounce_seconds
        ):
            self._stable_pressed = self._raw_pressed
            if self._stable_pressed:
                # Time the hold from first contact, not after debounce, so the
                # user-visible hold remains three seconds.
                self._pressed_at = self._raw_changed_at
                self._accepted = False
                logger.info("shutdown button pressed; hold for %.1f s to power off", self.hold_seconds)
                event = ButtonEvent("pressed", now)
            else:
                was_accepted = self._accepted
                hold = (
                    now - self._pressed_at if self._pressed_at is not None else 0.0
                )
                self._pressed_at = None
                self._accepted = False
                if was_accepted:
                    logger.info("shutdown button released; daemon re-armed")
                    event = ButtonEvent("released", now)
                else:
                    logger.info(
                        "shutdown button released after %.1f s (short press ignored)",
                        max(0.0, hold),
                    )
                    event = ButtonEvent("short_press", now)
            return event

        if (
            self._stable_pressed
            and self._raw_pressed
            and not self._accepted
            and self._pressed_at is not None
            and now - self._pressed_at + epsilon >= self.hold_seconds
        ):
            self._accepted = True
            logger.info(
                "shutdown button held for %.1f s; requesting systemd poweroff",
                self.hold_seconds,
            )
            succeeded = False
            if self._on_poweroff is not None:
                try:
                    result = self._on_poweroff()
                    succeeded = True if result is None else bool(result)
                except Exception:  # noqa: BLE001 - a failed request must not kill the daemon
                    logger.exception("poweroff request raised an exception")
                    succeeded = False
            if succeeded:
                event = ButtonEvent("poweroff_requested", now)
            else:
                logger.error(
                    "poweroff request failed; long-press again after fixing the fault"
                )
                event = ButtonEvent("poweroff_failed", now)
            return event
        return None


class GPIOZeroButton:
    """Thin lazy wrapper around ``gpiozero.Button`` for GPIO polling."""

    def __init__(self, pin: int = DEFAULT_BUTTON_GPIO, *, bounce_time: float | None = DEFAULT_DEBOUNCE_SECONDS):
        from gpiozero import Button  # imported lazily; requires the [hardware] extras

        self._button = Button(pin, pull_up=True, bounce_time=bounce_time)
        self.pin = pin

    @property
    def is_pressed(self) -> bool:
        return bool(self._button.is_pressed)

    def close(self) -> None:
        try:
            self._button.close()
        except Exception:  # noqa: BLE001 - closing on the way out is best effort
            logger.debug("could not close GPIO button cleanly", exc_info=True)


class ShutdownButtonDaemon:
    """Poll one active-low button and request poweroff after a long hold."""

    def __init__(
        self,
        button: Any,
        *,
        hold_seconds: float = DEFAULT_HOLD_SECONDS,
        debounce_seconds: float = DEFAULT_DEBOUNCE_SECONDS,
        poll_interval_seconds: float = DEFAULT_POLL_INTERVAL_SECONDS,
        poweroff: Callable[[], Any] = poweroff_system,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        if poll_interval_seconds <= 0:
            raise ValueError("poll_interval_seconds must be positive")
        self.button = button
        self.poll_interval_seconds = float(poll_interval_seconds)
        self._clock = clock
        self.detector = HoldDetector(
            hold_seconds=hold_seconds,
            debounce_seconds=debounce_seconds,
            on_poweroff=poweroff,
        )

    def poll_once(self, now: float | None = None) -> ButtonEvent | None:
        timestamp = self._clock() if now is None else float(now)
        return self.detector.update(bool(self.button.is_pressed), timestamp)

    def run(self, stop_event: threading.Event | None = None) -> None:
        """Poll until ``stop_event`` is set (or forever), then close the button."""

        event = stop_event or threading.Event()
        try:
            while not event.is_set():
                self.poll_once()
                event.wait(self.poll_interval_seconds)
        finally:
            close = getattr(self.button, "close", None)
            if callable(close):
                try:
                    close()
                except Exception:  # noqa: BLE001 - shutdown must not fail on close
                    logger.debug("could not close button cleanly", exc_info=True)


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="helperdisplay-shutdown",
        description=(
            "Watch the HelperDisplay shutdown button and request a clean "
            "systemd poweroff after a 3-second hold."
        ),
    )
    parser.add_argument(
        "--pin",
        type=int,
        default=DEFAULT_BUTTON_GPIO,
        help=f"BCM GPIO pin for the active-low momentary button (default: {DEFAULT_BUTTON_GPIO})",
    )
    parser.add_argument(
        "--hold",
        type=float,
        default=DEFAULT_HOLD_SECONDS,
        help=f"seconds the button must be held (default: {DEFAULT_HOLD_SECONDS})",
    )
    parser.add_argument(
        "--debounce",
        type=float,
        default=DEFAULT_DEBOUNCE_SECONDS,
        help=f"contact debounce in seconds (default: {DEFAULT_DEBOUNCE_SECONDS})",
    )
    parser.add_argument(
        "--poll-interval",
        type=float,
        default=DEFAULT_POLL_INTERVAL_SECONDS,
        help=f"GPIO polling interval in seconds (default: {DEFAULT_POLL_INTERVAL_SECONDS})",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="log the poweroff request without invoking systemctl (for bring-up testing)",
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
    if not 0 <= args.pin <= 27:
        parser.error("--pin must be a BCM GPIO number between 0 and 27")
    if args.hold <= 0:
        parser.error("--hold must be positive")
    if not 0 <= args.debounce <= 1.0:
        parser.error("--debounce must be between 0 and 1 seconds")
    if args.poll_interval <= 0:
        parser.error("--poll-interval must be positive")

    logging.basicConfig(
        level=getattr(logging, args.log_level),
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    )

    if args.dry_run:
        def poweroff() -> bool:
            logger.info("[dry-run] would run: %s", " ".join(POWEROFF_COMMAND))
            return True
    else:
        poweroff = poweroff_system

    try:
        button: Any = GPIOZeroButton(args.pin, bounce_time=args.debounce)
    except ImportError as error:
        logger.error(
            "GPIO support is unavailable (%s); install the hardware extras "
            "(pip install -e '.[hardware]') on the Raspberry Pi",
            error,
        )
        return 1
    except Exception as error:  # noqa: BLE001 - report a clear hardware error
        logger.error("could not open GPIO %d for the shutdown button: %s", args.pin, error)
        return 1

    stop_event = threading.Event()

    def _handle_stop(signum: int, _frame: Any) -> None:
        logger.info("received signal %s; stopping shutdown button daemon", signum)
        stop_event.set()

    for name in ("SIGTERM", "SIGINT"):
        signal_value = getattr(signal, name, None)
        if signal_value is not None:
            try:
                signal.signal(signal_value, _handle_stop)
            except (ValueError, OSError):  # pragma: no cover - non-main thread/platform
                pass

    daemon = ShutdownButtonDaemon(
        button,
        hold_seconds=args.hold,
        debounce_seconds=args.debounce,
        poll_interval_seconds=args.poll_interval,
        poweroff=poweroff,
    )
    logger.info(
        "watching shutdown button on GPIO %d (hold %.1f s, debounce %.2f s)",
        args.pin,
        args.hold,
        args.debounce,
    )
    daemon.run(stop_event)
    return 0


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())
