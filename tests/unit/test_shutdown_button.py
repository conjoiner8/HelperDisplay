"""Hardware-free tests for the Phase 5 shutdown button daemon."""

from __future__ import annotations

import threading
from types import SimpleNamespace

import pytest

from helperdisplay import shutdown_button as sb


def make_detector(*, hold=3.0, debounce=0.05, callback=None):
    calls = []

    def default_callback():
        calls.append("poweroff")
        return True

    detector = sb.HoldDetector(
        hold_seconds=hold,
        debounce_seconds=debounce,
        on_poweroff=callback or default_callback,
    )
    return detector, calls


def test_short_press_is_ignored():
    detector, calls = make_detector()
    assert detector.update(False, 0.0) is None
    assert detector.update(True, 1.0) is None
    assert detector.update(True, 1.05).kind == "pressed"
    event = detector.update(False, 2.0)
    assert event is None
    event = detector.update(False, 2.05)
    assert event.kind == "short_press"
    assert calls == []
    assert not detector.accepted


def test_debounced_glitch_is_ignored():
    detector, calls = make_detector()
    detector.update(False, 0.0)
    detector.update(True, 1.0)
    detector.update(False, 1.02)  # shorter than debounce
    detector.update(True, 1.04)
    detector.update(False, 1.06)
    for t in (1.1, 1.2, 2.0, 5.0):
        assert detector.update(False, t) is None
    assert calls == []
    assert not detector.stable_pressed


def test_long_hold_requests_poweroff_once_until_release():
    detector, calls = make_detector()
    detector.update(False, 0.0)
    detector.update(True, 1.0)
    assert detector.update(True, 1.05).kind == "pressed"
    assert detector.update(True, 3.99) is None
    event = detector.update(True, 4.0)  # 3.0 s from first contact
    assert event.kind == "poweroff_requested"
    assert calls == ["poweroff"]
    assert detector.accepted
    # Continued hold / repeated samples must not request poweroff again.
    assert detector.update(True, 4.5) is None
    assert detector.update(True, 10.0) is None
    assert calls == ["poweroff"]
    # Release re-arms for a later long press.
    detector.update(False, 11.0)
    event = detector.update(False, 11.05)
    assert event.kind == "released"
    assert not detector.accepted
    detector.update(True, 12.0)
    detector.update(True, 12.05)
    assert detector.update(True, 15.0).kind == "poweroff_requested"
    assert calls == ["poweroff", "poweroff"]


def test_release_before_hold_threshold_does_not_trigger_when_raw_released():
    detector, calls = make_detector()
    detector.update(False, 0.0)
    detector.update(True, 1.0)
    detector.update(True, 1.05)
    # Released just before 3 s, within debounce window of the threshold.
    assert detector.update(False, 3.9) is None
    assert detector.update(False, 3.91) is None
    assert calls == []
    event = detector.update(False, 3.96)
    assert event.kind == "short_press"
    assert calls == []


def test_failed_poweroff_logs_and_rearms_without_loop(caplog):
    calls = []

    def fail():
        calls.append("attempt")
        return False

    detector, _ = make_detector(callback=fail)
    detector.update(False, 0.0)
    detector.update(True, 1.0)
    detector.update(True, 1.05)
    with caplog.at_level("INFO"):
        event = detector.update(True, 4.0)
    assert event.kind == "poweroff_failed"
    assert calls == ["attempt"]
    # No automatic retries while still held.
    assert detector.update(True, 5.0) is None
    assert detector.update(True, 20.0) is None
    assert calls == ["attempt"]
    # A later long press can try again after the fault is fixed.
    detector.update(False, 21.0)
    detector.update(False, 21.05)
    detector.update(True, 22.0)
    detector.update(True, 22.05)
    assert detector.update(True, 25.0).kind == "poweroff_failed"
    assert calls == ["attempt", "attempt"]


def test_poweroff_exception_is_contained():
    def explode():
        raise RuntimeError("systemd unavailable")

    detector, _ = make_detector(callback=explode)
    detector.update(False, 0.0)
    detector.update(True, 1.0)
    detector.update(True, 1.05)
    event = detector.update(True, 4.0)
    assert event.kind == "poweroff_failed"


def test_poweroff_system_success_failure_and_oserror(monkeypatch):
    calls = []

    def fake_ok(command, **kwargs):
        calls.append(command)
        return SimpleNamespace(returncode=0)

    monkeypatch.setattr(sb.subprocess, "run", fake_ok)
    assert sb.poweroff_system() is True
    assert calls == [["systemctl", "poweroff"]]

    monkeypatch.setattr(
        sb.subprocess, "run", lambda command, **kwargs: SimpleNamespace(returncode=1)
    )
    assert sb.poweroff_system() is False

    def raise_oserror(command, **kwargs):
        raise OSError("systemctl not found")

    monkeypatch.setattr(sb.subprocess, "run", raise_oserror)
    assert sb.poweroff_system() is False


class FakeButton:
    def __init__(self, states):
        self._states = list(states)
        self.closed = False

    @property
    def is_pressed(self):
        if not self._states:
            return False
        return self._states.pop(0)

    def close(self):
        self.closed = True


def test_daemon_polls_and_closes_button():
    events = []

    def callback():
        events.append("poweroff")
        return True

    button = FakeButton([False, True, True, True, True])
    times = iter([0.0, 1.0, 1.05, 4.0, 4.5])
    daemon = sb.ShutdownButtonDaemon(
        button,
        hold_seconds=3.0,
        debounce_seconds=0.05,
        poll_interval_seconds=0.001,
        poweroff=callback,
        clock=lambda: next(times),
    )
    # Poll until the fake clock runs out; run loop with pre-set stop event to
    # only exercise clean close without sleeping.
    stop = threading.Event()
    stop.set()
    daemon.run(stop)
    assert button.closed

    button2 = FakeButton([False, True, True, True, True])
    times2 = iter([0.0, 1.0, 1.05, 4.0, 4.5])
    daemon2 = sb.ShutdownButtonDaemon(
        button2,
        hold_seconds=3.0,
        debounce_seconds=0.05,
        poll_interval_seconds=0.001,
        poweroff=callback,
        clock=lambda: next(times2),
    )
    results = [daemon2.poll_once() for _ in range(5)]
    assert [r.kind for r in results if r is not None] == [
        "pressed",
        "poweroff_requested",
    ]
    assert events == ["poweroff"]


def test_cli_defaults_and_validation():
    args = sb.build_parser().parse_args([])
    assert args.pin == 5
    assert args.hold == 3.0
    assert args.debounce == pytest.approx(0.05)
    assert args.dry_run is False

    for argv in (
        ["--pin", "-1"],
        ["--pin", "99"],
        ["--hold", "0"],
        ["--debounce", "-0.1"],
        ["--poll-interval", "0"],
    ):
        with pytest.raises(SystemExit) as error:
            sb.main(argv)
        assert error.value.code == 2


def test_module_imports_without_gpiozero():
    # The module is already imported on this development machine without
    # gpiozero; lazy GPIO imports are what make that work.
    assert sb.DEFAULT_BUTTON_GPIO == 5
    assert sb.DEFAULT_HOLD_SECONDS == 3.0
