"""Schema validation tests for the approved config.json contract."""

from __future__ import annotations

import pytest
from pydantic import ValidationError

from helperdisplay import limits
from helperdisplay.config import (
    ConfigIssue,
    ConfigValidationError,
    config_to_dict,
    config_to_json_bytes,
    load_default_config,
    normalize_uk_postcode,
    parse_config_json,
    validate_config_data,
)

from conftest import clone, issue_paths, issue_types, schema_issues


# ---------------------------------------------------------------------------
# Defaults and serialisation
# ---------------------------------------------------------------------------


def test_bundled_defaults_match_approved_values(default_config):
    config = default_config
    assert config.schema_version == 1
    assert config.weather.refresh_minutes == 30
    assert config.weather.locations.home.label == "Home"
    assert config.weather.locations.home.postcode == "SM6 0BB"
    assert config.weather.locations.home.mode == "postcode"
    assert config.weather.locations.central_london.label == "Central London"
    assert config.weather.locations.central_london.postcode == "SE1 9SP"
    assert list(config.trains.central_london_crs) == ["VIC", "LBG", "BFR", "CTK", "ZFD", "STP"]
    stations = [(s.crs, s.label, s.max_departures, s.enabled) for s in config.trains.stations]
    assert stations == [("WLT", "Wallington", 2, True), ("CSH", "Carshalton", 2, True)]
    assert [child.id for child in config.children] == ["child-1", "child-2"]
    assert [child.name for child in config.children] == ["Child 1", "Child 2"]
    assert config.display.full_refresh_minutes == 10
    assert config.web.port == 8080


def test_default_config_round_trips_through_canonical_json(default_config):
    raw = config_to_json_bytes(default_config)
    assert raw.endswith(b"\n")
    assert raw.decode("utf-8").startswith('{\n  "schema_version": 1,')
    parsed = parse_config_json(raw)
    assert parsed == default_config
    assert config_to_json_bytes(parsed) == raw
    assert parse_config_json(raw.decode("utf-8")) == default_config
    assert config_to_dict(default_config)["weather"]["locations"]["home"]["postcode"] == "SM6 0BB"


# ---------------------------------------------------------------------------
# Weather locations
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("SM6 0BB", "SM6 0BB"),
        ("sm60bb", "SM6 0BB"),
        ("  sm6   0bb  ", "SM6 0BB"),
        ("SM6\t0BB", "SM6 0BB"),
        ("w8 5se", "W8 5SE"),
        ("SE19SP", "SE1 9SP"),
        ("GIR 0AA", "GIR 0AA"),
        ("gir0aa", "GIR 0AA"),
    ],
)
def test_postcode_normalisation_accepts_and_canonicalises(raw, expected):
    assert normalize_uk_postcode(raw) == expected
    config = {
        "schema_version": 1,
        "weather": {
            "refresh_minutes": 30,
            "locations": {
                "home": {"label": "Home", "postcode": raw},
                "central_london": {"label": "Central London", "postcode": "SE1 9SP"},
            },
        },
        "trains": {"central_london_crs": ["VIC"], "stations": []},
        "children": [],
        "display": {"full_refresh_minutes": 10},
        "web": {"port": 8080},
    }
    parsed = validate_config_data(config)
    assert parsed.weather.locations.home.postcode == expected


@pytest.mark.parametrize("bad", ["", "   ", "1234", "SM6 0B", "SM6 0BBB", "SM6-0BB", "ZZ99 9ZZZ", 12345])
def test_postcode_rejects_malformed_values(config_dict, bad):
    config_dict["weather"]["locations"]["home"]["postcode"] = bad
    issues = schema_issues(config_dict)
    assert any(issue.path == "weather.locations.home.postcode" for issue in issues)


def test_manual_coordinates_mode_is_supported(config_dict):
    config_dict["weather"]["locations"]["home"] = {"label": "Home", "latitude": 51.362261, "longitude": -0.154094}
    parsed = validate_config_data(config_dict)
    home = parsed.weather.locations.home
    assert home.mode == "coordinates"
    assert home.postcode is None
    assert home.latitude == 51.362261
    assert home.longitude == -0.154094


@pytest.mark.parametrize("lat,lon", [(90.0, 180.0), (-90.0, -180.0), (0.0, 0.0)])
def test_coordinate_bounds_are_inclusive(config_dict, lat, lon):
    config_dict["weather"]["locations"]["central_london"] = {"label": "Central", "latitude": lat, "longitude": lon}
    parsed = validate_config_data(config_dict)
    assert parsed.weather.locations.central_london.latitude == lat
    assert parsed.weather.locations.central_london.longitude == lon


@pytest.mark.parametrize(
    ("lat", "lon", "expected_path"),
    [
        (90.0001, 0.0, "weather.locations.home.latitude"),
        (-90.0001, 0.0, "weather.locations.home.latitude"),
        (0.0, 180.0001, "weather.locations.home.longitude"),
        (0.0, -180.0001, "weather.locations.home.longitude"),
        ("51.3", -0.1, "weather.locations.home.latitude"),
        (True, 0.0, "weather.locations.home.latitude"),
    ],
)
def test_invalid_coordinates_are_rejected(config_dict, lat, lon, expected_path):
    config_dict["weather"]["locations"]["home"] = {"label": "Home", "latitude": lat, "longitude": lon}
    assert expected_path in issue_paths(config_dict)


def test_location_rejects_postcode_and_coordinates_together(config_dict):
    config_dict["weather"]["locations"]["home"].update({"latitude": 51.36, "longitude": -0.15})
    issues = schema_issues(config_dict)
    assert any(issue.path == "weather.locations.home" for issue in issues)
    assert any("not both" in issue.message for issue in issues)


def test_location_rejects_postcode_with_only_one_coordinate(config_dict):
    config_dict["weather"]["locations"]["home"] = {"label": "Home", "postcode": "SM6 0BB", "latitude": 51.36}
    assert "weather.locations.home" in issue_paths(config_dict)


def test_location_rejects_missing_mode(config_dict):
    config_dict["weather"]["locations"]["home"] = {"label": "Home"}
    issues = schema_issues(config_dict)
    assert any("either a postcode or both latitude and longitude" in issue.message for issue in issues)


def test_location_rejects_partial_or_null_coordinates(config_dict):
    config_dict["weather"]["locations"]["home"] = {"label": "Home", "postcode": None, "latitude": 51.36}
    assert "weather.locations.home" in issue_paths(config_dict)
    config_dict["weather"]["locations"]["home"] = {"label": "Home", "longitude": -0.15}
    assert "weather.locations.home" in issue_paths(config_dict)


def test_location_rejects_extra_fields(config_dict):
    config_dict["weather"]["locations"]["home"]["mode"] = "postcode"
    assert "weather.locations.home.mode" in issue_paths(config_dict)


@pytest.mark.parametrize("field", ["home", "central_london"])
def test_location_label_is_trimmed_and_bounded(config_dict, field):
    limit = limits.MAX_LOCATION_LABEL_CHARS
    config_dict["weather"]["locations"][field]["label"] = f"  {'A' * limit}  "
    parsed = validate_config_data(config_dict)
    assert getattr(parsed.weather.locations, field).label == "A" * limit

    config_dict["weather"]["locations"][field]["label"] = "A" * (limit + 1)
    assert f"weather.locations.{field}.label" in issue_paths(config_dict)

    for bad in ("", "   ", None, 7):
        config_dict["weather"]["locations"][field]["label"] = bad
        assert f"weather.locations.{field}.label" in issue_paths(config_dict)


def test_kensington_high_street_alternative_is_a_config_edit(config_dict):
    config_dict["weather"]["locations"]["central_london"] = {
        "label": "Kensington High Street",
        "postcode": "W8 5SE",
    }
    parsed = validate_config_data(config_dict)
    assert parsed.weather.locations.central_london.label == "Kensington High Street"
    assert parsed.weather.locations.central_london.postcode == "W8 5SE"


def test_weather_requires_both_named_locations(config_dict):
    del config_dict["weather"]["locations"]["central_london"]
    assert "weather.locations.central_london" in issue_paths(config_dict)
    config_dict["weather"]["locations"] = {"home": {"label": "Home", "postcode": "SM6 0BB"}, "work": {"label": "Work", "postcode": "SE1 9SP"}}
    assert "weather.locations.central_london" in issue_paths(config_dict) or "weather.locations.work" in issue_paths(config_dict)


# ---------------------------------------------------------------------------
# Bounded numeric settings
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("value", [limits.MIN_WEATHER_REFRESH_MINUTES, limits.MAX_WEATHER_REFRESH_MINUTES])
def test_weather_refresh_bounds_accept(config_dict, value):
    config_dict["weather"]["refresh_minutes"] = value
    assert validate_config_data(config_dict).weather.refresh_minutes == value


@pytest.mark.parametrize(
    ("value", "issue_type"),
    [
        (limits.MIN_WEATHER_REFRESH_MINUTES - 1, "greater_than_equal"),
        (limits.MAX_WEATHER_REFRESH_MINUTES + 1, "less_than_equal"),
        (30.0, "int_type"),
        ("30", "int_type"),
        (True, "int_type"),
    ],
)
def test_weather_refresh_bounds_reject(config_dict, value, issue_type):
    config_dict["weather"]["refresh_minutes"] = value
    issues = schema_issues(config_dict)
    assert any(i.path == "weather.refresh_minutes" and i.type == issue_type for i in issues)


@pytest.mark.parametrize("value", [limits.MIN_FULL_REFRESH_MINUTES, limits.MAX_FULL_REFRESH_MINUTES])
def test_full_refresh_bounds_accept(config_dict, value):
    config_dict["display"]["full_refresh_minutes"] = value
    assert validate_config_data(config_dict).display.full_refresh_minutes == value


@pytest.mark.parametrize("value", [4, 61, 10.0, "10", None])
def test_full_refresh_bounds_reject(config_dict, value):
    config_dict["display"]["full_refresh_minutes"] = value
    assert "display.full_refresh_minutes" in issue_paths(config_dict)


@pytest.mark.parametrize("value", [1, 8080, 65535])
def test_web_port_bounds_accept(config_dict, value):
    config_dict["web"]["port"] = value
    assert validate_config_data(config_dict).web.port == value


@pytest.mark.parametrize("value", [0, -1, 65536, "8080", 8080.0])
def test_web_port_bounds_reject(config_dict, value):
    config_dict["web"]["port"] = value
    assert "web.port" in issue_paths(config_dict)


# ---------------------------------------------------------------------------
# Trains: hubs and stations
# ---------------------------------------------------------------------------


def _unique_crs(count: int) -> list[str]:
    return [f"{chr(65 + i // 676)}{chr(65 + (i // 26) % 26)}{chr(65 + i % 26)}" for i in range(count)]


def test_hub_list_normalises_to_upper_case_and_accepts_bounds(config_dict):
    config_dict["trains"]["central_london_crs"] = ["vic", " lbg "]
    parsed = validate_config_data(config_dict)
    assert list(parsed.trains.central_london_crs) == ["VIC", "LBG"]

    config_dict["trains"]["central_london_crs"] = _unique_crs(limits.MAX_CENTRAL_HUBS)
    assert len(validate_config_data(config_dict).trains.central_london_crs) == limits.MAX_CENTRAL_HUBS


def test_hub_list_rejects_empty_too_many_duplicates_and_bad_codes(config_dict):
    config_dict["trains"]["central_london_crs"] = []
    assert "trains.central_london_crs" in issue_paths(config_dict)

    config_dict["trains"]["central_london_crs"] = _unique_crs(limits.MAX_CENTRAL_HUBS + 1)
    assert "trains.central_london_crs" in issue_paths(config_dict)

    config_dict["trains"]["central_london_crs"] = ["VIC", "LBG", "vic"]
    issues = schema_issues(config_dict)
    assert any(i.path == "trains.central_london_crs" and "duplicates" in i.message for i in issues)

    for bad in (["VI"], ["VIC1"], ["V1C"], ["VI!"], ["V I"], [123], [""]):
        config_dict["trains"]["central_london_crs"] = bad
        assert any(
            path == "trains.central_london_crs" or path.startswith("trains.central_london_crs.")
            for path in issue_paths(config_dict)
        )


def test_station_fields_normalise_and_accept_one_or_two_departures(config_dict):
    config_dict["trains"]["stations"] = [
        {"crs": "wlt", "label": "  Wallington  ", "max_departures": 1, "enabled": False},
        {"crs": "csh", "label": "Carshalton", "max_departures": 2, "enabled": True},
    ]
    parsed = validate_config_data(config_dict)
    assert [(s.crs, s.label, s.max_departures, s.enabled) for s in parsed.trains.stations] == [
        ("WLT", "Wallington", 1, False),
        ("CSH", "Carshalton", 2, True),
    ]


def test_stations_may_be_empty_or_all_disabled(config_dict):
    config_dict["trains"]["stations"] = []
    assert list(validate_config_data(config_dict).trains.stations) == []
    config_dict["trains"]["stations"] = [
        {"crs": "WLT", "label": "Wallington", "max_departures": 2, "enabled": False}
    ]
    parsed = validate_config_data(config_dict)
    assert parsed.trains.stations[0].enabled is False


def test_stations_reject_more_than_two_and_duplicate_crs(config_dict):
    station = {"crs": "WLT", "label": "Wallington", "max_departures": 2, "enabled": True}
    config_dict["trains"]["stations"] = [station, dict(station, crs="CSH"), dict(station, crs="LBG")]
    issues = schema_issues(config_dict)
    assert any(i.path == "trains.stations" and i.type == "too_long" for i in issues)

    config_dict["trains"]["stations"] = [station, dict(station, label="Other", crs="wlt")]
    issues = schema_issues(config_dict)
    assert any(i.path == "trains.stations" and "duplicate CRS" in i.message for i in issues)


@pytest.mark.parametrize("value", [0, 5, -1, "2", 2.0])
def test_station_departure_count_is_bounded(config_dict, value):
    config_dict["trains"]["stations"][0]["max_departures"] = value
    assert "trains.stations.0.max_departures" in issue_paths(config_dict)


def test_single_enabled_station_can_show_four_departures(config_dict):
    config_dict["trains"]["stations"][0]["max_departures"] = 4
    config_dict["trains"]["stations"][1]["enabled"] = False
    parsed = validate_config_data(config_dict)
    assert parsed.trains.stations[0].max_departures == 4
    assert parsed.trains.stations[1].enabled is False


@pytest.mark.parametrize(
    ("first", "second", "first_enabled", "second_enabled"),
    [
        (3, 1, True, True),
        (1, 3, True, True),
        (4, 4, True, False),
        (4, 4, False, True),
    ],
)
def test_departure_total_of_four_is_accepted_across_enabled_stations(
    config_dict, first, second, first_enabled, second_enabled
):
    config_dict["trains"]["stations"][0]["max_departures"] = first
    config_dict["trains"]["stations"][0]["enabled"] = first_enabled
    config_dict["trains"]["stations"][1]["max_departures"] = second
    config_dict["trains"]["stations"][1]["enabled"] = second_enabled
    validate_config_data(config_dict)


@pytest.mark.parametrize(
    ("first", "second"),
    [(3, 2), (2, 3), (4, 1), (1, 4), (3, 3), (4, 4)],
)
def test_enabled_departure_total_over_four_is_rejected(config_dict, first, second):
    config_dict["trains"]["stations"][0]["max_departures"] = first
    config_dict["trains"]["stations"][1]["max_departures"] = second
    issues = schema_issues(config_dict)
    assert any(
        i.path == "trains.stations" and "at most 4 total departure lines" in i.message
        for i in issues
    )


@pytest.mark.parametrize("value", [0, 1, "true", None])
def test_station_enabled_must_be_a_json_boolean(config_dict, value):
    config_dict["trains"]["stations"][0]["enabled"] = value
    assert "trains.stations.0.enabled" in issue_paths(config_dict)


def test_station_crs_and_label_validation(config_dict):
    config_dict["trains"]["stations"][0]["crs"] = "W1"
    assert "trains.stations.0.crs" in issue_paths(config_dict)

    config_dict["trains"]["stations"][0]["crs"] = "WLT"
    for bad in ("", "   ", "A" * (limits.MAX_STATION_LABEL_CHARS + 1), None):
        config_dict["trains"]["stations"][0]["label"] = bad
        assert "trains.stations.0.label" in issue_paths(config_dict)
    config_dict["trains"]["stations"][0]["label"] = "A" * limits.MAX_STATION_LABEL_CHARS
    assert validate_config_data(config_dict).trains.stations[0].label == "A" * limits.MAX_STATION_LABEL_CHARS


def test_station_rejects_extra_fields(config_dict):
    config_dict["trains"]["stations"][0]["operator"] = "Southern"
    assert "trains.stations.0.operator" in issue_paths(config_dict)


# ---------------------------------------------------------------------------
# Children, rota, uniform and activities
# ---------------------------------------------------------------------------


def test_zero_children_is_allowed(config_dict):
    config_dict["children"] = []
    assert list(validate_config_data(config_dict).children) == []


def test_children_are_limited_to_two(config_dict):
    extra = clone(config_dict["children"][0])
    extra["id"] = "child-3"
    extra["name"] = "Child 3"
    config_dict["children"].append(extra)
    issues = schema_issues(config_dict)
    assert any(i.path == "children" and i.type == "too_long" for i in issues)


def test_child_ids_must_be_unique_and_url_safe(config_dict):
    second = config_dict["children"][1]
    second["id"] = "child-1"
    issues = schema_issues(config_dict)
    assert any("children ids must be unique" in i.message for i in issues)

    for bad in ("Child 1", "child 1", "", "  ", "a/b", "-leading", "x" * (limits.MAX_CHILD_ID_CHARS + 1), 1):
        config_dict["children"][1]["id"] = bad
        assert "children.1.id" in issue_paths(config_dict)


def test_child_names_must_be_non_empty_and_unique_case_insensitively(config_dict):
    config_dict["children"][1]["name"] = "  child 1  "
    issues = schema_issues(config_dict)
    assert any("children names must be unique" in i.message for i in issues)

    config_dict["children"][1]["name"] = "  Child 2  "
    parsed = validate_config_data(config_dict)
    assert parsed.children[1].name == "Child 2"

    for bad in ("", "   ", "N" * (limits.MAX_CHILD_NAME_CHARS + 1), None, 5):
        config_dict["children"][0]["name"] = bad
        assert "children.0.name" in issue_paths(config_dict)


def test_every_weekday_is_required_and_no_other_days_allowed(config_dict):
    for day in limits.WEEKDAYS:
        config = clone(config_dict)
        del config["children"][0]["rota"][day]
        assert f"children.0.rota.{day}" in issue_paths(config)

    for key in ("mon", "tue", "wed", "thu", "fri", "sat", "sun"):
        entry = getattr(validate_config_data(config_dict).children[0].rota, key)
        assert set(type(entry).model_fields) == {"uniform", "before", "after"}
    config_dict["children"][0]["rota"]["holiday"] = {"uniform": "", "before": [], "after": []}
    assert "children.0.rota.holiday" in issue_paths(config_dict)


def test_uniform_note_is_trimmed_may_be_empty_and_is_bounded(config_dict, default_config):
    limit = limits.MAX_UNIFORM_CHARS
    rota = config_dict["children"][0]["rota"]["mon"]
    rota["uniform"] = "  PE kit + trainers  "
    parsed = validate_config_data(config_dict)
    assert parsed.children[0].rota.mon.uniform == "PE kit + trainers"

    rota["uniform"] = "   "
    assert validate_config_data(config_dict).children[0].rota.mon.uniform == ""
    assert default_config.children[0].rota.sat.uniform == ""

    rota["uniform"] = "U" * limit
    assert validate_config_data(config_dict).children[0].rota.mon.uniform == "U" * limit
    rota["uniform"] = "U" * (limit + 1)
    assert "children.0.rota.mon.uniform" in issue_paths(config_dict)


def test_activity_lists_are_bounded_and_non_empty_items(config_dict):
    limit = limits.MAX_ACTIVITIES_PER_SLOT
    rota = config_dict["children"][1]["rota"]["tue"]
    rota["before"] = [f"Before {i}" for i in range(limit)]
    rota["after"] = [f"After {i}" for i in range(limit)]
    parsed = validate_config_data(config_dict)
    assert len(parsed.children[1].rota.tue.before) == limit

    rota["before"] = [f"Before {i}" for i in range(limit + 1)]
    assert "children.1.rota.tue.before" in issue_paths(config_dict)
    rota["before"] = []
    rota["after"] = [f"After {i}" for i in range(limit + 1)]
    assert "children.1.rota.tue.after" in issue_paths(config_dict)


def test_activity_items_are_trimmed_bounded_and_reject_blank_entries(config_dict):
    limit = limits.MAX_ACTIVITY_CHARS
    rota = config_dict["children"][0]["rota"]["mon"]
    rota["after"] = ["  Football  "]
    parsed = validate_config_data(config_dict)
    assert list(parsed.children[0].rota.mon.after) == ["Football"]

    rota["after"] = ["A" * limit]
    assert list(validate_config_data(config_dict).children[0].rota.mon.after) == ["A" * limit]

    rota["after"] = ["Football", "A" * 10]
    assert list(validate_config_data(config_dict).children[0].rota.mon.after) == [
        "Football", "A" * 10,
    ]

    for bad in ("", "   ", "B" * (limit + 1), None, 3):
        rota["after"] = [bad]
        assert "children.0.rota.mon.after.0" in issue_paths(config_dict)

    rota["after"] = "Football"
    assert "children.0.rota.mon.after" in issue_paths(config_dict)


def test_rota_rejects_content_that_does_not_fit_the_panel(config_dict):
    """Finalised fit limits are pixel-measured against the real columns."""

    bad_uniform = clone(config_dict)
    bad_uniform["children"][0]["rota"]["mon"]["uniform"] = "W" * (limits.MAX_UNIFORM_CHARS + 1)
    assert "children.0.rota.mon.uniform" in issue_paths(bad_uniform)

    bad_after = clone(config_dict)
    bad_after["children"][0]["rota"]["mon"]["uniform"] = ""
    bad_after["children"][0]["rota"]["mon"]["after"] = [
        "Football", "A" * limits.MAX_ACTIVITY_CHARS,
    ]
    assert "children.0.rota.mon.after" in issue_paths(bad_after)

    bad_before = clone(config_dict)
    bad_before["children"][0]["rota"]["mon"]["after"] = []
    bad_before["children"][0]["rota"]["mon"]["before"] = [
        "WWWWWWWWWW", "WWWWWWWWWW", "WWWWWWWWWW",
    ]
    assert "children.0.rota.mon.before" in issue_paths(bad_before)


def test_display_labels_and_child_names_fit_the_panel(config_dict):
    bad_label = clone(config_dict)
    bad_label["weather"]["locations"]["home"]["label"] = "W" * limits.MAX_LOCATION_LABEL_CHARS
    assert "weather.locations.home.label" in issue_paths(bad_label)

    bad_name = clone(config_dict)
    bad_name["children"][0]["name"] = "W" * (limits.MAX_CHILD_NAME_CHARS + 1)
    assert "children.0.name" in issue_paths(bad_name)

    good_label = clone(config_dict)
    good_label["weather"]["locations"]["central_london"]["label"] = "Kensington High Street"
    assert validate_config_data(good_label).weather.locations.central_london.label == (
        "Kensington High Street"
    )


def test_rota_entry_rejects_missing_or_extra_fields(config_dict):
    del config_dict["children"][0]["rota"]["mon"]["uniform"]
    assert "children.0.rota.mon.uniform" in issue_paths(config_dict)

    config_dict["children"][0]["rota"]["mon"]["uniform"] = "Normal uniform"
    config_dict["children"][0]["rota"]["mon"]["kit"] = "boots"
    assert "children.0.rota.mon.kit" in issue_paths(config_dict)


# ---------------------------------------------------------------------------
# Root structure, JSON and error formatting
# ---------------------------------------------------------------------------


def test_schema_version_and_missing_root_sections(config_dict):
    config_dict["schema_version"] = 2
    assert "schema_version" in issue_paths(config_dict)
    config_dict["schema_version"] = "1"
    assert "schema_version" in issue_paths(config_dict)
    config_dict["schema_version"] = 1
    del config_dict["display"]
    assert "display" in issue_paths(config_dict)


def test_extra_root_fields_are_rejected(config_dict):
    config_dict["secrets"] = {"rdm_key": "do-not-store-here"}
    assert "secrets" in issue_paths(config_dict)


@pytest.mark.parametrize("bad", [None, [], "config", 42])
def test_root_must_be_an_object(bad):
    issues = schema_issues(bad)
    assert issues[0].path == ""
    assert issues[0].type in {"model_type", "dict_type"}


def test_parse_config_json_reports_json_errors_precisely():
    with pytest.raises(ConfigValidationError) as error:
        parse_config_json('{"schema_version": 1,}')
    issue = error.value.issues[0]
    assert issue.type == "json_invalid"
    assert issue.path == ""
    assert "line 1" in issue.message


def test_parse_config_json_reports_utf8_errors():
    with pytest.raises(ConfigValidationError) as error:
        parse_config_json(b"\xff\xfe")
    assert error.value.issues[0].type == "encoding_invalid"


def test_validation_error_formats_paths_and_collects_every_issue(config_dict):
    config_dict["web"]["port"] = 0
    config_dict["display"]["full_refresh_minutes"] = 99
    with pytest.raises(ConfigValidationError) as error:
        validate_config_data(config_dict)
    issues = list(error.value.issues)
    assert {i.path for i in issues} >= {"web.port", "display.full_refresh_minutes"}
    assert all(isinstance(i, ConfigIssue) for i in issues)
    assert "web.port: " in str(error.value)
    assert issues[0].as_dict()["path"] == issues[0].path


def test_validation_error_flags_extra_keys_even_alongside_valid_data(config_dict):
    config_dict["web"]["extra"] = True
    issues = schema_issues(config_dict)
    assert [issue.path for issue in issues] == ["web.extra"]
    assert issues[0].type == "extra_forbidden"


def test_issue_types_helper_detects_type_and_range_failures(config_dict):
    config_dict["children"][0]["name"] = 123
    assert issue_types(config_dict)


def test_validated_snapshot_is_immutable_including_collections(default_config):
    with pytest.raises(ValidationError):
        default_config.weather.refresh_minutes = 15  # type: ignore[misc]
    assert isinstance(default_config.trains.central_london_crs, tuple)
    assert isinstance(default_config.trains.stations, tuple)
    assert isinstance(default_config.children, tuple)
    assert isinstance(default_config.children[0].rota.mon.before, tuple)
    assert not hasattr(default_config.trains.central_london_crs, "append")
    # JSON output still uses plain arrays.
    dumped = config_to_dict(default_config)
    assert isinstance(dumped["trains"]["central_london_crs"], list)
    assert isinstance(dumped["children"][0]["rota"]["mon"]["before"], list)
