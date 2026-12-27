"""1-bit canvas with deterministic, measured text drawing and warning collection.

All drawing goes through :class:`Canvas` so that text measurement, overflow
warnings and font selection are identical for e-ink frames and web previews.
"""

from __future__ import annotations

from collections.abc import Mapping

from PIL import Image, ImageDraw, ImageFont

from ..display.base import Frame, PANEL_HEIGHT, PANEL_WIDTH, Zone
from .fit import ELLIPSIS, fit_text, get_font, text_width, wrap_lines

__all__ = ["Canvas", "ELLIPSIS", "get_font", "text_width", "wrap_lines"]


class Canvas:
    """A 648 x 480 mode ``1`` image with layout-warning collection."""

    def __init__(self) -> None:
        self.image = Image.new("1", (PANEL_WIDTH, PANEL_HEIGHT), 1)
        self.draw = ImageDraw.Draw(self.image)
        self.warnings: list[str] = []

    def text_width(self, text: str, font: ImageFont.ImageFont) -> float:
        return text_width(text, font)

    def warn(self, message: str) -> None:
        self.warnings.append(message)

    def fit(
        self,
        text: str,
        font: ImageFont.ImageFont,
        max_width: float,
        *,
        warning: str | None = None,
    ) -> str:
        """Return ``text`` or a tested ellipsis-truncated version that fits."""

        fitted, truncated = fit_text(text, font, max_width)
        if truncated and warning:
            self.warn(f"{warning}: text did not fit ({text!r})")
        return fitted

    def wrap_lines(
        self,
        text: str,
        font: ImageFont.ImageFont,
        max_width: float,
    ) -> list[str]:
        return wrap_lines(text, font, max_width)

    def text(
        self,
        x: float,
        y: float,
        text: str,
        font: ImageFont.ImageFont,
        *,
        max_width: float | None = None,
        warning: str | None = None,
    ) -> None:
        if max_width is not None:
            text = self.fit(text, font, max_width, warning=warning)
        if text:
            self.draw.text((x, y), text, font=font, fill=0, anchor="lt")

    def right_text(
        self,
        right: float,
        y: float,
        text: str,
        font: ImageFont.ImageFont,
        *,
        max_width: float | None = None,
        warning: str | None = None,
    ) -> None:
        if max_width is not None:
            text = self.fit(text, font, max_width, warning=warning)
        if text:
            self.draw.text((right - text_width(text, font), y), text, font=font, fill=0, anchor="lt")

    def line(self, x0: int, y0: int, x1: int, y1: int, *, width: int = 1) -> None:
        self.draw.line((x0, y0, x1, y1), fill=0, width=width)

    def finish(self, zones: Mapping[str, Zone], *, label: str) -> Frame:
        return Frame(
            image=self.image,
            zones=dict(zones),
            label=label,
            warnings=tuple(self.warnings),
        )
