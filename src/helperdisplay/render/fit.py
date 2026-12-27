"""Pixel-measured fit rules shared by config validation and the dashboard renderer.

A config is accepted only when its worst-case rendered text fits the fixed
648 x 480 layout without truncation. Both the schema (via ``config.py``) and
the renderer use these functions, so a valid draft in the web preview cannot
silently overflow the panel.
"""

from __future__ import annotations

from functools import lru_cache

from PIL import Image, ImageDraw, ImageFont

from .. import limits
from . import layout

ELLIPSIS = "..."
_MEASURE_DRAW = ImageDraw.Draw(Image.new("1", (1, 1)))


@lru_cache(maxsize=None)
def get_font(size: int, *, bold: bool = False, mono: bool = False) -> ImageFont.FreeTypeFont:
    """Load one of the bundled DejaVu fonts at a fixed pixel size.

    DejaVu Sans Mono is used for departure times and the clock so numerals are
    tabular (fixed width) and do not jitter between minute updates.
    """

    stem = "DejaVuSansMono" if mono else "DejaVuSans"
    if bold:
        stem += "-Bold"
    from importlib import resources

    path = resources.files("helperdisplay.render").joinpath("fonts", f"{stem}.ttf")
    return ImageFont.truetype(str(path), size=size)


def text_width(text: str, font: ImageFont.ImageFont) -> float:
    return _MEASURE_DRAW.textlength(text, font=font)


def wrap_lines(text: str, font: ImageFont.ImageFont, max_width: float) -> list[str]:
    """Wrap on spaces, breaking over-long words only when necessary."""

    lines: list[str] = []
    current = ""
    for word in text.split():
        candidate = f"{current} {word}" if current else word
        if text_width(candidate, font) <= max_width:
            current = candidate
            continue
        if current:
            lines.append(current)
            current = ""
        if text_width(word, font) <= max_width:
            current = word
            continue
        # A single word wider than the column: break it by character.
        piece = ""
        for char in word:
            if piece and text_width(piece + char, font) > max_width:
                lines.append(piece)
                piece = char
            else:
                piece += char
        current = piece
    if current:
        lines.append(current)
    return lines or [""]


def fit_text(text: str, font: ImageFont.ImageFont, max_width: float) -> tuple[str, bool]:
    """Return ``(fitted_text, truncated)`` using a tested ellipsis."""

    if text_width(text, font) <= max_width:
        return text, False
    trimmed = text
    while trimmed and text_width(trimmed + ELLIPSIS, font) > max_width:
        trimmed = trimmed[:-1]
    return ((trimmed.rstrip() + ELLIPSIS) if trimmed.strip() else ELLIPSIS), True


def label_fits(text: str, font: ImageFont.ImageFont, max_width: float) -> bool:
    return text_width(text, font) <= max_width


def kids_cell_font(column: str) -> ImageFont.FreeTypeFont:
    return get_font(13, bold=(column == "child"))


def kids_cell_max_width(column: str) -> int:
    for name, left, right in layout.KIDS_COLUMNS:
        if name == column:
            return right - left - limits.KIDS_CELL_PADDING
    raise KeyError(column)


def wrap_kids_cell(text: str, column: str) -> list[str]:
    return wrap_lines(text, kids_cell_font(column), kids_cell_max_width(column))


def kids_cell_fits(text: str, column: str) -> bool:
    return len(wrap_kids_cell(text, column)) <= limits.KIDS_MAX_LINES


def fitted_kids_cell(text: str, column: str) -> tuple[list[str], bool]:
    """Return ``(lines, truncated)`` limited to ``KIDS_MAX_LINES``."""

    lines = wrap_kids_cell(text, column)
    if len(lines) <= limits.KIDS_MAX_LINES:
        return lines, False
    kept = lines[: limits.KIDS_MAX_LINES]
    font = kids_cell_font(column)
    max_width = kids_cell_max_width(column)
    last, truncated = fit_text(kept[-1], font, max_width)
    kept[-1] = last
    return kept, True
