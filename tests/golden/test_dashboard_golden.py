"""Golden-image and layout tests for the Phase 3 dashboard.

Every case uses the approved fixtures (or deterministic constructions from
them), a fixed London clock and fixed layout constants, so the 648 x 480 1-bit
PNGs are byte-for-byte reproducible. All accepted configs must render with zero
fit warnings; overflow warnings are exercised defensively as well.
"""

from __future__ import annotations

import json
import os
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from helperdisplay import limits
from helperdisplay.config import config_to_json_bytes, load_default_config, parse_config_json
from helperdisplay.display.base import PANEL_HEIGHT, PANEL_WIDTH
from helperdisplay.providers.trains_darwin import parse_station_board
from helperdisplay.providers.weather_openmeteo import parse_weather_response
from helperdisplay.render import fit, layout
from helperdisplay.render.dashboard import (
    FRAME_LABEL,
    SHUTDOWN_LABEL,
    render_dashboard_frame,
    render_shutdown_frame,
)
from helperdisplay.render.weather_icons import ICON_IDS
from helperdisplay.state import Coordinates, State, StationDepartures, WeatherSnapshot

FIXTURES_DIR = Path(__file__).resolve().parents[1] / "fixtures"
GOLDEN_DIR = Path(__file__).resolve().parent
FIXED_UTC = datetime(2026, 12, 26, 14, 32, 5, tzinfo=timezone.utc)
FIXED_FETCHED = datetime(2026, 12, 26, 14, 30, 0, tzinfo=timezone.utc)
WEB_ADDRESS = "http://192.168.1.42:8080"


def load_json_fixture(name: str):
    return json.loads((FIXTURES_DIR / name).read_text(encoding="utf-8"))


def weather_snapshot(location_id: str, label: str, fixture: str, *, fetched_at: datetime):
    coordinates = Coordinates(51.362261, -0.154094) if location_id == "home" else Coordinates(51.504676, -0.085980)
    return parse_weather_response(
        load_json_fixture(fixture),
        location_id=location_id,
        label=label,
        coordinates=coordinates,
        fetched_at=fetched_at,
    )


def station_snapshot(config, crs: str, *, fetched_at: datetime):
    fixture = "ldbws_wlt_board.json" if crs == "WLT" else "ldbws_csh_board.json"
    station = next(item for item in config.trains.stations if item.crs == crs)
    parsed = parse_station_board(
        load_json_fixture(fixture),
        hubs=config.trains.central_london_crs,
        max_departures=station.max_departures,
    )
    return StationDepartures(
        station_crs=station.crs,
        station_label=station.label,
        fetched_at=fetched_at,
        generated_at=parsed.generated_at,
        departures=parsed.departures,
        central_london_crs=tuple(config.trains.central_london_crs),
        max_departures=station.max_departures,
        raw_service_count=parsed.raw_service_count,
        board_is_truncated=parsed.board_is_truncated,
    )


def normal_state() -> State:
    """Build the normal, fresh normalised state from recorded fixtures."""

    config = load_default_config()
    return State(
        weather={
            "home": weather_snapshot("home", config.weather.locations.home.label,
                                     "openmeteo_home.json", fetched_at=FIXED_FETCHED),
            "central_london": weather_snapshot(
                "central_london", config.weather.locations.central_london.label,
                "openmeteo_central.json", fetched_at=FIXED_FETCHED,
            ),
        },
        trains={
            crs: station_snapshot(config, crs, fetched_at=FIXED_FETCHED)
            for crs in ("WLT", "CSH")
        },
    )


def normal_frame():
    return render_dashboard_frame(
        load_default_config(),
        now=FIXED_UTC,
        state=normal_state(),
        web_address=WEB_ADDRESS,
    )


def stale_offline_frame():
    """Aged last-good weather, stale trains, no Wi-Fi address."""

    config = load_default_config()
    state = State(
        weather={
            "home": weather_snapshot("home", config.weather.locations.home.label,
                                     "openmeteo_home.json", fetched_at=FIXED_UTC - timedelta(hours=2)),
            "central_london": weather_snapshot(
                "central_london", config.weather.locations.central_london.label,
                "openmeteo_central.json", fetched_at=FIXED_UTC - timedelta(hours=4),
            ),
        },
        trains={
            "WLT": station_snapshot(config, "WLT", fetched_at=FIXED_UTC - timedelta(minutes=4)),
            "CSH": station_snapshot(config, "CSH", fetched_at=FIXED_UTC),
        },
    )
    status = {
        "weather": {
            "home": {"status": "fresh", "fresh": True, "updated_time": "12:32"},
            "central_london": {"status": "unavailable", "fresh": False, "updated_time": "10:32"},
        },
        "trains": {
            "configured": True,
            "stations": {
                "WLT": {
                    "status": "unavailable",
                    "fresh": False,
                    "last_success_at": "2026-12-26T14:28:00Z",
                },
                "CSH": {"status": "live", "fresh": True},
            },
        },
    }
    return render_dashboard_frame(config, now=FIXED_UTC, state=state, status=status)


def unresolved_clock_frame():
    """One unresolved location, unconfigured trains, unsynced clock, empty rota."""

    data = json.loads(config_to_json_bytes(load_default_config()))
    data["children"][0]["rota"]["sat"] = {"uniform": "", "before": [], "after": []}
    data["children"][1]["rota"]["sat"] = {"uniform": "", "before": [], "after": []}
    config = parse_config_json(json.dumps(data))
    status = {
        "weather": {
            "home": {
                "status": "unresolved",
                "fresh": False,
                "resolution": {"status": "unresolved"},
            },
            "central_london": {"status": "fresh", "fresh": True},
        },
        "trains": {
            "configured": False,
            "stations": {
                "WLT": {"status": "not_configured", "fresh": False},
                "CSH": {"status": "not_configured", "fresh": False},
            },
        },
    }
    return render_dashboard_frame(
        config,
        now=FIXED_UTC,
        state=normal_state(),
        status=status,
        web_address=WEB_ADDRESS,
        clock_synced=False,
        trains_configured=False,
    )


def empty_sections_frame():
    """Zero enabled stations, zero children, no data and no LAN address."""

    data = json.loads(config_to_json_bytes(load_default_config()))
    for station in data["trains"]["stations"]:
        station["enabled"] = False
    data["children"] = []
    return render_dashboard_frame(parse_config_json(json.dumps(data)), now=FIXED_UTC)


def test_train_layout_shares_four_departure_lines_between_stations():
    blocks = layout.train_station_layout([2, 2])
    assert tuple(block[0] for block in blocks) == layout.STATION_HEADING_YS
    assert tuple(block[1] for block in blocks) == layout.DEPARTURE_ROW_YS
    assert blocks[1][2] == layout.STATION_HEADING_YS[1] - 4

    zone = layout.ZONES["trains"]
    for counts in ([4], [3, 1], [1, 3], [1, 1]):
        blocks = layout.train_station_layout(counts)
        previous_last_row = None
        for index, (heading_y, row_ys, divider_y) in enumerate(blocks):
            assert zone.top < heading_y < zone.bottom
            assert len(row_ys) == counts[index]
            assert all(zone.top < row_y < zone.bottom for row_y in row_ys)
            assert max(row_ys) + 18 <= zone.bottom
            if previous_last_row is not None:
                assert heading_y > previous_last_row + 10
                assert divider_y == heading_y - 4
            if divider_y is not None:
                assert zone.top < divider_y < zone.bottom
            previous_last_row = max(row_ys)


def test_single_station_four_departures_and_split_three_one_render_without_warnings():
    normal = normal_state()
    single_data = json.loads(config_to_json_bytes(load_default_config()))
    single_data["trains"]["stations"] = [
        {"crs": "WLT", "label": "Wallington", "max_departures": 4, "enabled": True},
        {"crs": "CSH", "label": "Carshalton", "max_departures": 2, "enabled": False},
    ]
    single_config = parse_config_json(json.dumps(single_data))
    single_state = State(
        weather=normal.weather,
        trains={"WLT": station_snapshot(single_config, "WLT", fetched_at=FIXED_FETCHED)},
    )
    single_frame = render_dashboard_frame(
        single_config, now=FIXED_UTC, state=single_state, web_address=WEB_ADDRESS
    )
    assert_frame_contract(single_frame)
    assert len(single_state.trains["WLT"].departures) == 4

    split_data = json.loads(config_to_json_bytes(load_default_config()))
    split_data["trains"]["stations"][0]["max_departures"] = 3
    split_data["trains"]["stations"][1]["max_departures"] = 1
    split_config = parse_config_json(json.dumps(split_data))
    split_state = State(
        weather=normal.weather,
        trains={
            "WLT": station_snapshot(split_config, "WLT", fetched_at=FIXED_FETCHED),
            "CSH": station_snapshot(split_config, "CSH", fetched_at=FIXED_FETCHED),
        },
    )
    split_frame = render_dashboard_frame(
        split_config, now=FIXED_UTC, state=split_state, web_address=WEB_ADDRESS
    )
    assert_frame_contract(split_frame)
    assert len(split_state.trains["WLT"].departures) == 3
    assert len(split_state.trains["CSH"].departures) == 1
    assert single_frame.image.tobytes() != split_frame.image.tobytes()


def assert_frame_contract(frame, *, label: str = FRAME_LABEL):
    frame.validate()
    assert frame.image.size == (PANEL_WIDTH, PANEL_HEIGHT)
    assert frame.image.mode == "1"
    assert frame.label == label
    assert frame.zones == layout.ZONES
    assert frame.warnings == ()
    assert {color for _, color in frame.image.getcolors()} == {0, 1}


def compare_to_golden(frame, name: str):
    path = GOLDEN_DIR / name
    assert_frame_contract(frame, label=SHUTDOWN_LABEL if name == "dashboard_shutdown.png" else FRAME_LABEL)
    if os.environ.get("HELPERDISPLAY_WRITE_GOLDEN") == "1":
        frame.image.save(path, format="PNG")
        pytest.skip(f"wrote golden image to {path}")
    assert path.exists(), "generate with HELPERDISPLAY_WRITE_GOLDEN=1 pytest"
    with open(path, "rb") as handle:
        # 1-bit PNGs are compared as packed bitmaps: Pillow's PNG reader uses
        # 255 (rather than 1) for white, which differs from Canvas's raw bytes.
        expected = handle.read()
    from io import BytesIO
    from PIL import Image

    with Image.open(BytesIO(expected)) as golden:
        assert golden.size == (PANEL_WIDTH, PANEL_HEIGHT)
        assert golden.mode == "1"
        assert frame.image.tobytes() == golden.tobytes()


def test_normal_dashboard_matches_golden_png():
    compare_to_golden(normal_frame(), "dashboard_normal.png")


def test_stale_offline_dashboard_matches_golden_png():
    compare_to_golden(stale_offline_frame(), "dashboard_stale_offline.png")


def test_unresolved_location_and_unsynced_clock_match_golden_png():
    compare_to_golden(unresolved_clock_frame(), "dashboard_unresolved_clock.png")


def test_empty_sections_match_golden_png():
    compare_to_golden(empty_sections_frame(), "dashboard_empty_sections.png")


def test_shutdown_frame_matches_golden_png():
    compare_to_golden(
        render_shutdown_frame(now=FIXED_UTC, web_address=WEB_ADDRESS),
        "dashboard_shutdown.png",
    )


def test_dashboard_is_deterministic_and_reflects_todays_rota():
    first = normal_frame()
    second = normal_frame()
    assert first.image.tobytes() == second.image.tobytes()

    base_dict = json.loads(config_to_json_bytes(load_default_config()))
    base = normal_frame().image.tobytes()

    changed_today = json.loads(json.dumps(base_dict))
    changed_today["children"][0]["rota"]["sat"]["uniform"] = "Swimming kit"
    assert render_dashboard_frame(
        parse_config_json(json.dumps(changed_today)),
        now=FIXED_UTC,
        state=normal_state(),
        web_address=WEB_ADDRESS,
    ).image.tobytes() != base

    changed_other_day = json.loads(json.dumps(base_dict))
    changed_other_day["children"][0]["rota"]["mon"]["uniform"] = "Something else"
    assert render_dashboard_frame(
        parse_config_json(json.dumps(changed_other_day)),
        now=FIXED_UTC,
        state=normal_state(),
        web_address=WEB_ADDRESS,
    ).image.tobytes() == base


def test_every_weekday_and_weather_icon_fits_without_warnings():
    """Every allowed day, worst-case content and every built-in icon fits cleanly."""

    data = json.loads(config_to_json_bytes(load_default_config()))
    data["weather"]["locations"]["central_london"]["label"] = "Kensington High Street"
    data["children"][0]["name"] = "Alexandra"
    data["children"][0]["rota"]["sat"]["uniform"] = "PE kit + trainers and boots"
    data["children"][0]["rota"]["sat"]["before"] = ["Breakfast club", "Piano"]
    data["children"][0]["rota"]["sat"]["after"] = ["Football", "Swimming"]
    config = parse_config_json(json.dumps(data))
    state = normal_state()
    for day in range(7):
        now = FIXED_UTC + timedelta(days=day)
        for code in range(100):
            weather = dict(state.weather)
            weather["home"] = WeatherSnapshot.from_dict({
                **weather["home"].as_dict(),
                "weather_code": code,
                "fetched_at": now.isoformat().replace("+00:00", "Z"),
            })
            frame = render_dashboard_frame(
                config, now=now, state=State(weather=weather, trains=state.trains),
                web_address=WEB_ADDRESS,
            )
            assert_frame_contract(frame)

    assert len(ICON_IDS) == 10
    from PIL import Image, ImageDraw

    for icon_id in ICON_IDS:
        image = Image.new("1", (32, 32), 1)
        draw = ImageDraw.Draw(image)
        from helperdisplay.render.weather_icons import draw_weather_icon

        draw_weather_icon(draw, icon_id, 4, 4)
        assert 0 in {color for _, color in image.getcolors()}, f"icon {icon_id!r} drew no ink"


def test_maximal_valid_rota_content_fits_without_warnings(monkeypatch):
    """Worst-case glyphs within finalised char limits still fit two lines."""

    data = json.loads(config_to_json_bytes(load_default_config()))
    data["children"][0]["name"] = "W" * limits.MAX_CHILD_NAME_CHARS
    data["children"][0]["rota"]["sat"]["uniform"] = "W" * limits.MAX_UNIFORM_CHARS
    data["children"][0]["rota"]["sat"]["before"] = [f"Before {i}" for i in range(limits.MAX_ACTIVITIES_PER_SLOT)]
    data["children"][0]["rota"]["sat"]["after"] = ["Football", "Swimming"]
    config = parse_config_json(json.dumps(data))
    assert_frame_contract(render_dashboard_frame(config, now=FIXED_UTC, state=normal_state(),
                                                 web_address=WEB_ADDRESS))

    # Defensive truncation warning when the layout is deliberately tightened.
    monkeypatch.setattr(limits, "KIDS_MAX_LINES", 1)
    frame = render_dashboard_frame(config, now=FIXED_UTC, state=normal_state(),
                                   web_address=WEB_ADDRESS)
    assert any("kids.child-1.uniform" in warning for warning in frame.warnings)
    assert fit.fitted_kids_cell("W" * limits.MAX_UNIFORM_CHARS, "uniform")[1]
