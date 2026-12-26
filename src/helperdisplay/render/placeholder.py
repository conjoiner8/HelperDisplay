"""Phase 1 placeholder frame for simulator mode.

This is deliberately **not** the dashboard layout. It renders a 1-bit
648 x 480 diagnostic frame that proves the config -> renderer -> simulator
path works before the real renderer (Phase 3) exists. Phase 3 replaces this
module with the approved dashboard renderer.
"""

from __future__ import annotations

from datetime import datetime
from zoneinfo import ZoneInfo

from PIL import Image, ImageDraw, ImageFont

from ..config import Config
from ..limits import WEEKDAYS
from ..display.base import Frame, PANEL_HEIGHT, PANEL_WIDTH, Zone

LONDON = ZoneInfo("Europe/London")

# Fixed zone rectangles, all multiples of 8 px and non-overlapping.
PLACEHOLDER_ZONES: dict[str, Zone] = {
    "header": Zone(0, 0, 648, 72),
    "weather": Zone(0, 72, 648, 160),
    "trains": Zone(0, 160, 648, 296),
    "kids": Zone(0, 296, 648, 440),
    "footer": Zone(0, 440, 648, 480),
}

_TEXT_MARGIN_LEFT = 16
_LINE_SPACING = 6


def _load_font(size: int) -> ImageFont.ImageFont | ImageFont.FreeTypeFont:
    try:
        return ImageFont.load_default(size=size)
    except TypeError:  # pragma: no cover - very old Pillow
        return ImageFont.load_default()


def _text_width(draw: ImageDraw.ImageDraw, text: str, font: ImageFont.ImageFont) -> float:
    try:
        return draw.textlength(text, font=font)
    except AttributeError:  # pragma: no cover - very old Pillow
        return draw.textbbox((0, 0), text, font=font)[2]


def _fit_text(draw: ImageDraw.ImageDraw, text: str, font: ImageFont.ImageFont, max_width: float) -> str:
    if _text_width(draw, text, font) <= max_width:
        return text
    ellipsis = "..."
    trimmed = text
    while trimmed and _text_width(draw, trimmed + ellipsis, font) > max_width:
        trimmed = trimmed[:-1]
    return (trimmed.rstrip() + ellipsis) if trimmed.strip() else ellipsis


def london_now(now: datetime) -> datetime:
    if now.tzinfo is None:
        raise ValueError("now must be timezone-aware")
    return now.astimezone(LONDON)


def weekday_key(now: datetime) -> str:
    """Return the config rota key (mon..sun) for a Europe/London instant."""

    return WEEKDAYS[london_now(now).weekday()]


def _weather_line(label: str, location: object) -> str:
    postcode = getattr(location, "postcode", None)
    if postcode is not None:
        detail = f"postcode {postcode}"
    else:
        detail = f"{getattr(location, 'latitude')}, {getattr(location, 'longitude')}"
    return f"{label}: {detail}"


def render_placeholder_frame(
    config: Config,
    *,
    now: datetime,
    revision: int = 0,
    source: str = "boot",
) -> Frame:
    """Render a diagnostic 648 x 480 1-bit frame showing current config state."""

    local_now = london_now(now)
    image = Image.new("1", (PANEL_WIDTH, PANEL_HEIGHT), 1)
    draw = ImageDraw.Draw(image)

    font_title = _load_font(22)
    font_section = _load_font(17)
    font_body = _load_font(15)
    font_small = _load_font(13)

    def draw_fitted(y: int, text: str, font: ImageFont.ImageFont, *, x: int = _TEXT_MARGIN_LEFT) -> None:
        draw.text((x, y), _fit_text(draw, text, font, PANEL_WIDTH - x - _TEXT_MARGIN_LEFT), font=font, fill=0)

    # Zone outline separators (all lines sit on zone boundaries).
    for name, zone in PLACEHOLDER_ZONES.items():
        if zone.top > 0:
            draw.line((zone.left, zone.top, zone.right - 1, zone.top), fill=0, width=1)

    # Header.
    header = PLACEHOLDER_ZONES["header"]
    draw_fitted(header.top + 8, "HelperDisplay simulator - Phase 1 placeholder", font_title)
    date_text = local_now.strftime("%A %d %B %Y")
    time_text = local_now.strftime("%H:%M")
    draw_fitted(header.top + 38, f"{date_text}   {time_text}   Europe/London", font_small)

    # Weather config summary.
    weather_zone = PLACEHOLDER_ZONES["weather"]
    y = weather_zone.top + 8
    draw_fitted(y, f"WEATHER (refresh every {config.weather.refresh_minutes} min)", font_section)
    y += 24
    draw_fitted(y, _weather_line(config.weather.locations.home.label, config.weather.locations.home), font_body)
    y += 20
    draw_fitted(
        y,
        _weather_line(config.weather.locations.central_london.label, config.weather.locations.central_london),
        font_body,
    )

    # Stations and hub filter.
    trains_zone = PLACEHOLDER_ZONES["trains"]
    y = trains_zone.top + 8
    hubs = ", ".join(config.trains.central_london_crs)
    draw_fitted(y, f"CENTRAL LONDON HUBS: {hubs}", font_section)
    y += 26
    if not config.trains.stations:
        draw_fitted(y, "No stations configured", font_body)
    else:
        for station in config.trains.stations:
            state = "enabled" if station.enabled else "disabled"
            draw_fitted(
                y,
                f"{station.label} ({station.crs}) - {station.max_departures} departures - {state}",
                font_body,
            )
            y += 21

    # Today's children summary using the same rota fields as the real dashboard.
    kids_zone = PLACEHOLDER_ZONES["kids"]
    key = weekday_key(local_now)
    day_name = local_now.strftime("%A")
    y = kids_zone.top + 8
    draw_fitted(y, f"KIDS TODAY ({day_name})", font_section)
    y += 25
    if not config.children:
        draw_fitted(y, "No children configured", font_body)
    else:
        for child in config.children:
            entry = getattr(child.rota, key)
            uniform = entry.uniform if entry.uniform else "-"
            before = ", ".join(entry.before) if entry.before else "-"
            after = ", ".join(entry.after) if entry.after else "-"
            draw_fitted(y, f"{child.name}  |  Uniform/Pack: {uniform}", font_body)
            y += 19
            draw_fitted(y, f"Before: {before}   |   After: {after}", font_small)
            y += 22

    # Footer.
    footer = PLACEHOLDER_ZONES["footer"]
    footer_text = (
        f"Placeholder renderer (not final layout) - config rev {revision} via {source} - "
        f"{PANEL_WIDTH}x{PANEL_HEIGHT}"
    )
    draw_fitted(footer.top + 6, footer_text, font_small)

    return Frame(image=image, zones=dict(PLACEHOLDER_ZONES), label="phase1-placeholder")
