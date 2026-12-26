"""Tests for the 1-bit frame contract, placeholder renderer and simulator adapter."""

from __future__ import annotations

import json
from datetime import datetime, timezone

import pytest
from PIL import Image

from helperdisplay.config import config_to_json_bytes, load_default_config, parse_config_json
from helperdisplay.display.base import Frame, PANEL_HEIGHT, PANEL_WIDTH, Zone
from helperdisplay.display.simulator import SimulatorDisplay
from helperdisplay.render.placeholder import (
    PLACEHOLDER_ZONES,
    london_now,
    render_placeholder_frame,
    weekday_key,
)

pytestmark = pytest.mark.simulator

FIXED_UTC = datetime(2026, 12, 26, 14, 32, 5, tzinfo=timezone.utc)


def make_frame(*, mode: str = "1", size: tuple[int, int] = (PANEL_WIDTH, PANEL_HEIGHT), label: str = "test") -> Frame:
    return Frame(image=Image.new(mode, size, 1), zones={"header": Zone(0, 0, 648, 72)}, label=label)


def manifest_lines(output_dir):
    path = output_dir / "manifest.jsonl"
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line]


# ---------------------------------------------------------------------------
# Zones and frames
# ---------------------------------------------------------------------------


def test_zone_reports_geometry_and_requires_aligned_in_bounds_rectangles():
    zone = Zone(8, 16, 648, 480)
    assert (zone.width, zone.height) == (640, 464)
    assert zone.as_dict() == {"x": 8, "y": 16, "width": 640, "height": 464}

    for args in [
        (1, 0, 640, 480),  # not multiple of 8
        (0, 0, 640, 476),  # not multiple of 8
        (0, 0, 656, 480),  # outside panel
        (0, -8, 640, 480),  # above panel
        (8, 8, 8, 16),  # zero width
        (8, 16, 16, 16),  # zero height
    ]:
        with pytest.raises(ValueError):
            Zone(*args)


def test_frame_validation_requires_panel_dimensions_and_one_bit_mode():
    make_frame().validate()
    with pytest.raises(ValueError, match="648x480"):
        make_frame(size=(640, 480)).validate()
    with pytest.raises(ValueError, match="1-bit"):
        make_frame(mode="L").validate()
    with pytest.raises(ValueError, match="1-bit"):
        make_frame(mode="RGB").validate()


# ---------------------------------------------------------------------------
# Placeholder renderer
# ---------------------------------------------------------------------------


def test_placeholder_frame_is_648x480_one_bit_with_fixed_zones():
    first = render_placeholder_frame(load_default_config(), now=FIXED_UTC, revision=3, source="save")
    second = render_placeholder_frame(load_default_config(), now=FIXED_UTC, revision=3, source="save")

    first.validate()
    assert first.image.size == (648, 480)
    assert first.image.mode == "1"
    assert first.label == "phase1-placeholder"
    assert list(first.zones) == ["header", "weather", "trains", "kids", "footer"]
    assert first.zones == PLACEHOLDER_ZONES
    for zone in first.zones.values():
        assert all(value % 8 == 0 for value in (zone.left, zone.top, zone.right, zone.bottom))

    # Deterministic, non-blank, and actually touches black and white pixels.
    assert first.image.tobytes() == second.image.tobytes()
    colors = first.image.getcolors()
    assert colors is not None and {color for _, color in colors} == {0, 1}

    zones_on_disk = {name: zone.as_dict() for name, zone in PLACEHOLDER_ZONES.items()}
    assert zones_on_disk["header"] == {"x": 0, "y": 0, "width": 648, "height": 72}
    assert zones_on_disk["footer"] == {"x": 0, "y": 440, "width": 648, "height": 40}


def test_placeholder_uses_london_local_date_and_today_only():
    # 2026-06-15 is a Monday in London; 23:30 UTC is already Tuesday 00:30 BST.
    assert weekday_key(datetime(2026, 6, 15, 12, 0, tzinfo=timezone.utc)) == "mon"
    assert weekday_key(datetime(2026, 6, 15, 23, 30, tzinfo=timezone.utc)) == "tue"
    assert weekday_key(datetime(2026, 12, 26, 14, 32, tzinfo=timezone.utc)) == "sat"
    assert london_now(datetime(2026, 6, 15, 23, 30, tzinfo=timezone.utc)).hour == 0
    assert london_now(datetime(2026, 6, 15, 23, 30, tzinfo=timezone.utc)).day == 16
    with pytest.raises(ValueError, match="timezone-aware"):
        london_now(datetime(2026, 6, 15, 23, 30))


def test_placeholder_renders_todays_rota_not_other_days():
    monday = datetime(2026, 6, 15, 12, 0, tzinfo=timezone.utc)
    base_dict = json.loads(config_to_json_bytes(load_default_config()))
    base = parse_config_json(json.dumps(base_dict))
    baseline = render_placeholder_frame(base, now=monday).image.tobytes()

    changed_today = json.loads(json.dumps(base_dict))
    changed_today["children"][0]["rota"]["mon"]["uniform"] = "Swimming kit"
    assert render_placeholder_frame(parse_config_json(json.dumps(changed_today)), now=monday).image.tobytes() != baseline

    changed_other_day = json.loads(json.dumps(base_dict))
    changed_other_day["children"][0]["rota"]["tue"]["uniform"] = "Something else"
    assert render_placeholder_frame(parse_config_json(json.dumps(changed_other_day)), now=monday).image.tobytes() == baseline


def test_placeholder_handles_empty_sections_manual_coordinates_and_long_text():
    data = json.loads(config_to_json_bytes(load_default_config()))
    data["children"] = []
    data["trains"]["stations"] = []
    data["weather"]["locations"]["home"] = {"label": "Home", "latitude": 51.362261, "longitude": -0.154094}
    data["weather"]["locations"]["central_london"]["label"] = "Kensington High Street"
    frame = render_placeholder_frame(parse_config_json(json.dumps(data)), now=FIXED_UTC)
    frame.validate()
    assert {color for _, color in frame.image.getcolors()} == {0, 1}


# ---------------------------------------------------------------------------
# Simulator display adapter
# ---------------------------------------------------------------------------


def test_simulator_initialize_and_close_lifecycle(tmp_path):
    display = SimulatorDisplay(tmp_path / "out")
    assert not display.initialized
    with pytest.raises(RuntimeError, match="initialize"):
        display.refresh(make_frame(), full_refresh=True)
    display.initialize()
    assert display.initialized
    outer = tmp_path / "out"
    assert (outer / "frames").is_dir()
    display.close()
    assert not display.initialized
    display.close()  # idempotent
    with pytest.raises(RuntimeError, match="initialize"):
        display.refresh(make_frame(), full_refresh=True)
    # Re-initialising is allowed (bounded panel reinitialise path later).
    display.initialize()
    display.refresh(make_frame(), full_refresh=True)
    assert display.sequence == 1


def test_simulator_writes_latest_frame_history_zones_and_manifest(tmp_path):
    out = tmp_path / "sim"
    display = SimulatorDisplay(out, wall_clock=lambda: FIXED_UTC, performance_counter=iter([1.0, 1.0125, 2.0, 2.025]).__next__)
    display.initialize()

    full_frame = make_frame(label="first")
    partial_frame = make_frame(label="second")
    display.refresh(full_frame, full_refresh=True)
    display.refresh(partial_frame, full_refresh=False)

    assert display.sequence == 2
    assert display.latest_path.read_bytes() == (out / "frames" / "000002-partial.png").read_bytes()
    assert (out / "frames" / "000001-full.png").exists()
    assert (out / "frames" / "000002-partial.png").exists()
    for path in (out / "latest.png", out / "frames" / "000001-full.png", out / "frames" / "000002-partial.png"):
        with Image.open(path) as image:
            assert image.size == (648, 480)
            assert image.mode == "1"

    zones = json.loads((out / "zones.json").read_text(encoding="utf-8"))
    assert zones["sequence"] == 2
    assert zones["label"] == "second"
    assert zones["full_refresh"] is False
    assert zones["zones"] == {"header": {"x": 0, "y": 0, "width": 648, "height": 72}}

    records = manifest_lines(out)
    assert [r["sequence"] for r in records] == [1, 2]
    assert [r["full_refresh"] for r in records] == [True, False]
    assert [r["label"] for r in records] == ["first", "second"]
    assert records[0]["refreshed_at"] == FIXED_UTC.isoformat()
    assert records[0]["frame"] == "frames/000001-full.png"
    assert records[0]["latest"] == "latest.png"
    assert records[0]["duration_ms"] == 12.5
    assert records[1]["duration_ms"] == 25.0
    assert len(records[0]["sha256"]) == 64
    assert records[0]["zones"] == {"header": {"x": 0, "y": 0, "width": 648, "height": 72}}
    assert display.records == records


def test_simulator_rejects_invalid_frames_without_incrementing(tmp_path):
    out = tmp_path / "sim"
    display = SimulatorDisplay(out)
    display.initialize()
    with pytest.raises(ValueError, match="648x480"):
        display.refresh(make_frame(size=(640, 480)), full_refresh=True)
    with pytest.raises(ValueError, match="1-bit"):
        display.refresh(make_frame(mode="L"), full_refresh=True)
    assert display.sequence == 0
    assert display.records == []
    assert not (out / "latest.png").exists()
    assert not (out / "manifest.jsonl").exists()


def test_simulator_continues_frame_numbering_in_existing_output_directory(tmp_path):
    out = tmp_path / "sim"
    first = SimulatorDisplay(out)
    first.initialize()
    first.refresh(make_frame(label="one"), full_refresh=True)
    first.refresh(make_frame(label="two"), full_refresh=False)
    first.close()

    second = SimulatorDisplay(out)
    second.initialize()
    second.refresh(make_frame(label="three"), full_refresh=True)

    assert [p.name for p in sorted((out / "frames").iterdir())] == [
        "000001-full.png",
        "000002-partial.png",
        "000003-full.png",
    ]
    records = manifest_lines(out)
    assert [r["sequence"] for r in records] == [1, 2, 3]
    assert [r["label"] for r in records] == ["one", "two", "three"]
    assert second.records[0]["sequence"] == 3


def test_simulator_returns_copies_of_records(tmp_path):
    display = SimulatorDisplay(tmp_path / "sim")
    display.initialize()
    display.refresh(make_frame(), full_refresh=True)
    records = display.records
    records[0]["label"] = "mutated"
    records.append({"bogus": True})
    assert len(display.records) == 1
    assert display.records[0]["label"] == "test"
