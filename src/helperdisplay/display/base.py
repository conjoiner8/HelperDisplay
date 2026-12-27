"""Common display types and the hardware-independent adapter interface."""

from __future__ import annotations

from abc import ABC, abstractmethod
from collections.abc import Mapping
from dataclasses import dataclass, field

from PIL import Image

PANEL_WIDTH = 648
PANEL_HEIGHT = 480


@dataclass(frozen=True)
class Zone:
    """A named rectangle in panel pixels, with the origin at the top-left.

    Zone boundaries are kept at multiples of 8 px so a later windowed partial
    refresh can be added without changing the layout contract.
    """

    left: int
    top: int
    right: int
    bottom: int

    def __post_init__(self) -> None:
        if self.left < 0 or self.top < 0 or self.right > PANEL_WIDTH or self.bottom > PANEL_HEIGHT:
            raise ValueError(f"zone {self.as_dict()} is outside the {PANEL_WIDTH}x{PANEL_HEIGHT} panel")
        if self.right <= self.left or self.bottom <= self.top:
            raise ValueError(f"zone {self.as_dict()} has a non-positive size")
        if any(value % 8 for value in (self.left, self.top, self.right, self.bottom)):
            raise ValueError(f"zone {self.as_dict()} boundaries must be multiples of 8 px")

    @property
    def width(self) -> int:
        return self.right - self.left

    @property
    def height(self) -> int:
        return self.bottom - self.top

    def as_dict(self) -> dict[str, int]:
        return {
            "x": self.left,
            "y": self.top,
            "width": self.width,
            "height": self.height,
        }


@dataclass(frozen=True)
class Frame:
    """One complete 1-bit panel image plus its named zones.

    ``warnings`` carries layout/fit problems (for example truncated text) so
    preview and golden-image tests can assert that content fits legibly.
    """

    image: Image.Image
    zones: Mapping[str, Zone] = field(default_factory=dict)
    label: str = ""
    warnings: tuple[str, ...] = ()

    def validate(self) -> None:
        if self.image.size != (PANEL_WIDTH, PANEL_HEIGHT):
            raise ValueError(
                f"frame must be {PANEL_WIDTH}x{PANEL_HEIGHT}, got {self.image.size[0]}x{self.image.size[1]}"
            )
        if self.image.mode != "1":
            raise ValueError(f"frame must be 1-bit mode '1', got mode {self.image.mode!r}")


class DisplayAdapter(ABC):
    """Sole owner of the panel.

    Implementations serialise their own operations and wait for any busy line.
    Callers must ``initialize()`` before ``refresh()`` and ``close()`` when done.
    """

    @abstractmethod
    def initialize(self) -> None:
        """Prepare the panel (or simulator output directory)."""

    @abstractmethod
    def refresh(self, frame: Frame, *, full_refresh: bool) -> None:
        """Present a complete frame, either as a full or partial update."""

    @abstractmethod
    def close(self) -> None:
        """Release panel resources. Must be safe to call more than once."""
