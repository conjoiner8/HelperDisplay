"""Golden-image and layout tests for the Phase 3A normal dashboard.

The normal fixture uses the project's sanitiser-approved Open-Meteo and Darwin
responses, the approved default config, a fixed London clock and a fixed LAN
URL, so the resulting 648 x 480 1-bit PNG is byte-for-byte deterministic.
"""

from __future__ import annotations

import json
import os
from datetime import datetime, timezone
from pathlib import Path

import pytest
from PIL import Image

from helperdisplay.config import config_to_json_bytes, load_default_config, parse_config_json
from helperdisplay.display.base import PANEL_HEIGHT, PANEL_WIDTH
from helperdisplay.providers.trains_darwin import parse_station_board
from helperdisplay.providers.weather_openmeteo import parse_weather_response
from helperdisplay.render import layout
from helperdisplay.render.dashboard import FRAME_LABEL, render_dashboard_frame
from helperdisplay.state import Coordinates, State, StationDepartures

FIXTURES_DIR = Path(__file__).resolve().parents[1] / "fixtures"
GOLDEN_PATH = Path(__file__).resolve().parent / "dashboard_normal.png"
FIXED_UTC = datetime(2026, 12, 26, 14, 32, 5, tzinfo=timezone.utc)
FIXED_FETCHED = datetime(2026, 12, 26, 14, 30, 0, tzinfo=timezone.utc)
WEB_ADDRESS = "http://192.168.1.42:8080"


def load_json_fixture(name: str):
    return json.loads((FIXTURES_DIR / name).read_text(encoding="utf-8"))


def normal_state() -> State:
    """Build the normal, fresh normalised state from recorded fixtures."""

    config = load_default_config()
    home = parse_weather_response(
        load_json_fixture("openmeteo_home.json"),
        location_id="home",
        label=config.weather.locations.home.label,
        coordinates=Coordinates(51.362261, -0.154094),
        fetched_at=FIXED_FETCHED,
    )
    central = parse_weather_response(
        load_json_fixture("openmeteo_central.json"),
        location_id="central_london",
        label=config.weather.locations.central_london.label,
        coordinates=Coordinates(51.504676, -0.085980),
        fetched_at=FIXED_FETCHED,
    )
    trains: dict[str, StationDepartures] = {}
    for station in config.trains.stations:
        fixture = "ldbws_wlt_board.json" if station.crs == "WLT" else "ldbws_csh_board.json"
        parsed = parse_station_board(
            load_json_fixture(fixture),
            hubs=config.trains.central_london_crs,
            max_departures=station.max_departures,
        )
        trains[station.crs] = StationDepartures(
            station_crs=station.crs,
            station_label=station.label,
            fetched_at=FIXED_FETCHED,
            generated_at=parsed.generated_at,
            departures=parsed.departures,
            central_london_crs=tuple(config.trains.central_london_crs),
            max_departures=station.max_departures,
            raw_service_count=parsed.raw_service_count,
            board_is_truncated=parsed.board_is_truncated,
        )
    return State(weather={"home": home, "central_london": central}, trains=trains)


def normal_frame():
    return render_dashboard_frame(
        load_default_config(),
        now=FIXED_UTC,
        state=normal_state(),
        web_address=WEB_ADDRESS,
    )


def test_normal_dashboard_matches_golden_png():
    frame = normal_frame()
    frame.validate()
    assert frame.image.size == (PANEL_WIDTH, PANEL_HEIGHT)
    assert frame.image.mode == "1"
    assert frame.label == FRAME_LABEL
    assert frame.zones == layout.ZONES
    assert frame.warnings == ()
    assert {color for _, color in frame.image.getcolors()} == {0, 1}

    if os.environ.get("HELPERDISPLAY_WRITE_GOLDEN") == "1":
        frame.image.save(GOLDEN_PATH, format="PNG")
        pytest.skip(f"wrote golden image to {GOLDEN_PATH}")

    assert GOLDEN_PATH.exists(), "generate with HELPERDISPLAY_WRITE_GOLDEN=1 pytest"
    with Image.open(GOLDEN_PATH) as golden:
        assert golden.size == (PANEL_WIDTH, PANEL_HEIGHT)
        assert golden.mode == "1"
        # Both images are 1-bit packed bitmaps; compare the packed bytes so
        # Pillow's PNG reader using 255 (rather than 1) for white is irrelevant.
        assert frame.image.tobytes() == golden.tobytes()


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


def test_dashboard_warns_when_content_does_not_fit():
    data = json.loads(config_to_json_bytes(load_default_config()))
    data["children"][0]["rota"]["sat"]["uniform"] = "PE kit plus trainers and a very long extra note"
    data["children"][0]["rota"]["sat"]["after"] = ["Football", "Swimming", "Drama club"]
    frame = render_dashboard_frame(
        parse_config_json(json.dumps(data)),
        now=FIXED_UTC,
        state=normal_state(),
        web_address=WEB_ADDRESS,
    )
    frame.validate()
    assert any("kids.child-1" in warning for warning in frame.warnings)
