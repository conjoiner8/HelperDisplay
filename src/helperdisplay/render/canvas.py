"""1-bit canvas, bundled open-licence fonts and deterministic text fitting.

All drawing goes through :class:`Canvas` so that text measurement, overflow
warnings and font selection are identical for e-ink frames and web previews.
"""

from __future__ import annotations

from functools import lru_cache
from importlib import resources
from typing import Mapping

from PIL import Image, ImageDraw, ImageFont

from ..display.base import Frame, PANEL_HEIGHT, PANEL_WIDTH, Zone

ELLIPSIS = "..."


@lru_cache(maxsize=None)
def get_font(size: int, *, bold: bool = False, mono: bool = False) -> ImageFont.FreeTypeFont:
    """Load one of the bundled DejaVu fonts at a fixed pixel size.

    DejaVu Sans Mono is used for departure times and the clock so numerals are
    tabular (fixed width) and do not jitter between minute updates.
    """

    stem = "DejaVuSansMono" if mono else "DejaVuSans"
    if bold:
        stem += "-Bold"
    path = resources.files("helperdisplay.render").joinpath("fonts", f"{stem}.ttf")
    return ImageFont.truetype(str(path), size=size)


class Canvas:
    """A 648 x 480 mode ``1`` image with layout-warning collection."""

    def __init__(self) -> None:
        self.image = Image.new("1", (PANEL_WIDTH, PANEL_HEIGHT), 1)
        self.draw = ImageDraw.Draw(self.image)
        self.warnings: list[str] = []

    def text_width(self, text: str, font: ImageFont.ImageFont) -> float:
        return self.draw.textlength(text, font=font)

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

        if self.text_width(text, font) <= max_width:
            return text
        trimmed = text
        while trimmed and self.text_width(trimmed + ELLIPSIS, font) > max_width:
            trimmed = trimmed[:-1]
        result = (trimmed.rstrip() + ELLIPSIS) if trimmed.strip() else ELLIPSIS
        if warning:
            self.warn(f"{warning}: text did not fit ({text!r})")
        return result

    def wrap_lines(
        self,
        text: str,
        font: ImageFont.ImageFont,
        max_width: float,
    ) -> list[str]:
        """Wrap on spaces, breaking over-long words only when necessary."""

        lines: list[str] = []
        current = ""
        for word in text.split():
            candidate = f"{current} {word}" if current else word
            if self.text_width(candidate, font) <= max_width:
                current = candidate
                continue
            if current:
                lines.append(current)
                current = ""
            if self.text_width(word, font) <= max_width:
                current = word
                continue
            # A single word wider than the column: break it by character.
            piece = ""
            for char in word:
                if piece and self.text_width(piece + char, font) > max_width:
                    lines.append(piece)
                    piece = char
                else:
                    piece += char
            current = piece
        if current:
            lines.append(current)
        return lines or [""]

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
            self.draw.text((right - self.text_width(text, font), y), text, font=font, fill=0, anchor="lt")

    def line(self, x0: int, y0: int, x1: int, y1: int, *, width: int = 1) -> None:
        self.draw.line((x0, y0, x1, y1), fill=0, width=width)

    def finish(self, zones: Mapping[str, Zone], *, label: str) -> Frame:
        return Frame(
            image=self.image,
            zones=dict(zones),
            label=label,
            warnings=tuple(self.warnings),
        )
