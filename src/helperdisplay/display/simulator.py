"""Simulator display adapter: writes real frame and zone artifacts as files.

This is the development stand-in for the Waveshare panel. It validates every
frame against the real panel contract (648 x 480, 1-bit) and records what
would have been sent over SPI, so the rest of the app can be exercised without
hardware.
"""

from __future__ import annotations

import hashlib
import io
import json
import os
import re
import tempfile
import threading
import time
from collections.abc import Callable
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from .base import DisplayAdapter, Frame


def _atomic_write_bytes(target: Path, data: bytes) -> None:
    target.parent.mkdir(parents=True, exist_ok=True)
    fd, temp_name = tempfile.mkstemp(prefix=f".{target.name}.", suffix=".tmp", dir=target.parent)
    temp_path = Path(temp_name)
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(data)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temp_path, target)
    except BaseException:
        try:
            temp_path.unlink(missing_ok=True)
        except OSError:
            pass
        raise


class SimulatorDisplay(DisplayAdapter):
    """A display adapter that records refreshes instead of driving SPI.

    Output directory layout::

        latest.png             most recent frame (1-bit 648 x 480 PNG)
        frames/000001-full.png each refresh, numbered, full or partial
        zones.json             zones for the latest frame
        manifest.jsonl         one JSON record per refresh
    """

    def __init__(
        self,
        output_dir: Path | str,
        *,
        wall_clock: Callable[[], datetime] | None = None,
        performance_counter: Callable[[], float] | None = None,
    ) -> None:
        self.output_dir = Path(output_dir)
        self.frames_dir = self.output_dir / "frames"
        self._wall_clock = wall_clock or (lambda: datetime.now(timezone.utc))
        self._performance_counter = performance_counter or time.perf_counter
        self._lock = threading.RLock()
        self._initialized = False
        self._sequence = 0
        self._records: list[dict[str, Any]] = []

    @property
    def initialized(self) -> bool:
        with self._lock:
            return self._initialized

    @property
    def sequence(self) -> int:
        with self._lock:
            return self._sequence

    @property
    def latest_path(self) -> Path:
        return self.output_dir / "latest.png"

    @property
    def manifest_path(self) -> Path:
        return self.output_dir / "manifest.jsonl"

    def initialize(self) -> None:
        with self._lock:
            self.output_dir.mkdir(parents=True, exist_ok=True)
            self.frames_dir.mkdir(parents=True, exist_ok=True)
            # Continue numbering across restarts in the same output directory
            # so earlier simulator frames are never overwritten.
            self._sequence = max(self._sequence, self._existing_sequence())
            self._initialized = True

    def _existing_sequence(self) -> int:
        highest = 0
        if self.manifest_path.exists():
            try:
                for line in self.manifest_path.read_text(encoding="utf-8").splitlines():
                    try:
                        sequence = json.loads(line).get("sequence")
                    except (json.JSONDecodeError, AttributeError):
                        continue
                    if isinstance(sequence, int) and sequence > highest:
                        highest = sequence
            except OSError:
                pass
        if self.frames_dir.is_dir():
            for path in self.frames_dir.iterdir():
                match = re.match(r"^(\d+)-(?:full|partial)\.png$", path.name)
                if match:
                    highest = max(highest, int(match.group(1)))
        return highest

    def refresh(self, frame: Frame, *, full_refresh: bool) -> None:
        frame.validate()
        with self._lock:
            if not self._initialized:
                raise RuntimeError("SimulatorDisplay.initialize() must be called before refresh()")

            started = self._performance_counter()
            self._sequence += 1
            sequence = self._sequence
            mode_name = "full" if full_refresh else "partial"
            frame_name = f"{sequence:06d}-{mode_name}.png"

            buffer = io.BytesIO()
            frame.image.save(buffer, format="PNG")
            png_bytes = buffer.getvalue()

            _atomic_write_bytes(self.frames_dir / frame_name, png_bytes)
            _atomic_write_bytes(self.latest_path, png_bytes)

            zones_payload = {
                "sequence": sequence,
                "label": frame.label,
                "full_refresh": full_refresh,
                "width": frame.image.width,
                "height": frame.image.height,
                "mode": frame.image.mode,
                "warnings": list(frame.warnings),
                "zones": {name: zone.as_dict() for name, zone in frame.zones.items()},
            }
            zones_bytes = (json.dumps(zones_payload, indent=2, sort_keys=True) + "\n").encode("utf-8")
            _atomic_write_bytes(self.output_dir / "zones.json", zones_bytes)

            record: dict[str, Any] = {
                "sequence": sequence,
                "refreshed_at": self._wall_clock().astimezone(timezone.utc).isoformat(),
                "full_refresh": full_refresh,
                "label": frame.label,
                "frame": f"frames/{frame_name}",
                "latest": "latest.png",
                "sha256": hashlib.sha256(png_bytes).hexdigest(),
                "duration_ms": round((self._performance_counter() - started) * 1000.0, 3),
                "warnings": zones_payload["warnings"],
                "zones": zones_payload["zones"],
            }
            self._records.append(record)
            with self.manifest_path.open("a", encoding="utf-8", newline="\n") as manifest:
                manifest.write(json.dumps(record, sort_keys=True) + "\n")

    def close(self) -> None:
        with self._lock:
            self._initialized = False

    @property
    def records(self) -> list[dict[str, Any]]:
        """In-memory copies of the refresh records written to the manifest."""

        with self._lock:
            return [dict(record) for record in self._records]
