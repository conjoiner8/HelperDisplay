"""Tests for the Open-Meteo weather adapter, caching, freshness and backoff."""

from __future__ import annotations

import copy
import threading
from datetime import datetime, timedelta, timezone

import httpx
import pytest

from helperdisplay.config import validate_config_data
from helperdisplay.providers.http import JsonHttpClient, ProviderError
from helperdisplay.providers.weather_openmeteo import (
    WeatherService,
    parse_weather_response,
)
from helperdisplay.state import (
    Coordinates,
    GeocodeEntry,
    StateStore,
    WeatherSnapshot,
)

from conftest import load_fixture

FIXED = datetime(2026, 12, 26, 14, 30, 0, tzinfo=timezone.utc)
HOME_COORDS = Coordinates(51.362261, -0.154094)
CENTRAL_COORDS = Coordinates(51.504676, -0.08598)


class WeatherTransport:
    """Fake Open-Meteo endpoint returning fixtures by requested latitude."""

    def __init__(self, config) -> None:
        self.config = config
        self.requests: list[httpx.Request] = []
        self.mode = "ok"
        self.home_payload = copy.deepcopy(load_fixture("openmeteo_home.json"))
        self.central_payload = copy.deepcopy(load_fixture("openmeteo_central.json"))
        self.home_coords = HOME_COORDS
        self.central_coords = CENTRAL_COORDS
        self.entered = threading.Event()
        self.release = threading.Event()
        self.block = False

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        self.entered.set()
        if self.block:
            self.release.wait(timeout=5.0)
        if self.mode == "down":
            return httpx.Response(503, text="unavailable")
        if self.mode == "malformed":
            return httpx.Response(200, json={"current": {}})
        if self.mode == "not-json":
            return httpx.Response(200, text="<html>")
        latitude = float(request.url.params["latitude"])
        if abs(latitude - self.home_coords.latitude) < 0.01:
            return httpx.Response(200, json=self.home_payload)
        if abs(latitude - self.central_coords.latitude) < 0.01:
            return httpx.Response(200, json=self.central_payload)
        return httpx.Response(404)


def make_state(tmp_path) -> StateStore:
    store = StateStore(tmp_path / "state.json")
    store.load()
    return store


def seed_geocodes(store: StateStore) -> None:
    store.put_geocode(
        "SM6 XXX", GeocodeEntry(51.362261, -0.154094, "postcodes.io", FIXED)
    )
    store.put_geocode(
        "SE1 9SP", GeocodeEntry(51.504676, -0.08598, "postcodes.io", FIXED)
    )


def make_service(tmp_path, config, *, seed: bool = True, **kwargs):
    store = make_state(tmp_path)
    if seed:
        seed_geocodes(store)
    transport = WeatherTransport(config)
    clock_now = {"value": FIXED}
    http = JsonHttpClient(
        transport=httpx.MockTransport(transport),
        max_attempts=2,
        sleep=lambda _: None,
    )
    service = WeatherService(
        store,
        http,
        clock=lambda: clock_now["value"],
        **kwargs,
    )
    return service, transport, store, clock_now


def config_with(config_dict, dotted: str, value):
    updated = copy.deepcopy(config_dict)
    parts = dotted.split(".")
    target = updated
    for part in parts[:-1]:
        target = target[part]
    target[parts[-1]] = value
    return validate_config_data(updated)


# ---------------------------------------------------------------------------
# Response parsing
# ---------------------------------------------------------------------------


def test_parse_home_fixture_into_normalised_snapshot():
    snapshot = parse_weather_response(
        load_fixture("openmeteo_home.json"),
        location_id="home",
        label="Home",
        coordinates=HOME_COORDS,
        fetched_at=FIXED,
    )
    assert isinstance(snapshot, WeatherSnapshot)
    assert snapshot.location_id == "home"
    assert snapshot.fetched_at == FIXED
    assert snapshot.current_temp_c == 8.4
    assert snapshot.weather_code == 3
    assert snapshot.high_c == 11.2
    assert snapshot.low_c == 4.1
    assert snapshot.rain_probability_pct == 40
    assert snapshot.resolved_label == "Home"
    assert snapshot.coordinates == HOME_COORDS


def test_parse_central_fixture():
    snapshot = parse_weather_response(
        load_fixture("openmeteo_central.json"),
        location_id="central_london",
        label="Central London",
        coordinates=CENTRAL_COORDS,
        fetched_at=FIXED,
    )
    assert snapshot.current_temp_c == 10.1
    assert snapshot.weather_code == 61
    assert snapshot.high_c == 12.3
    assert snapshot.low_c == 7.1
    assert snapshot.rain_probability_pct == 60


def test_parse_unknown_code_and_missing_rain_probability():
    snapshot = parse_weather_response(
        load_fixture("openmeteo_unknown_code.json"),
        location_id="home",
        label="Home",
        coordinates=HOME_COORDS,
        fetched_at=FIXED,
    )
    assert snapshot.weather_code == 42
    assert snapshot.rain_probability_pct is None
    assert snapshot.current_temp_c == 6.5


@pytest.mark.parametrize(
    "payload",
    [
        None,
        [],
        {},
        {"current": {"temperature_2m": 8.0, "weather_code": 0}},
        {"daily": {}},
        {"current": {}, "daily": {"temperature_2m_max": [1], "temperature_2m_min": [0]}},
        {
            "current": {"temperature_2m": "warm", "weather_code": 0},
            "daily": {
                "temperature_2m_max": [10],
                "temperature_2m_min": [5],
                "precipitation_probability_max": [0],
            },
        },
        {
            "current": {"temperature_2m": 8, "weather_code": "rain"},
            "daily": {
                "temperature_2m_max": [10],
                "temperature_2m_min": [5],
                "precipitation_probability_max": [0],
            },
        },
        {
            "current": {"temperature_2m": 8, "weather_code": 0},
            "daily": {
                "temperature_2m_max": [],
                "temperature_2m_min": [5],
                "precipitation_probability_max": [0],
            },
        },
        {
            "current": {"temperature_2m": 8, "weather_code": 0},
            "daily": {
                "temperature_2m_max": [10],
                "temperature_2m_min": [5],
                "precipitation_probability_max": [150],
            },
        },
        {
            "current": {"temperature_2m": float("inf"), "weather_code": 0},
            "daily": {
                "temperature_2m_max": [10],
                "temperature_2m_min": [5],
                "precipitation_probability_max": [0],
            },
        },
    ],
)
def test_parse_rejects_malformed_weather_payloads(payload):
    with pytest.raises(ProviderError) as error:
        parse_weather_response(
            payload,
            location_id="home",
            label="Home",
            coordinates=HOME_COORDS,
            fetched_at=FIXED,
        )
    assert error.value.code == "invalid_response"
    assert error.value.transient is False


# ---------------------------------------------------------------------------
# Fetching, caching and coordinate use
# ---------------------------------------------------------------------------


def test_refresh_all_queries_both_locations_by_coordinates_only(tmp_path, default_config):
    service, transport, store, _ = make_service(tmp_path, default_config)
    outcomes = service.refresh_all(default_config)

    assert {key: outcome.status for key, outcome in outcomes.items()} == {
        "home": "updated",
        "central_london": "updated",
    }
    assert len(transport.requests) == 2
    for request in transport.requests:
        assert request.url.host == "api.open-meteo.com"
        assert "postcode" not in request.url.params
        assert "SM6" not in str(request.url) and "SE1" not in str(request.url)
        assert request.url.params["timezone"] == "Europe/London"
        assert request.url.params["forecast_days"] == "1"
        assert request.url.params["temperature_unit"] == "celsius"
        assert request.url.params["current"] == "temperature_2m,weather_code"
        assert (
            request.url.params["daily"]
            == "temperature_2m_max,temperature_2m_min,precipitation_probability_max"
        )

    home = store.state.weather["home"]
    central = store.state.weather["central_london"]
    assert home.fetched_at == FIXED
    assert home.resolved_label == "Home"
    assert home.coordinates.close_to(HOME_COORDS)
    assert central.resolved_label == "Central London"
    assert central.coordinates.close_to(CENTRAL_COORDS)
    assert central.current_temp_c == 10.1

    # Nothing called the geocoder during weather refresh.
    assert not any("postcodes.io" in str(request.url) for request in transport.requests)


def test_refresh_all_skips_location_without_cached_coordinates(tmp_path, default_config):
    service, transport, store, _ = make_service(tmp_path, default_config, seed=False)
    store.put_geocode("SM6 XXX", GeocodeEntry(51.362261, -0.154094, "postcodes.io", FIXED))

    outcomes = service.refresh_all(default_config)
    assert outcomes["home"].status == "updated"
    assert outcomes["central_london"].status == "unresolved"
    assert outcomes["central_london"].error.code == "location_unresolved"
    assert outcomes["central_london"].snapshot is None
    assert len(transport.requests) == 1
    assert set(store.state.weather) == {"home"}

    health = service.health("central_london")
    assert health.last_error_code == "location_unresolved"
    assert health.next_retry_at is None
    assert health.consecutive_failures == 0


def test_manual_coordinate_mode_bypasses_geocoder(tmp_path, config_dict):
    config = config_with(
        config_dict,
        "weather.locations.central_london",
        {"label": "Kensington High Street", "latitude": 51.501578, "longitude": -0.191091},
    )
    service, transport, store, _ = make_service(tmp_path, config, seed=False)
    store.put_geocode("SM6 XXX", GeocodeEntry(51.362261, -0.154094, "postcodes.io", FIXED))
    transport.central_coords = Coordinates(51.501578, -0.191091)

    outcomes = service.refresh_all(config)
    assert outcomes["central_london"].status == "updated"
    central = store.state.weather["central_london"]
    assert central.coordinates == Coordinates(51.501578, -0.191091)
    assert central.resolved_label == "Kensington High Street"
    assert all(request.url.host == "api.open-meteo.com" for request in transport.requests)


def test_successful_refresh_persists_snapshot_to_state_json(tmp_path, default_config):
    service, _, store, _ = make_service(tmp_path, default_config)
    service.refresh_all(default_config)
    assert store.path.exists()
    text = store.path.read_text(encoding="utf-8")
    assert "SM6 XXX" in text
    assert "current_temp_c" in text
    assert "resolved_label" in text


# ---------------------------------------------------------------------------
# Schedule, failure retention, backoff and freshness
# ---------------------------------------------------------------------------


def test_refresh_due_honours_refresh_interval(tmp_path, default_config):
    service, transport, store, clock_now = make_service(tmp_path, default_config)
    service.refresh_all(default_config)
    assert len(transport.requests) == 2

    clock_now["value"] = FIXED + timedelta(minutes=29, seconds=59)
    outcomes = service.refresh_due(default_config)
    assert {outcome.status for outcome in outcomes.values()} == {"not_due"}
    assert len(transport.requests) == 2

    clock_now["value"] = FIXED + timedelta(minutes=30)
    outcomes = service.refresh_due(default_config)
    assert {outcome.status for outcome in outcomes.values()} == {"updated"}
    assert len(transport.requests) == 4
    assert store.state.weather["home"].fetched_at == FIXED + timedelta(minutes=30)


def test_refresh_due_keeps_last_good_weather_on_failure(tmp_path, default_config):
    service, transport, store, clock_now = make_service(tmp_path, default_config)
    service.refresh_all(default_config)
    last_good = store.state.weather["home"]

    clock_now["value"] = FIXED + timedelta(minutes=31)
    transport.mode = "down"
    outcomes = service.refresh_due(default_config)
    assert {outcome.status for outcome in outcomes.values()} == {"error"}
    assert store.state.weather["home"] == last_good
    assert service.freshness("home") is True

    health = service.health("home")
    assert health.last_error_code == "upstream_unavailable"
    assert health.consecutive_failures == 1
    assert health.next_retry_at == clock_now["value"] + timedelta(seconds=60)
    assert health.last_success_at == FIXED


def test_failed_refresh_does_not_overwrite_cached_weather_on_disk(tmp_path, default_config):
    service, transport, store, clock_now = make_service(tmp_path, default_config)
    service.refresh_all(default_config)
    before = store.path.read_bytes()
    clock_now["value"] = FIXED + timedelta(minutes=31)
    transport.mode = "down"
    service.refresh_due(default_config)
    assert store.path.read_bytes() == before
    assert store.state.weather["home"].fetched_at == FIXED


def test_weather_backoff_is_capped_and_skips_until_due(tmp_path, default_config):
    service, transport, store, clock_now = make_service(tmp_path, default_config)
    # Seed an initial snapshot so refresh_due is allowed to run.
    service.refresh_all(default_config)
    transport.mode = "down"

    expected_delays = [60, 120, 240, 480, 900, 900]
    current = FIXED + timedelta(minutes=31)
    for index, delay in enumerate(expected_delays, start=1):
        clock_now["value"] = current
        outcomes = service.refresh_due(default_config)
        assert {outcome.status for outcome in outcomes.values()} == {"error"}
        health = service.health("home")
        assert health.consecutive_failures == index
        assert health.next_retry_at == current + timedelta(seconds=delay)
        assert store.state.weather["home"].fetched_at == FIXED

        # Before the next retry time, the scheduler must skip without HTTP.
        requests_before = len(transport.requests)
        clock_now["value"] = health.next_retry_at - timedelta(seconds=1)
        skipped = service.refresh_due(default_config)
        assert {outcome.status for outcome in skipped.values()} == {"skipped_backoff"}
        assert len(transport.requests) == requests_before

        current = health.next_retry_at

    # A later success clears the backoff and replaces the snapshot.
    transport.mode = "ok"
    clock_now["value"] = current
    outcomes = service.refresh_due(default_config)
    assert {outcome.status for outcome in outcomes.values()} == {"updated"}
    health = service.health("home")
    assert health.consecutive_failures == 0
    assert health.next_retry_at is None
    assert health.last_error is None
    assert store.state.weather["home"].fetched_at == current


def test_refresh_due_forces_refresh_when_coordinates_change(tmp_path, config_dict):
    config = validate_config_data(config_dict)
    service, transport, store, clock_now = make_service(tmp_path, config)
    service.refresh_all(config)
    assert store.state.weather["home"].coordinates.close_to(HOME_COORDS)

    new_coords = Coordinates(51.501578, -0.191091)
    store.put_geocode("W8 5SE", GeocodeEntry(51.501578, -0.191091, "postcodes.io", FIXED))
    transport.home_coords = new_coords
    updated = config_with(
        config_dict,
        "weather.locations.home",
        {"label": "Kensington Home", "postcode": "W8 5SE"},
    )
    clock_now["value"] = FIXED + timedelta(minutes=1)
    outcomes = service.refresh_due(updated)
    assert outcomes["home"].status == "updated"
    snapshot = store.state.weather["home"]
    assert snapshot.coordinates.close_to(new_coords)
    assert snapshot.resolved_label == "Kensington Home"


def test_unresolved_location_is_not_retried_by_weather_schedule(tmp_path, default_config):
    service, transport, store, clock_now = make_service(tmp_path, default_config, seed=False)
    clock_now["value"] = FIXED
    outcomes = service.refresh_due(default_config)
    assert {outcome.status for outcome in outcomes.values()} == {"unresolved"}
    assert transport.requests == []
    assert service.seconds_until_due(default_config) is None

    clock_now["value"] = FIXED + timedelta(minutes=10)
    outcomes = service.refresh_due(default_config)
    assert {outcome.status for outcome in outcomes.values()} == {"unresolved"}
    assert transport.requests == []

    # Once coordinates are resolved (by the resolution flow), the next tick
    # fetches weather for the location.
    seed_geocodes(store)
    outcomes = service.refresh_due(default_config)
    assert {outcome.status for outcome in outcomes.values()} == {"updated"}
    assert len(transport.requests) == 2


@pytest.mark.parametrize("mode", ["malformed", "not-json"])
def test_invalid_upstream_payload_is_an_error_and_keeps_last_good(tmp_path, default_config, mode):
    service, transport, store, clock_now = make_service(tmp_path, default_config)
    service.refresh_all(default_config)
    last_good = store.state.weather["home"]
    transport.mode = mode
    clock_now["value"] = FIXED + timedelta(minutes=31)
    outcomes = service.refresh_due(default_config)
    assert {outcome.status for outcome in outcomes.values()} == {"error"}
    assert store.state.weather["home"] == last_good
    assert service.health("home").last_error_code == "invalid_response"


def test_weather_freshness_window_is_three_hours(tmp_path, default_config):
    service, _, _, _ = make_service(tmp_path, default_config)
    service.refresh_all(default_config)
    assert service.freshness("home", now=FIXED) is True
    assert service.freshness("home", now=FIXED + timedelta(hours=2, minutes=59)) is True
    assert service.freshness("home", now=FIXED + timedelta(hours=3)) is True
    assert service.freshness("home", now=FIXED + timedelta(hours=3, seconds=1)) is False
    assert service.freshness("missing", now=FIXED) is False


def test_seconds_until_due_accounts_for_schedule_and_backoff(tmp_path, default_config):
    service, transport, _, clock_now = make_service(tmp_path, default_config)
    assert service.seconds_until_due(default_config) == pytest.approx(0.0)
    service.refresh_all(default_config)
    clock_now["value"] = FIXED + timedelta(minutes=10)
    assert service.seconds_until_due(default_config) == pytest.approx(20 * 60)

    # Fail at the 30-minute mark: the 60-second retry backoff is later than
    # the zero remaining schedule delay.
    clock_now["value"] = FIXED + timedelta(minutes=30)
    transport.mode = "down"
    service.refresh_due(default_config)
    assert service.seconds_until_due(default_config) == pytest.approx(60)
    clock_now["value"] = FIXED + timedelta(minutes=30, seconds=30)
    assert service.seconds_until_due(default_config) == pytest.approx(30)


# ---------------------------------------------------------------------------
# Single-flight
# ---------------------------------------------------------------------------


def test_single_flight_skips_concurrent_weather_request(tmp_path, default_config):
    # Only home has coordinates, so the scheduled path has a single due
    # location while the worker is blocked in its request.
    service, transport, store, clock_now = make_service(tmp_path, default_config, seed=False)
    store.put_geocode("SM6 XXX", GeocodeEntry(51.362261, -0.154094, "postcodes.io", FIXED))
    transport.block = True
    results: dict[str, object] = {}

    def worker():
        try:
            results["snapshot"] = service.refresh_location(
                "home", default_config.weather.locations.home
            )
        except BaseException as error:  # noqa: BLE001
            results["error"] = error

    thread = threading.Thread(target=worker)
    thread.start()
    assert transport.entered.wait(timeout=2.0)
    try:
        with pytest.raises(ProviderError) as error:
            service.refresh_location("home", default_config.weather.locations.home)
        assert error.value.code == "in_flight"
        assert len(transport.requests) == 1

        # The scheduled path reports the skip instead of treating it as a
        # provider failure; the unresolved location performs no HTTP at all.
        outcomes = service.refresh_due(default_config)
        assert outcomes["home"].status == "skipped_in_flight"
        assert outcomes["central_london"].status == "unresolved"
        assert service.health("home").consecutive_failures == 0
        assert len(transport.requests) == 1
    finally:
        transport.release.set()
        thread.join(timeout=2.0)

    assert "error" not in results
    snapshot = results["snapshot"]
    assert isinstance(snapshot, WeatherSnapshot)
    assert store.state.weather["home"] == snapshot
    assert len(transport.requests) == 1
