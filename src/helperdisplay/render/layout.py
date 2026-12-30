"""Fixed 648 x 480 dashboard zones and geometry.

Zone boundaries are multiples of 8 px so refresh counters, pixel diffing and
any later windowed partial refresh stay deterministic. The layout is sized
specifically for two weather blocks, up to two stations sharing four total
departure lines, and two children with a dedicated Uniform / Pack column.
"""

from __future__ import annotations

from collections.abc import Sequence
from datetime import datetime
from zoneinfo import ZoneInfo

from ..display.base import PANEL_WIDTH, Zone
from ..limits import MAX_DEPARTURES_PER_STATION, WEEKDAYS

LONDON = ZoneInfo("Europe/London")

ZONES: dict[str, Zone] = {
    "header": Zone(0, 0, 648, 72),
    "weather": Zone(0, 72, 648, 160),
    "trains": Zone(0, 160, 648, 320),
    "kids": Zone(0, 320, 648, 440),
    "footer": Zone(0, 440, 648, 480),
}

MARGIN = 16
CONTENT_RIGHT = 632

# Header.
HEADER_DATE_Y = 10
HEADER_SUBTITLE_Y = 44
HEADER_TIME_Y = 8

# Weather: two equal columns split down the middle.
WEATHER_SPLIT_X = 320
WEATHER_LABEL_Y = 80
WEATHER_MAIN_Y = 100
WEATHER_DETAIL_Y = 134
WEATHER_ICON_SIZE = 24
WEATHER_LABEL_MAX_WIDTH = WEATHER_SPLIT_X - MARGIN  # narrower of the two columns

# Trains: header + station blocks sharing four departure lines in total.
TRAINS_HEADER_Y = 168
TRAIN_FIRST_HEADING_Y = 188
TRAIN_ROW_SPACING = 20
TRAIN_BLOCK_GAP = 6
TRAIN_DIVIDER_OFFSET = 4
# Default 2 + 2 geometry (kept as constants for compatibility/tests).
STATION_HEADING_YS = (188, 254)
DEPARTURE_ROW_YS = ((208, 228), (274, 294))
TRAIN_TIME_X = MARGIN
TRAIN_DEST_X = 72
TRAIN_PLATFORM_RIGHT = 508
TRAIN_STATUS_RIGHT = CONTENT_RIGHT
TRAIN_DEST_MAX_WIDTH = TRAIN_PLATFORM_RIGHT - TRAIN_DEST_X - 12
TRAIN_PLATFORM_MAX_WIDTH = 80
TRAIN_STATUS_MAX_WIDTH = CONTENT_RIGHT - 516
TRAIN_HEADING_MAX_WIDTH = CONTENT_RIGHT - MARGIN

# Kids today: name, uniform/pack, before school, after school.
KIDS_HEADER_Y = 328
KIDS_COLUMN_Y = 348
KIDS_ROW_YS = (376, 416)
KIDS_DIVIDER_YS = (368, 408)
KIDS_COLUMNS: tuple[tuple[str, int, int], ...] = (
    ("child", MARGIN, 144),
    ("uniform", 152, 320),
    ("before", 328, 480),
    ("after", 488, CONTENT_RIGHT),
)
KIDS_COLUMN_TITLES: dict[str, str] = {
    "uniform": "UNIFORM / PACK",
    "before": "BEFORE SCHOOL",
    "after": "AFTER SCHOOL",
}

# Footer.
FOOTER_URL_Y = 448
FOOTER_ATTRIBUTION_Y = 466
FOOTER_ATTRIBUTION = "Weather Open-Meteo · Rail National Rail"


def london_now(now: datetime) -> datetime:
    if now.tzinfo is None or now.utcoffset() is None:
        raise ValueError("now must be timezone-aware")
    return now.astimezone(LONDON)


def weekday_key(now: datetime) -> str:
    """Return the config rota key (mon..sun) for a Europe/London instant."""

    return WEEKDAYS[london_now(now).weekday()]


def column_width(column: str) -> int:
    for name, left, right in KIDS_COLUMNS:
        if name == column:
            return right - left
    raise KeyError(column)


def column_x(column: str) -> int:
    for name, left, _ in KIDS_COLUMNS:
        if name == column:
            return left
    raise KeyError(column)


def weather_column_bounds(location_id: str) -> tuple[int, int]:
    """Return ``(left, right)`` for one of the two weather columns."""

    if location_id == "home":
        return MARGIN, WEATHER_SPLIT_X
    if location_id == "central_london":
        return WEATHER_SPLIT_X + MARGIN, CONTENT_RIGHT
    raise KeyError(location_id)


def train_station_layout(
    departure_counts: Sequence[int],
) -> tuple[tuple[int, tuple[int, ...], int | None], ...]:
    """Return ``(heading_y, row_ys, divider_y)`` for up to two enabled stations.

    Each block gets one heading plus its configured departure lines (1–4 per
    station, with the config validator enforcing that the enabled total is at
    most four so everything fits inside the trains zone). The default 2 + 2
    counts reproduce ``STATION_HEADING_YS``/``DEPARTURE_ROW_YS`` exactly.
    """

    blocks: list[tuple[int, tuple[int, ...], int | None]] = []
    heading_y = TRAIN_FIRST_HEADING_Y
    for index, raw_count in enumerate(departure_counts[:2]):
        count = max(1, min(int(raw_count), MAX_DEPARTURES_PER_STATION))
        row_ys = tuple(
            heading_y + TRAIN_ROW_SPACING * (line + 1) for line in range(count)
        )
        divider_y = heading_y - TRAIN_DIVIDER_OFFSET if index > 0 else None
        blocks.append((heading_y, row_ys, divider_y))
        heading_y += TRAIN_ROW_SPACING * (1 + count) + TRAIN_BLOCK_GAP
    return tuple(blocks)


def total_width() -> int:
    return PANEL_WIDTH
