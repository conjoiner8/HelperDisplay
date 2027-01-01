"""Tests for state.json snapshots, atomic persistence and freshness rules."""

from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone

import pytest

import helperdisplay.state as state_module
from helperdisplay.state import (
    CallingPoint,
    Coordinates,
    GeocodeEntry,
    StateError,
    StateStore,
    StationDepartures,
    TrainDeparture,
    WeatherSnapshot,
    age_of,
    is_trains_fresh,
    is_weather_fresh,
    parse_state_data,
    state_to_dict,
    state_to_json_bytes,
    weather_refresh_due,
)

FIXED = datetime(2026, 12, 26, 14, 30, 0, tzinfo=timezone.utc)


def make_store(tmp_path) -> StateStore:
    store = StateStore(tmp_path / "state.json")
    store.load()
    return store


def geocode(latitude: float = 51.362261, longitude: float = -0.154094) -> GeocodeEntry:
    return GeocodeEntry(
        latitude=latitude,
        longitude=longitude,
        source="postcodes.io",
        resolved_at=FIXED,
    )


def weather(location_id: str = "home", fetched_at: datetime = FIXED) -> WeatherSnapshot:
    return WeatherSnapshot(
        location_id=location_id,
        fetched_at=fetched_at,
        current_temp_c=8.4,
        weather_code=3,
        high_c=11.2,
        low_c=4.1,
        rain_probability_pct=40,
        resolved_label="Home",
        coordinates=Coordinates(51.362261, -0.154094),
    )


def departure(**overrides) -> TrainDeparture:
    values = dict(
        scheduled_departure="14:36",
        expected_departure_or_status="On time",
        destination_name="London Victoria",
        destination_crs="VIC",
        platform="2",
        is_cancelled=False,
        calling_points=(
            CallingPoint(
                location_name="London Victoria",
                crs="VIC",
                scheduled_time="15:00",
                estimated_time="15:00",
            ),
        ),
        matched_hubs=("VIC",),
        via_hub=None,
        via_hub_name=None,
        operator="Southern",
        service_id="WLT143600",
    )
    values.update(overrides)
    return TrainDeparture(**values)


def board(**overrides) -> StationDepartures:
    values = dict(
        station_crs="WLT",
        station_label="Wallington",
        fetched_at=FIXED,
        generated_at=FIXED - timedelta(seconds=15),
        departures=(departure(),),
        central_london_crs=("VIC", "LBG"),
        max_departures=2,
        raw_service_count=3,
        board_is_truncated=False,
    )
    values.update(overrides)
    return StationDepartures(**values)


# ---------------------------------------------------------------------------
# Dataclass validation and display helpers
# ---------------------------------------------------------------------------


def test_coordinates_validate_range_and_close_to():
    assert Coordinates(51.0, -0.1).as_dict() == {"latitude": 51.0, "longitude": -0.1}
    assert Coordinates(51.0, -0.1).close_to(Coordinates(51.000001, -0.100001))
    assert not Coordinates(51.0, -0.1).close_to(Coordinates(51.01, -0.1))
    with pytest.raises(ValueError):
        Coordinates(91.0, 0.0)
    with pytest.raises(ValueError):
        Coordinates(0.0, -181.0)
    with pytest.raises(ValueError):
        Coordinates(float("nan"), 0.0)


def test_snapshot_validation_rejects_bad_values():
    with pytest.raises(ValueError):
        weather(fetched_at=datetime(2026, 12, 26, 14, 30, 0))
    with pytest.raises(ValueError):
        WeatherSnapshot(
            location_id="home",
            fetched_at=FIXED,
            current_temp_c=1.0,
            weather_code=0,
            high_c=2.0,
            low_c=0.0,
            rain_probability_pct=101,
            resolved_label="Home",
            coordinates=Coordinates(51.0, 0.0),
        )
    with pytest.raises(ValueError):
        board(station_crs="TOO-LONG")
    with pytest.raises(ValueError):
        board(max_departures=0)
    with pytest.raises(ValueError):
        board(departures=("not a departure",))


def test_geocode_entry_requires_aware_time_and_source():
    with pytest.raises(ValueError):
        GeocodeEntry(51.0, -0.1, "postcodes.io", datetime(2026, 12, 26, 14, 30))
    with pytest.raises(ValueError):
        GeocodeEntry(51.0, -0.1, "", FIXED)


def test_departure_display_helpers_and_platform_normalisation():
    on_time = departure()
    assert on_time.status_text == "On time"
    assert on_time.platform_text == "Plat 2"
    assert on_time.destination_display == "London Victoria"

    assert departure(platform=None).platform_text == "Plat TBC"
    assert departure(platform="  ").platform is None
    assert departure(platform="TBC").platform is None
    assert departure(platform="tbc").platform is None
    assert departure(platform=" 7 ").platform == "7"

    cancelled = departure(
        is_cancelled=True,
        expected_departure_or_status="Cancelled",
        via_hub="STP",
        via_hub_name="St Pancras",
        destination_name="St Albans City",
        destination_crs="SAC",
    )
    assert cancelled.status_text == "Cancelled"
    assert cancelled.destination_display == "St Albans City (via St Pancras)"

    hub_destination = departure(via_hub=None, destination_name="London Bridge", destination_crs="LBG")
    assert hub_destination.destination_display == "London Bridge"


# ---------------------------------------------------------------------------
# Serialisation and parsing
# ---------------------------------------------------------------------------


def test_state_roundtrip_preserves_all_sections():
    state = state_module.empty_state()
    state = state.with_geocode("SM6 XXX", geocode())
    state = state.with_geocode("SE1 9SP", geocode(51.504676, -0.08598))
    state = state.with_weather(weather("home"))
    state = state.with_weather(
        WeatherSnapshot(
            location_id="central_london",
            fetched_at=FIXED,
            current_temp_c=10.1,
            weather_code=61,
            high_c=12.3,
            low_c=7.1,
            rain_probability_pct=60,
            resolved_label="Central London",
            coordinates=Coordinates(51.504676, -0.08598),
        )
    )
    state = state.with_station(board())

    raw = state_to_json_bytes(state)
    decoded = json.loads(raw.decode("utf-8"))
    assert decoded["schema_version"] == 1
    assert set(decoded) == {"schema_version", "geocoding", "weather", "trains"}
    assert decoded["geocoding"]["SM6 XXX"]["source"] == "postcodes.io"
    assert decoded["geocoding"]["SM6 XXX"]["resolved_at"] == "2026-12-26T14:30:00Z"

    parsed, issues = parse_state_data(decoded)
    assert issues == ()
    assert parsed == state
    assert parsed.geocoding["SE1 9SP"].coordinates.close_to(Coordinates(51.504676, -0.08598))
    assert parsed.weather["home"].rain_probability_pct == 40
    assert parsed.trains["WLT"].departures[0].destination_display == "London Victoria"


def test_state_serialisation_is_deterministic_and_has_no_extra_fields():
    state = state_module.empty_state().with_geocode("SE1 9SP", geocode()).with_geocode(
        "SM6 XXX", geocode()
    )
    first = state_to_json_bytes(state)
    second = state_to_json_bytes(state)
    assert first == second
    data = json.loads(first)
    assert list(data["geocoding"]) == ["SE1 9SP", "SM6 XXX"]
    assert set(data["geocoding"]["SM6 XXX"]) == {"latitude", "longitude", "source", "resolved_at"}


def test_parse_toleration_of_invalid_entries():
    raw = {
        "schema_version": 1,
        "geocoding": {
            "SM6 XXX": geocode().as_dict(),
            "BROKEN": {"latitude": "not a number"},
        },
        "weather": {
            "home": weather().as_dict(),
            "central_london": {"location_id": "central_london"},
            "wrong-key": weather("home").as_dict(),
        },
        "trains": {
            "WLT": board().as_dict(),
            "CSH": {"station_crs": "WLT"},
        },
    }
    parsed, issues = parse_state_data(raw)
    assert set(parsed.geocoding) == {"SM6 XXX"}
    assert set(parsed.weather) == {"home"}
    assert set(parsed.trains) == {"WLT"}
    assert len(issues) == 4
    assert any("BROKEN" in issue for issue in issues)
    assert any("central_london" in issue for issue in issues)


@pytest.mark.parametrize(
    "raw",
    [
        None,
        [],
        "state",
        {"schema_version": 2, "geocoding": {}, "weather": {}, "trains": {}},
        {"schema_version": True},
    ],
)
def test_parse_rejects_wrong_root_or_schema(raw):
    parsed, issues = parse_state_data(raw)
    assert parsed == state_module.empty_state()
    assert issues


def test_parse_ignores_non_mapping_sections_but_keeps_valid_ones():
    raw = {
        "schema_version": 1,
        "geocoding": ["nope"],
        "weather": None,
        "trains": {"WLT": board().as_dict()},
    }
    parsed, issues = parse_state_data(raw)
    assert parsed.geocoding == {}
    assert parsed.weather == {}
    assert set(parsed.trains) == {"WLT"}
    assert any(issue.startswith("geocoding:") for issue in issues)
    assert not any(issue.startswith("weather:") for issue in issues)


# ---------------------------------------------------------------------------
# Freshness and scheduling helpers
# ---------------------------------------------------------------------------


def test_weather_freshness_keeps_last_good_for_three_hours():
    snapshot = weather()
    assert is_weather_fresh(snapshot, FIXED) is True
    assert is_weather_fresh(snapshot, FIXED + timedelta(hours=3)) is True
    assert is_weather_fresh(snapshot, FIXED + timedelta(hours=3, seconds=1)) is False
    assert age_of(snapshot.fetched_at, FIXED + timedelta(seconds=5)) == timedelta(seconds=5)
    # Small clock steps backwards never make a snapshot look fresher than new.
    assert age_of(snapshot.fetched_at, FIXED - timedelta(minutes=1)) == timedelta(0)


def test_train_freshness_keeps_last_good_for_three_minutes():
    snapshot = board()
    assert is_trains_fresh(snapshot, FIXED) is True
    assert is_trains_fresh(snapshot, FIXED + timedelta(minutes=3)) is True
    assert is_trains_fresh(snapshot, FIXED + timedelta(minutes=3, seconds=1)) is False


def test_weather_refresh_due_uses_configured_interval():
    snapshot = weather()
    assert weather_refresh_due(None, FIXED, 30) is True
    assert weather_refresh_due(snapshot, FIXED + timedelta(minutes=29, seconds=59), 30) is False
    assert weather_refresh_due(snapshot, FIXED + timedelta(minutes=30), 30) is True


# ---------------------------------------------------------------------------
# StateStore persistence
# ---------------------------------------------------------------------------


def test_store_load_missing_file_is_empty_and_does_not_create_file(tmp_path):
    path = tmp_path / "nested" / "state.json"
    store = StateStore(path)
    assert store.loaded is False
    loaded = store.load()
    assert loaded == state_module.empty_state()
    assert store.loaded is True
    assert store.issues == ()
    assert not path.exists()


def test_store_roundtrip_across_instances(tmp_path):
    path = tmp_path / "state.json"
    store = make_store(tmp_path)
    store.put_geocode("sm6 xxx", geocode())
    store.put_weather(weather())
    store.put_station(board())

    data = json.loads(path.read_text(encoding="utf-8"))
    assert data["schema_version"] == 1
    assert "SM6 XXX" in data["geocoding"]

    reopened = StateStore(path)
    reopened.load()
    assert reopened.issues == ()
    assert reopened.state.geocoding["SM6 XXX"].latitude == pytest.approx(51.362261)
    assert reopened.state.weather["home"].weather_code == 3
    assert reopened.state.trains["WLT"].station_label == "Wallington"
    assert reopened.state.trains["WLT"].departures[0].platform == "2"


def test_store_put_returns_state_and_only_writes_when_changed(tmp_path):
    path = tmp_path / "state.json"
    store = make_store(tmp_path)
    first = store.put_geocode("SM6 XXX", geocode())
    mtime = path.stat().st_mtime_ns
    second = store.put_geocode("SM6 XXX", geocode())
    assert first == second
    assert path.stat().st_mtime_ns == mtime
    assert store.state == first


def test_store_leaves_no_temp_files_after_atomic_write(tmp_path):
    path = tmp_path / "state.json"
    store = make_store(tmp_path)
    store.put_weather(weather())
    names = sorted(item.name for item in path.parent.iterdir())
    assert names == ["state.json"]


def test_store_failed_write_keeps_previous_state_and_cleans_temp(tmp_path, monkeypatch):
    path = tmp_path / "state.json"
    store = make_store(tmp_path)
    store.put_weather(weather())
    before_bytes = path.read_bytes()
    before_state = store.state

    def failing_replace(src, dst):
        raise OSError("simulated disk failure")

    monkeypatch.setattr(state_module.os, "replace", failing_replace)
    with pytest.raises(StateError):
        store.put_weather(weather("central_london"))

    assert store.state == before_state
    assert path.read_bytes() == before_bytes
    assert sorted(item.name for item in path.parent.iterdir()) == ["state.json"]


def test_store_tolerates_corrupt_json_and_recovers_on_next_write(tmp_path):
    path = tmp_path / "state.json"
    path.write_text("{not valid json", encoding="utf-8")
    store = make_store(tmp_path)
    assert store.state == state_module.empty_state()
    assert store.issues and "not valid UTF-8 JSON" in store.issues[0]
    # The corrupt file is left untouched for inspection until new data arrives.
    assert path.read_text(encoding="utf-8") == "{not valid json"

    store.put_weather(weather())
    assert store.issues == ()
    assert json.loads(path.read_text(encoding="utf-8"))["weather"]["home"]["location_id"] == "home"


def test_store_accepts_partial_file_and_keeps_good_entries(tmp_path):
    path = tmp_path / "state.json"
    raw = {
        "schema_version": 1,
        "geocoding": {"SM6 XXX": geocode().as_dict()},
        "weather": {"home": {"bad": True}},
        "trains": {"WLT": board().as_dict()},
    }
    path.write_text(json.dumps(raw), encoding="utf-8")
    store = make_store(tmp_path)
    assert set(store.state.geocoding) == {"SM6 XXX"}
    assert store.state.weather == {}
    assert set(store.state.trains) == {"WLT"}
    assert len(store.issues) == 1


def test_store_rejects_unsupported_schema_version_and_starts_empty(tmp_path):
    path = tmp_path / "state.json"
    path.write_text(json.dumps({"schema_version": 99}), encoding="utf-8")
    store = make_store(tmp_path)
    assert store.state == state_module.empty_state()
    assert any("schema_version" in issue for issue in store.issues)


def test_store_requires_load_before_use(tmp_path):
    store = StateStore(tmp_path / "state.json")
    with pytest.raises(RuntimeError):
        _ = store.state
    with pytest.raises(RuntimeError):
        store.put_weather(weather())
