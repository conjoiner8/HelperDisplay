"""Pure 648 x 480 dashboard renderer.

This is the single renderer used for both the e-ink panel and the web preview:
it takes an immutable config, normalised data snapshots, the current time and
fixed layout constants, and returns a 1-bit :class:`Frame` with its zones and
any fit warnings. It never touches the network, filesystem or display hardware.

Normal, stale/offline, unresolved-location, unsynced-clock and empty-section
states are all rendered from the same fixed zones; ``render_shutdown_frame``
provides the safe-to-power-off frame.
"""

from __future__ import annotations

from collections.abc import Mapping
from datetime import datetime
from typing import Any

from .. import limits
from ..config import Config, StationConfig
from ..display.base import Frame, PANEL_HEIGHT, PANEL_WIDTH
from ..providers.weather_codes import describe_weather_code
from ..state import State, StationDepartures, WeatherSnapshot, is_trains_fresh, is_weather_fresh
from . import fit, layout
from .canvas import Canvas
from .weather_icons import draw_weather_icon

FRAME_LABEL = "dashboard"
SHUTDOWN_LABEL = "shutdown"
WEATHER_LOCATION_IDS = ("home", "central_london")
WEATHER_UNAVAILABLE = "Weather unavailable"
WEATHER_UNRESOLVED = "Location unresolved"
TRAINS_UNAVAILABLE = "Live train data unavailable"
NO_CHILDREN = "No children configured"


def _london_hhmm(value: datetime) -> str:
    return layout.london_now(value).strftime("%H:%M")


def _timestamp_hhmm(value: Any) -> str | None:
    """Accept either an ``HH:MM`` display label or an ISO-8601 timestamp."""

    if not isinstance(value, str) or not value:
        return None
    if (
        len(value) == 5
        and value[2] == ":"
        and value[:2].isdigit()
        and value[3:].isdigit()
    ):
        return value
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    if parsed.tzinfo is None or parsed.utcoffset() is None:
        return None
    return _london_hhmm(parsed)


def _section_status(status: Mapping[str, Any] | None, *path: str) -> Mapping[str, Any]:
    node: Any = status
    for key in path:
        if not isinstance(node, Mapping):
            return {}
        node = node.get(key)
    return node if isinstance(node, Mapping) else {}


def _draw_header(canvas: Canvas, now: datetime, *, clock_synced: bool) -> None:
    local = layout.london_now(now)
    time_text = local.strftime("%H:%M") if clock_synced else "--:--"
    subtitle = "Today · Europe/London" if clock_synced else "Waiting for network time"
    font_date = fit.get_font(22, bold=True)
    font_time = fit.get_font(42, bold=True, mono=True)
    font_sub = fit.get_font(11)

    canvas.text(layout.MARGIN, layout.HEADER_DATE_Y, local.strftime("%A %d %B"), font_date)
    canvas.text(layout.MARGIN, layout.HEADER_SUBTITLE_Y, subtitle, font_sub)
    canvas.right_text(layout.CONTENT_RIGHT, layout.HEADER_TIME_Y, time_text, font_time)


def _draw_zone_dividers(canvas: Canvas) -> None:
    for name in ("weather", "trains", "kids", "footer"):
        zone = layout.ZONES[name]
        canvas.line(0, zone.top, zone.right - 1, zone.top)
    canvas.line(
        layout.WEATHER_SPLIT_X,
        layout.ZONES["weather"].top,
        layout.WEATHER_SPLIT_X,
        layout.ZONES["weather"].bottom - 1,
    )


def _draw_weather_block(
    canvas: Canvas,
    location_id: str,
    label: str,
    snapshot: WeatherSnapshot | None,
    *,
    fresh: bool,
    unresolved: bool,
    updated_time: str | None,
) -> None:
    left, right = layout.weather_column_bounds(location_id)
    width = right - left
    font_label = fit.get_font(13, bold=True)
    font_temp = fit.get_font(28, bold=True)
    font_condition = fit.get_font(15)
    font_detail = fit.get_font(13)
    font_small = fit.get_font(11)

    canvas.text(
        left, layout.WEATHER_LABEL_Y, label.upper(), font_label,
        max_width=width, warning=f"weather.{location_id}.label",
    )

    if unresolved:
        canvas.text(
            left, layout.WEATHER_MAIN_Y, WEATHER_UNRESOLVED, font_detail,
            max_width=width, warning=f"weather.{location_id}.unresolved",
        )
        return

    if snapshot is None or not fresh:
        message = WEATHER_UNAVAILABLE
        if updated_time:
            message = f"{WEATHER_UNAVAILABLE} · last updated {updated_time}"
        canvas.text(
            left, layout.WEATHER_MAIN_Y, message, font_detail,
            max_width=width, warning=f"weather.{location_id}.unavailable",
        )
        return

    condition = describe_weather_code(snapshot.weather_code)
    temp_text = f"{snapshot.current_temp_c:.0f}°"
    rain = f"Rain {snapshot.rain_probability_pct}%" if snapshot.rain_probability_pct is not None else "Rain --"
    detail = f"H {snapshot.high_c:.0f}°  L {snapshot.low_c:.0f}°  {rain}"
    updated = f"Updated {updated_time}" if updated_time else ""

    canvas.text(left, layout.WEATHER_MAIN_Y, temp_text, font_temp)
    icon_x = left + int(canvas.text_width(temp_text, font_temp)) + 8
    draw_weather_icon(canvas.draw, condition.icon, icon_x, layout.WEATHER_MAIN_Y + 2, layout.WEATHER_ICON_SIZE)
    condition_x = icon_x + layout.WEATHER_ICON_SIZE + 8
    condition_width = right - condition_x - 4
    canvas.text(
        condition_x,
        layout.WEATHER_MAIN_Y + 6,
        condition.text,
        font_condition,
        max_width=max(0, condition_width),
        warning=f"weather.{location_id}.condition",
    )
    canvas.text(
        left, layout.WEATHER_DETAIL_Y, detail, font_detail,
        max_width=width, warning=f"weather.{location_id}.detail",
    )
    if updated:
        canvas.right_text(right, layout.WEATHER_DETAIL_Y + 2, updated, font_small)


def _draw_weather(
    canvas: Canvas,
    config: Config,
    state: State | None,
    status: Mapping[str, Any] | None,
    *,
    now: datetime,
) -> None:
    for location_id in WEATHER_LOCATION_IDS:
        location = getattr(config.weather.locations, location_id)
        snapshot = state.weather.get(location_id) if state is not None else None
        section = _section_status(status, "weather", location_id)
        resolution = _section_status(section, "resolution")
        unresolved = (
            resolution.get("status") == "unresolved"
            or section.get("status") == "unresolved"
        )
        fresh = bool(
            section.get("fresh", snapshot is not None and is_weather_fresh(snapshot, now))
        )
        updated_time = _timestamp_hhmm(section.get("updated_time"))
        if updated_time is None and snapshot is not None:
            updated_time = _london_hhmm(snapshot.fetched_at)
        _draw_weather_block(
            canvas, location_id, location.label, snapshot,
            fresh=fresh, unresolved=unresolved, updated_time=updated_time,
        )


def _draw_departure_row(
    canvas: Canvas,
    y: int,
    time_text: str,
    destination: str,
    platform: str,
    status_text: str,
    *,
    warning_prefix: str,
) -> None:
    font_time = fit.get_font(14, bold=True, mono=True)
    font_row = fit.get_font(14)
    canvas.text(layout.TRAIN_TIME_X, y, time_text, font_time)
    canvas.text(
        layout.TRAIN_DEST_X, y, destination, font_row,
        max_width=layout.TRAIN_DEST_MAX_WIDTH,
        warning=f"{warning_prefix}.destination",
    )
    canvas.right_text(
        layout.TRAIN_PLATFORM_RIGHT, y, platform, font_row,
        max_width=layout.TRAIN_PLATFORM_MAX_WIDTH,
        warning=f"{warning_prefix}.platform",
    )
    canvas.right_text(
        layout.TRAIN_STATUS_RIGHT, y, status_text, font_row,
        max_width=layout.TRAIN_STATUS_MAX_WIDTH,
        warning=f"{warning_prefix}.status",
    )


def _draw_trains(
    canvas: Canvas,
    config: Config,
    state: State | None,
    status: Mapping[str, Any] | None,
    *,
    now: datetime,
    trains_configured: bool,
) -> None:
    font_header = fit.get_font(14, bold=True)
    font_small = fit.get_font(11)
    font_body = fit.get_font(13)

    enabled = [station for station in config.trains.stations if station.enabled]
    blocks: list[tuple[StationConfig, StationDepartures | None, Mapping[str, Any]]] = []
    updated_times: list[str] = []
    for station in enabled:
        section = _section_status(status, "trains", "stations", station.crs)
        snapshot = state.trains.get(station.crs) if state is not None else None
        fresh = bool(
            trains_configured
            and section.get("fresh", snapshot is not None and is_trains_fresh(snapshot, now))
        )
        blocks.append((station, snapshot if fresh else None, section))
        if fresh and snapshot is not None:
            updated_times.append(_london_hhmm(snapshot.fetched_at))
    updated = max(updated_times) if updated_times else ""

    canvas.text(layout.MARGIN, layout.TRAINS_HEADER_Y, "TRAINS", font_header)
    if updated:
        canvas.right_text(
            layout.CONTENT_RIGHT, layout.TRAINS_HEADER_Y + 2,
            f"updated {updated}", font_small,
        )

    if not enabled:
        canvas.text(layout.MARGIN, layout.TRAIN_FIRST_HEADING_Y, "Not configured", font_body)
        return

    station_layout = layout.train_station_layout(
        [station.max_departures for station, _snapshot, _section in blocks]
    )
    for (station, snapshot, section), (heading_y, row_ys, divider_y) in zip(
        blocks[:2], station_layout
    ):
        canvas.text(
            layout.MARGIN, heading_y, station.label.upper(), font_header,
            max_width=layout.TRAIN_HEADING_MAX_WIDTH,
            warning=f"trains.{station.crs}.label",
        )
        if divider_y is not None:
            canvas.line(layout.MARGIN, divider_y, layout.CONTENT_RIGHT, divider_y)

        if snapshot is None:
            message = TRAINS_UNAVAILABLE
            last_updated = _timestamp_hhmm(section.get("last_success_at"))
            if last_updated:
                message = f"{TRAINS_UNAVAILABLE} · last updated {last_updated}"
            canvas.text(
                layout.MARGIN, row_ys[0], message, font_body,
                max_width=layout.TRAIN_HEADING_MAX_WIDTH,
                warning=f"trains.{station.crs}.unavailable",
            )
            continue

        departures = snapshot.departures[: station.max_departures]
        if not departures:
            canvas.text(layout.MARGIN, row_ys[0], "No departures", font_body)
            continue
        for row_y, departure in zip(row_ys, departures):
            _draw_departure_row(
                canvas,
                row_y,
                departure.scheduled_departure,
                departure.destination_display,
                departure.platform_text,
                departure.status_text,
                warning_prefix=f"trains.{station.crs}.{departure.scheduled_departure}",
            )


def _draw_kids_cell(
    canvas: Canvas,
    left: int,
    y: int,
    text: str,
    column: str,
    *,
    warning: str,
) -> None:
    lines, truncated = fit.fitted_kids_cell(text, column)
    font = fit.kids_cell_font(column)
    for index, line in enumerate(lines):
        canvas.text(left, y + index * limits.KIDS_LINE_HEIGHT, line, font)
    if truncated:
        canvas.warn(f"{warning}: text did not fit ({text!r})")


def _draw_kids(canvas: Canvas, config: Config, now: datetime) -> None:
    zone = layout.ZONES["kids"]
    font_header = fit.get_font(14, bold=True)
    font_col = fit.get_font(11, bold=True)
    font_body = fit.get_font(13)

    canvas.text(layout.MARGIN, layout.KIDS_HEADER_Y, "KIDS TODAY", font_header)
    for column, title in layout.KIDS_COLUMN_TITLES.items():
        canvas.text(layout.column_x(column), layout.KIDS_COLUMN_Y, title, font_col)

    for divider_y in layout.KIDS_DIVIDER_YS:
        canvas.line(layout.MARGIN, divider_y, layout.CONTENT_RIGHT, divider_y)
    for column, left, _ in layout.KIDS_COLUMNS:
        if column != "child":
            canvas.line(left - 4, layout.KIDS_DIVIDER_YS[0], left - 4, zone.bottom - 1)

    if not config.children:
        canvas.text(layout.MARGIN, layout.KIDS_ROW_YS[0], NO_CHILDREN, font_body)
        return

    key = layout.weekday_key(now)
    for index, child in enumerate(config.children[:2]):
        y = layout.KIDS_ROW_YS[index]
        entry = getattr(child.rota, key)
        uniform = entry.uniform or "-"
        before = ", ".join(entry.before) if entry.before else "-"
        after = ", ".join(entry.after) if entry.after else "-"
        values = {"child": child.name, "uniform": uniform, "before": before, "after": after}
        for column, left, _ in layout.KIDS_COLUMNS:
            _draw_kids_cell(
                canvas, left, y, values[column], column,
                warning=f"kids.{child.id}.{column}",
            )


def _draw_footer(canvas: Canvas, *, web_address: str | None) -> None:
    font_url = fit.get_font(13, bold=True)
    font_attr = fit.get_font(11)
    footer_url = web_address or "Wi-Fi not connected"
    canvas.text(
        layout.MARGIN, layout.FOOTER_URL_Y, footer_url, font_url,
        max_width=layout.CONTENT_RIGHT - layout.MARGIN,
        warning="footer.url",
    )
    canvas.text(layout.MARGIN, layout.FOOTER_ATTRIBUTION_Y, layout.FOOTER_ATTRIBUTION, font_attr)


def render_dashboard_frame(
    config: Config,
    *,
    now: datetime,
    state: State | None = None,
    status: Mapping[str, Any] | None = None,
    web_address: str | None = None,
    clock_synced: bool = True,
    trains_configured: bool = True,
) -> Frame:
    """Render the approved dashboard for ``now`` in ``Europe/London``.

    ``state`` holds last-good normalised weather/train snapshots; ``status`` is
    the optional ``DataService.status(config)`` health summary, which supplies
    freshness, resolution and last-update labels. Missing, stale or unresolved
    sections degrade to explicit messages rather than showing misleading data.
    """

    canvas = Canvas()
    _draw_header(canvas, now, clock_synced=clock_synced)
    _draw_zone_dividers(canvas)
    _draw_weather(canvas, config, state, status, now=now)
    _draw_trains(canvas, config, state, status, now=now, trains_configured=trains_configured)
    _draw_kids(canvas, config, now)
    _draw_footer(canvas, web_address=web_address)
    return canvas.finish(layout.ZONES, label=FRAME_LABEL)


def render_shutdown_frame(*, now: datetime, web_address: str | None = None) -> Frame:
    """Render a static, centred safe-to-power-off frame on the fixed zones."""

    canvas = Canvas()
    _draw_header(canvas, now, clock_synced=True)
    for name in ("weather", "footer"):
        zone = layout.ZONES[name]
        canvas.line(0, zone.top, zone.right - 1, zone.top)

    font_title = fit.get_font(26, bold=True)
    font_body = fit.get_font(14)
    title = "SHUTTING DOWN"
    subtitle = "Safe to unplug shortly"
    canvas.text(
        (PANEL_WIDTH - fit.text_width(title, font_title)) / 2, 216, title, font_title,
    )
    canvas.text(
        (PANEL_WIDTH - fit.text_width(subtitle, font_body)) / 2, 256, subtitle, font_body,
    )
    _draw_footer(canvas, web_address=web_address)
    return canvas.finish(layout.ZONES, label=SHUTDOWN_LABEL)
