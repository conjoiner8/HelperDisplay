"""Built-in monochrome vector weather icons (no emoji or external assets).

Icons are drawn on the same 1-bit canvas as the dashboard text, using simple
geometric shapes at a fixed 24 x 24 px box.
"""

from __future__ import annotations

from PIL import ImageDraw

ICON_IDS = frozenset(
    {
        "clear",
        "partly-cloudy",
        "cloudy",
        "fog",
        "drizzle",
        "rain",
        "showers",
        "snow",
        "thunderstorm",
        "unknown",
    }
)


def _sun(draw: ImageDraw.ImageDraw, x: int, y: int, size: int) -> None:
    cx = x + size // 2
    cy = y + size // 2
    radius = max(3, size // 6)
    draw.ellipse((cx - radius, cy - radius, cx + radius, cy + radius), outline=0, width=1)
    outer = radius + 3
    for dx, dy in ((0, -1), (0, 1), (-1, 0), (1, 0), (-1, -1), (1, -1), (-1, 1), (1, 1)):
        x0 = cx + int(dx * outer * 0.7)
        y0 = cy + int(dy * outer * 0.7)
        x1 = cx + int(dx * (outer + 2))
        y1 = cy + int(dy * (outer + 2))
        draw.line((x0, y0, x1, y1), fill=0, width=1)


def _cloud(draw: ImageDraw.ImageDraw, x: int, y: int, size: int, *, top: int = 0) -> None:
    left = x + size // 8
    right = x + size - size // 8
    bottom = y + top + size * 3 // 5
    hump = size * 2 // 5
    draw.arc((left + 2, bottom - hump, left + hump + 3, bottom + 2), 90, 270, fill=0, width=1)
    draw.arc((left + hump, bottom - hump - 3, right - 2, bottom + 2), 180, 360, fill=0, width=1)
    draw.line((left + 2, bottom + 1, right - 2, bottom + 1), fill=0, width=1)


def _drops(draw: ImageDraw.ImageDraw, x: int, y: int, size: int, *, count: int = 3) -> None:
    base_y = y + size * 2 // 3
    spacing = max(4, size // (count + 1))
    for index in range(count):
        dx = x + spacing * (index + 1)
        draw.line((dx, base_y, dx - 1, min(y + size - 2, base_y + 5)), fill=0, width=1)


def _snow(draw: ImageDraw.ImageDraw, x: int, y: int, size: int) -> None:
    base_y = y + size * 3 // 4
    for dx in (x + size // 4, x + size // 2, x + size * 3 // 4):
        draw.line((dx - 2, base_y - 2, dx + 2, base_y + 2), fill=0, width=1)
        draw.line((dx - 2, base_y + 2, dx + 2, base_y - 2), fill=0, width=1)


def draw_weather_icon(
    draw: ImageDraw.ImageDraw,
    icon_id: str,
    x: int,
    y: int,
    size: int = 24,
) -> None:
    """Draw one icon id into a ``size`` x ``size`` box at ``(x, y)``."""

    if icon_id == "clear":
        _sun(draw, x, y, size)
    elif icon_id == "partly-cloudy":
        _sun(draw, x, y, size)
        _cloud(draw, x, y, size, top=size // 4)
    elif icon_id == "cloudy":
        _cloud(draw, x, y, size)
    elif icon_id == "fog":
        _cloud(draw, x, y, size, top=-size // 6)
        for offset in (size * 3 // 4, size * 7 // 8):
            draw.line((x + size // 8, y + offset, x + size - size // 8, y + offset), fill=0, width=1)
    elif icon_id == "drizzle":
        _cloud(draw, x, y, size, top=-size // 6)
        _drops(draw, x, y, size, count=2)
    elif icon_id in ("rain", "showers"):
        _cloud(draw, x, y, size, top=-size // 6)
        _drops(draw, x, y, size, count=3)
    elif icon_id == "snow":
        _cloud(draw, x, y, size, top=-size // 6)
        _snow(draw, x, y, size)
    elif icon_id == "thunderstorm":
        _cloud(draw, x, y, size, top=-size // 6)
        cx = x + size // 2
        draw.line(
            (
                cx + 2,
                y + size * 2 // 3,
                cx - 2,
                y + size * 5 // 6,
                cx + 1,
                y + size * 5 // 6,
                cx - 2,
                y + size - 1,
            ),
            fill=0,
            width=1,
        )
    else:
        # Unknown code: a neutral outlined circle rather than raw numbers.
        draw.ellipse((x + 3, y + 3, x + size - 3, y + size - 3), outline=0, width=1)
        draw.line((x + size // 2 - 2, y + size // 2 + 3, x + size // 2 + 2, y + size // 2 + 3), fill=0, width=1)
