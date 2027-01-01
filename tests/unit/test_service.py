"""Integration-style tests for the data service: resolution, scheduled refresh,
persistence, status and runtime wiring (all upstreams faked in-process)."""

from __future__ import annotations

import copy
import json
import logging
import threading
import time
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import httpx
import pytest

from helperdisplay.config import ConfigStore, validate_config_data
from helperdisplay.providers.http import JsonHttpClient
from helperdisplay.providers.postcodes import PostcodeService
from helperdisplay.providers.service import DataService, build_data_service
from helperdisplay.providers.trains_darwin import (
    LDBWS_USER_AGENT,
    RDM_KEY_ENV,
    NOT_CONFIGURED_MESSAGE,
    TrainService,
)
from helperdisplay.providers.weather_openmeteo import WeatherService
from helperdisplay.state import GeocodeEntry, StateStore

from conftest import load_fixture

FIXED = datetime(2026, 12, 26, 14, 30, 0, tzinfo=timezone.utc)
SECRET = "integration-test-rdm-key-0123456789"
TRAIN_BASE = "https://ldbws.example.test/api/20220120"
POSTCODE_FIXTURES = {
    "SM6XXX": "postcodes_sm6_xxx.json",
    "SE19SP": "postcodes_se1_9sp.json",
    "W85SE": "postcodes_w8_5se.json",
}


def wait_until(predicate, *, timeout: float = 4.0, message: str = "condition not met") -> None:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return
        time.sleep(0.01)
    raise AssertionError(message)


def config_updated(config_dict, mutate):
    updated = copy.deepcopy(config_dict)
    mutate(updated)
    return validate_config_data(updated)


class ServiceNetwork:
    """Fake postcodes.io, Open-Meteo and LDBWS endpoints on one transport."""

    def __init__(self) -> None:
        self.lock = threading.RLock()
        self.requests: list[httpx.Request] = []
        self.postcode_fail = False
        self.weather_fail = False
        self.train_failures: dict[str, object] = {}
        self.extra_postcodes: dict[str, dict] = {}
        self.status_overrides: dict[str, int] = {}

    def __call__(self, request: httpx.Request) -> httpx.Response:
        with self.lock:
            self.requests.append(request)
        host = request.url.host
        if host == "api.postcodes.io":
            if self.postcode_fail:
                return httpx.Response(503)
            compact = request.url.path.rstrip("/").rsplit("/", 1)[-1]
            payload = self.extra_postcodes.get(compact)
            name = POSTCODE_FIXTURES.get(compact)
            if payload is not None:
                return httpx.Response(200, json=payload)
            if name is not None:
                return httpx.Response(200, json=load_fixture(name))
            return httpx.Response(404)
        if host == "api.open-meteo.com":
            if self.weather_fail:
                return httpx.Response(503)
            latitude = float(request.url.params["latitude"])
            if abs(latitude - 51.362261) < 0.02:
                return httpx.Response(200, json=load_fixture("openmeteo_home.json"))
            if abs(latitude - 51.504676) < 0.02 or abs(latitude - 51.501578) < 0.02:
                return httpx.Response(200, json=load_fixture("openmeteo_central.json"))
            return httpx.Response(404)
        if host == "ldbws.example.test":
            crs = request.url.path.rstrip("/").rsplit("/", 1)[-1]
            failure = self.train_failures.get(crs)
            if callable(failure):
                return failure(request)
            if failure is not None:
                return httpx.Response(int(failure))
            if crs == "WLT":
                return httpx.Response(200, json=load_fixture("ldbws_wlt_board.json"))
            if crs == "CSH":
                return httpx.Response(200, json=load_fixture("ldbws_csh_board.json"))
            return httpx.Response(404)
        return httpx.Response(500)

    def requests_to(self, host: str) -> list[httpx.Request]:
        with self.lock:
            return [request for request in self.requests if request.url.host == host]

    def postcode_requests(self) -> list[httpx.Request]:
        return self.requests_to("api.postcodes.io")

    def weather_requests(self) -> list[httpx.Request]:
        return self.requests_to("api.open-meteo.com")

    def train_requests(self, crs: str | None = None) -> list[httpx.Request]:
        requests = self.requests_to("ldbws.example.test")
        if crs is None:
            return requests
        return [request for request in requests if request.url.path.endswith(f"/{crs}")]


def make_world(
    tmp_path,
    config=None,
    *,
    state_path=None,
    network: ServiceNetwork | None = None,
    key: str = SECRET,
    clock_now: dict[str, datetime] | None = None,
    train_poll_seconds: float = 0.05,
    weather_recheck_seconds: float = 0.05,
):
    state_path = state_path or (tmp_path / "state.json")
    store = StateStore(state_path)
    if not store.loaded:
        store.load()
    net = network or ServiceNetwork()
    now = clock_now or {"value": FIXED}

    def clock() -> datetime:
        return now["value"]

    def make_http(**kwargs) -> JsonHttpClient:
        options = {
            "transport": httpx.MockTransport(net),
            "max_attempts": 2,
            "sleep": lambda _: None,
            "connect_timeout": 1.0,
            "read_timeout": 1.0,
        }
        options.update(kwargs)
        return JsonHttpClient(**options)

    postcodes = PostcodeService(store, make_http(), clock=clock)
    weather = WeatherService(store, make_http(), clock=clock)
    trains = TrainService(
        store,
        make_http(user_agent=LDBWS_USER_AGENT),
        clock=clock,
        api_key=key,
        env={},
        base_url=TRAIN_BASE,
        poll_deadline_seconds=1.0,
    )
    status_path = tmp_path / "status.json"
    data = DataService(
        store,
        postcodes,
        weather,
        trains,
        clock=clock,
        train_poll_seconds=train_poll_seconds,
        train_deadline_seconds=1.0,
        weather_recheck_seconds=weather_recheck_seconds,
        status_path=status_path,
    )
    return SimpleNamespace(
        store=store,
        network=net,
        postcodes=postcodes,
        weather=weather,
        trains=trains,
        data=data,
        now=now,
        status_path=status_path,
        state_path=state_path,
    )


# ---------------------------------------------------------------------------
# Boot resolution, fetch and status
# ---------------------------------------------------------------------------


def test_boot_resolves_postcodes_fetches_data_and_writes_status(tmp_path, default_config):
    world = make_world(tmp_path)
    status = world.data.refresh_all(default_config)

    assert len(world.network.postcode_requests()) == 2
    assert {request.url.path.rsplit("/", 1)[-1] for request in world.network.postcode_requests()} == {
        "SM6XXX",
        "SE19SP",
    }
    assert len(world.network.weather_requests()) == 2
    assert len(world.network.train_requests()) == 2
    assert all(
        request.headers["x-apikey"] == SECRET for request in world.network.train_requests()
    )

    state = world.store.state
    assert set(state.geocoding) == {"SM6 XXX", "SE1 9SP"}
    assert set(state.weather) == {"home", "central_london"}
    assert set(state.trains) == {"WLT", "CSH"}

    home = status["weather"]["home"]
    assert home["status"] == "fresh"
    assert home["fresh"] is True
    assert home["resolution"]["status"] == "resolved"
    assert home["resolution"]["postcode"] == "SM6 XXX"
    assert home["snapshot"]["current_temp_c"] == 8.4
    assert home["snapshot"]["resolved_label"] == "Home"
    central = status["weather"]["central_london"]
    assert central["status"] == "fresh"
    assert central["snapshot"]["current_temp_c"] == 10.1
    assert central["snapshot"]["resolved_label"] == "Central London"

    trains = status["trains"]
    assert trains["configured"] is True
    assert trains["source"] == "National Rail"
    assert trains["message"] is None
    assert trains["stations"]["WLT"]["status"] == "live"
    assert trains["stations"]["CSH"]["status"] == "live"
    assert [
        row["destination_display"]
        if "destination_display" in row
        else row["destination_name"]
        for row in trains["stations"]["WLT"]["snapshot"]["departures"]
    ] == ["London Victoria", "London Bridge"]
    csh_rows = trains["stations"]["CSH"]["snapshot"]["departures"]
    assert csh_rows[1]["destination_name"] == "St Albans City"
    assert csh_rows[1]["via_hub"] == "STP"
    assert csh_rows[1]["via_hub_name"] == "St Pancras"

    assert world.status_path.exists()
    on_disk = json.loads(world.status_path.read_text(encoding="utf-8"))
    assert on_disk == status
    assert status["generated_at"] == "2026-12-26T14:30:00Z"

    # No secret in persisted state, status output or status file.
    assert SECRET not in world.state_path.read_text(encoding="utf-8")
    assert SECRET not in world.status_path.read_text(encoding="utf-8")
    assert SECRET not in json.dumps(status)


def test_cached_postcodes_are_reused_on_boot_and_config_saves(tmp_path, default_config):
    first = make_world(tmp_path)
    first.data.refresh_all(default_config)
    resolved_at = first.store.state.geocoding["SM6 XXX"].resolved_at

    second = make_world(tmp_path, state_path=first.state_path)
    status = second.data.refresh_all(default_config)

    assert second.network.postcode_requests() == []
    assert len(second.network.weather_requests()) == 2
    assert len(second.network.train_requests()) == 2
    assert second.store.state.geocoding["SM6 XXX"].resolved_at == resolved_at
    for location_id in ("home", "central_london"):
        assert status["weather"][location_id]["resolution"]["status"] == "cached"
        assert status["weather"][location_id]["status"] == "fresh"

    # An explicit save/reload with the same postcodes also uses the cache and
    # never calls the geocoder.
    second.now["value"] = FIXED + timedelta(minutes=5)
    second.data.refresh_all(default_config)
    assert second.network.postcode_requests() == []
    assert len(second.network.weather_requests()) == 4
    assert second.store.state.weather["home"].fetched_at == FIXED + timedelta(minutes=5)


def test_changed_postcode_resolves_only_the_new_postcode(tmp_path, default_config):
    world = make_world(tmp_path)
    world.data.refresh_all(default_config)

    new_config = config_updated(
        default_config.model_dump(mode="json"),
        lambda data: data["weather"]["locations"].__setitem__(
            "home", {"label": "Kensington Home", "postcode": "W8 5SE"}
        ),
    )
    world.now["value"] = FIXED + timedelta(minutes=5)
    status = world.data.refresh_all(new_config)

    postcode_paths = [
        request.url.path.rsplit("/", 1)[-1] for request in world.network.postcode_requests()
    ]
    assert postcode_paths == ["SM6XXX", "SE19SP", "W85SE"]
    assert len(world.network.weather_requests()) == 4

    state = world.store.state
    assert set(state.geocoding) == {"SM6 XXX", "SE1 9SP", "W8 5SE"}
    home = state.weather["home"]
    assert home.resolved_label == "Kensington Home"
    assert home.coordinates.latitude == pytest.approx(51.501578)
    assert home.coordinates.longitude == pytest.approx(-0.191091)
    assert home.fetched_at == FIXED + timedelta(minutes=5)

    payload = status["weather"]["home"]
    assert payload["status"] == "fresh"
    assert payload["resolution"]["postcode"] == "W8 5SE"
    assert payload["resolution"]["status"] == "resolved"
    assert payload["snapshot"]["resolved_label"] == "Kensington Home"
    assert payload["snapshot"]["coordinates"] == {
        "latitude": 51.501578,
        "longitude": -0.191091,
    }


def test_failed_lookup_without_cache_is_unresolved_and_retried_only_on_save(tmp_path, default_config):
    world = make_world(tmp_path)
    world.network.postcode_fail = True

    status = world.data.refresh_all(default_config)

    # Two lookup attempts per location (one retry each), no weather call, and
    # trains are unaffected.
    assert len(world.network.postcode_requests()) == 4
    assert world.network.weather_requests() == []
    assert len(world.network.train_requests()) == 2
    assert "SM6 XXX" not in world.store.state.geocoding
    assert world.store.state.weather == {}
    assert set(world.store.state.trains) == {"WLT", "CSH"}

    for location_id in ("home", "central_london"):
        payload = status["weather"][location_id]
        assert payload["status"] == "unresolved"
        assert payload["fresh"] is False
        assert payload["snapshot"] is None
        assert payload["resolution"]["status"] == "unresolved"
        assert payload["resolution"]["coordinates"] is None
        assert payload["resolution"]["error"]
    assert status["trains"]["stations"]["WLT"]["status"] == "live"

    # The scheduled weather tick does not retry an unresolved postcode.
    for minutes in (31, 32, 45):
        world.now["value"] = FIXED + timedelta(minutes=minutes)
        scheduled = world.data.refresh_due(default_config)
        assert scheduled["weather"]["home"]["status"] == "unresolved"
        assert len(world.network.postcode_requests()) == 4
        assert world.network.weather_requests() == []

    # The next explicit save/reload retries, and succeeds once the lookup is up.
    world.network.postcode_fail = False
    world.now["value"] = FIXED + timedelta(minutes=46)
    recovered = world.data.refresh_all(default_config)
    assert len(world.network.postcode_requests()) == 6
    assert len(world.network.weather_requests()) == 2
    assert set(world.store.state.geocoding) == {"SM6 XXX", "SE1 9SP"}
    assert set(world.store.state.weather) == {"home", "central_london"}
    assert recovered["weather"]["home"]["status"] == "fresh"
    assert recovered["weather"]["central_london"]["status"] == "fresh"


def test_forced_postcode_refresh_failure_keeps_cache_and_weather_uses_it(tmp_path, default_config):
    world = make_world(tmp_path)
    world.data.refresh_all(default_config)
    before_geocoding = dict(world.store.state.geocoding)

    world.network.postcode_fail = True
    world.now["value"] = FIXED + timedelta(minutes=5)
    status = world.data.refresh_all(default_config, refresh_postcodes=True)

    assert len(world.network.postcode_requests()) == 6  # 2 + two attempts each
    assert len(world.network.weather_requests()) == 4  # still refreshed from cache
    assert world.store.state.geocoding == before_geocoding
    for location_id in ("home", "central_london"):
        payload = status["weather"][location_id]
        assert payload["status"] == "fresh"
        assert payload["snapshot"] is not None
        assert payload["resolution"]["status"] == "cached"
        assert payload["resolution"]["coordinates"] is not None
        assert payload["resolution"]["error"]

    # A non-forced reload does not call the geocoder at all.
    outcomes = world.data.resolve_locations(default_config, refresh=False)
    assert {outcome.status for outcome in outcomes.values()} == {"cached"}
    assert all(outcome.error is None for outcome in outcomes.values())
    assert len(world.network.postcode_requests()) == 6


def test_manual_coordinate_mode_bypasses_postcode_lookup(tmp_path, config_dict):
    def mutate(data):
        data["weather"]["locations"]["home"] = {
            "label": "Home Manual",
            "latitude": 51.362261,
            "longitude": -0.154094,
        }
        data["weather"]["locations"]["central_london"] = {
            "label": "Central Manual",
            "latitude": 51.504676,
            "longitude": -0.08598,
        }

    config = config_updated(config_dict, mutate)
    world = make_world(tmp_path)
    world.network.postcode_fail = True
    status = world.data.refresh_all(config)

    assert world.network.postcode_requests() == []
    assert len(world.network.weather_requests()) == 2
    assert world.store.state.geocoding == {}
    for location_id, label in (("home", "Home Manual"), ("central_london", "Central Manual")):
        payload = status["weather"][location_id]
        assert payload["mode"] == "coordinates"
        assert payload["postcode"] is None
        assert payload["resolution"]["status"] == "coordinates"
        assert payload["resolution"]["mode"] == "coordinates"
        assert payload["status"] == "fresh"
        assert payload["snapshot"]["resolved_label"] == label
        assert payload["snapshot"]["coordinates"] == {
            "latitude": 51.362261 if location_id == "home" else 51.504676,
            "longitude": -0.154094 if location_id == "home" else -0.08598,
        }


# ---------------------------------------------------------------------------
# Freshness, failures and status details
# ---------------------------------------------------------------------------


def test_status_freshness_boundaries_for_weather_and_trains(tmp_path, default_config):
    world = make_world(tmp_path)
    world.data.refresh_all(default_config)

    at_three_minutes = world.data.status(default_config, now=FIXED + timedelta(minutes=3))
    for crs in ("WLT", "CSH"):
        assert at_three_minutes["trains"]["stations"][crs]["status"] == "live"
        assert at_three_minutes["trains"]["stations"][crs]["fresh"] is True
        assert at_three_minutes["trains"]["stations"][crs]["snapshot"] is not None

    just_stale = world.data.status(default_config, now=FIXED + timedelta(minutes=3, seconds=1))
    for crs in ("WLT", "CSH"):
        payload = just_stale["trains"]["stations"][crs]
        assert payload["status"] == "unavailable"
        assert payload["fresh"] is False
        assert payload["snapshot"] is None
        assert payload["last_success_at"] == "2026-12-26T14:30:00Z"
        assert payload["age_seconds"] == 181
    assert just_stale["weather"]["home"]["status"] == "fresh"
    assert just_stale["weather"]["home"]["snapshot"] is not None

    at_three_hours = world.data.status(default_config, now=FIXED + timedelta(hours=3))
    assert at_three_hours["weather"]["home"]["status"] == "fresh"
    assert at_three_hours["weather"]["home"]["snapshot"] is not None
    assert at_three_hours["trains"]["stations"]["WLT"]["status"] == "unavailable"

    stale_weather = world.data.status(
        default_config, now=FIXED + timedelta(hours=3, seconds=1)
    )
    for location_id in ("home", "central_london"):
        payload = stale_weather["weather"][location_id]
        assert payload["status"] == "unavailable"
        assert payload["fresh"] is False
        assert payload["snapshot"] is None
        assert payload["last_success_at"] == "2026-12-26T14:30:00Z"
        assert payload["age_seconds"] == 10801


def test_weather_status_hides_snapshot_when_coordinates_change_until_refreshed(
    tmp_path, default_config
):
    world = make_world(tmp_path)
    world.data.refresh_all(default_config)
    world.store.put_geocode(
        "W8 5SE", GeocodeEntry(51.501578, -0.191091, "postcodes.io", FIXED)
    )
    new_config = config_updated(
        default_config.model_dump(mode="json"),
        lambda data: data["weather"]["locations"].__setitem__(
            "home", {"label": "Kensington Home", "postcode": "W8 5SE"}
        ),
    )
    status = world.data.status(new_config, now=FIXED + timedelta(minutes=1))

    # The old SM6 weather is not valid for the new coordinates.
    assert status["weather"]["home"]["status"] == "unavailable"
    assert status["weather"]["home"]["fresh"] is False
    assert status["weather"]["home"]["snapshot"] is None
    assert status["weather"]["home"]["resolution"]["postcode"] == "W8 5SE"
    assert status["weather"]["home"]["resolution"]["status"] == "cached"
    # The unaffected location still renders.
    assert status["weather"]["central_london"]["status"] == "fresh"
    assert len(world.network.postcode_requests()) == 2  # status made no lookup


def test_missing_train_key_reports_not_configured_without_crashing(tmp_path, default_config):
    world = make_world(tmp_path, key="")
    status = world.data.refresh_all(default_config)

    assert world.network.postcode_requests()
    assert len(world.network.weather_requests()) == 2
    assert world.network.train_requests() == []
    assert world.store.state.trains == {}
    assert status["weather"]["home"]["status"] == "fresh"

    trains = status["trains"]
    assert trains["configured"] is False
    assert trains["message"] == NOT_CONFIGURED_MESSAGE
    assert "HELPERDISPLAY_RDM_CONSUMER_KEY" in trains["message"]
    for crs in ("WLT", "CSH"):
        station = trains["stations"][crs]
        assert station["status"] == "not_configured"
        assert station["fresh"] is False
        assert station["snapshot"] is None
        assert station["last_error"] == NOT_CONFIGURED_MESSAGE

    outcomes = world.data.refresh_trains(default_config)
    assert {outcome.status for outcome in outcomes.values()} == {"not_configured"}
    assert world.network.train_requests() == []
    assert SECRET not in json.dumps(status)


def test_missing_key_hides_previously_cached_train_boards(tmp_path, default_config):
    first = make_world(tmp_path)
    first.data.refresh_all(default_config)
    assert set(first.store.state.trains) == {"WLT", "CSH"}

    second = make_world(tmp_path, state_path=first.state_path, key="")
    status = second.data.refresh_all(default_config)
    assert second.network.train_requests() == []
    assert status["trains"]["configured"] is False
    for crs in ("WLT", "CSH"):
        assert status["trains"]["stations"][crs]["status"] == "not_configured"
        assert status["trains"]["stations"][crs]["snapshot"] is None
        assert status["trains"]["stations"][crs]["fresh"] is False
    # Cached snapshots remain in state for when a key is installed again; the
    # status layer hides them while unconfigured.
    assert set(second.store.state.trains) == {"WLT", "CSH"}


def test_disabled_station_is_not_polled_and_status_reports_disabled(tmp_path, config_dict):
    config = config_updated(
        config_dict, lambda data: data["trains"]["stations"][1].__setitem__("enabled", False)
    )
    world = make_world(tmp_path)
    status = world.data.refresh_all(config)
    assert len(world.network.train_requests()) == 1
    assert world.network.train_requests("CSH") == []
    assert status["trains"]["stations"]["WLT"]["status"] == "live"
    csh = status["trains"]["stations"]["CSH"]
    assert csh["status"] == "disabled"
    assert csh["enabled"] is False
    assert csh["fresh"] is False
    assert csh["snapshot"] is None
    assert set(world.store.state.trains) == {"WLT"}


def test_last_good_train_board_stays_live_within_three_minutes_then_unavailable(
    tmp_path, default_config
):
    world = make_world(tmp_path)
    world.data.refresh_all(default_config)

    world.network.train_failures["CSH"] = 503
    world.now["value"] = FIXED + timedelta(minutes=1)
    outcomes = world.data.refresh_trains(default_config)
    assert outcomes["WLT"].status == "updated"
    assert outcomes["CSH"].status == "error"
    assert len(world.network.train_requests("CSH")) == 3  # initial + two attempts
    assert world.store.state.trains["CSH"].fetched_at == FIXED

    within_window = world.data.status(default_config)
    wlt = within_window["trains"]["stations"]["WLT"]
    csh = within_window["trains"]["stations"]["CSH"]
    assert wlt["status"] == "live"
    assert wlt["snapshot"]["fetched_at"] == "2026-12-26T14:31:00Z"
    # CSH poll failed 60 s ago? No: its last-good board is 60 s old, so it is
    # still inside the 3-minute window and may remain visible.
    assert csh["status"] == "live"
    assert csh["fresh"] is True
    assert csh["snapshot"]["fetched_at"] == "2026-12-26T14:30:00Z"
    assert csh["last_error_code"] if "last_error_code" in csh else True
    assert csh["last_error"]
    assert csh["consecutive_failures"] == 1

    world.now["value"] = FIXED + timedelta(minutes=3, seconds=1)
    after_window = world.data.status(default_config)
    csh = after_window["trains"]["stations"]["CSH"]
    assert csh["status"] == "unavailable"
    assert csh["fresh"] is False
    assert csh["snapshot"] is None
    assert csh["last_success_at"] == "2026-12-26T14:30:00Z"
    wlt = after_window["trains"]["stations"]["WLT"]
    assert wlt["status"] == "live"
    assert wlt["snapshot"] is not None


def test_refresh_due_refreshes_weather_only_and_updates_status(tmp_path, default_config):
    world = make_world(tmp_path)
    world.data.refresh_all(default_config)
    assert len(world.network.weather_requests()) == 2
    assert len(world.network.train_requests()) == 2

    world.now["value"] = FIXED + timedelta(minutes=10)
    not_due = world.data.refresh_due(default_config)
    assert len(world.network.weather_requests()) == 2
    assert len(world.network.train_requests()) == 2
    assert not_due["weather"]["home"]["last_success_at"] == "2026-12-26T14:30:00Z"

    world.now["value"] = FIXED + timedelta(minutes=30)
    status = world.data.refresh_due(default_config)
    assert len(world.network.weather_requests()) == 4
    assert len(world.network.train_requests()) == 2
    assert status["weather"]["home"]["last_success_at"] == "2026-12-26T15:00:00Z"
    on_disk = json.loads(world.status_path.read_text(encoding="utf-8"))
    assert on_disk == status

    # A failed scheduled weather refresh keeps the last-good snapshot (still
    # inside the 3-hour window) and records backoff/status details.
    world.network.weather_fail = True
    world.now["value"] = FIXED + timedelta(minutes=65)
    failed = world.data.refresh_due(default_config)
    home = failed["weather"]["home"]
    assert home["status"] == "fresh"
    assert home["snapshot"]["fetched_at"] == "2026-12-26T15:00:00Z"
    assert home["last_error"]
    assert home["consecutive_failures"] == 1
    assert home["next_retry_at"] == "2026-12-26T15:36:00Z"
    assert failed["weather"]["central_london"]["consecutive_failures"] == 1
    on_disk = json.loads(world.status_path.read_text(encoding="utf-8"))
    assert on_disk == failed


def test_resolutions_follow_config_without_unnecessary_lookups(tmp_path, default_config):
    world = make_world(tmp_path)
    world.data.refresh_all(default_config)
    postcode_count = len(world.network.postcode_requests())

    new_config = config_updated(
        default_config.model_dump(mode="json"),
        lambda data: data["weather"]["locations"].__setitem__(
            "home", {"label": "New Home", "postcode": "W8 5SE"}
        ),
    )
    before_refresh = world.data.resolutions(new_config)
    assert before_refresh["home"].status == "unresolved"
    assert before_refresh["home"].postcode == "W8 5SE"
    assert before_refresh["home"].coordinates is None
    assert before_refresh["home"].label == "New Home"
    assert before_refresh["central_london"].status == "resolved"
    assert len(world.network.postcode_requests()) == postcode_count

    resolved = world.data.resolve_locations(new_config)
    assert resolved["home"].status == "resolved"
    assert resolved["home"].coordinates.latitude == pytest.approx(51.501578)
    assert resolved["central_london"].status == "cached"
    assert len(world.network.postcode_requests()) == postcode_count + 1

    rename_only = config_updated(
        default_config.model_dump(mode="json"),
        lambda data: data["weather"]["locations"]["home"].__setitem__("label", "Renamed"),
    )
    renamed = world.data.resolve_locations(rename_only)
    assert renamed["home"].label == "Renamed"
    assert renamed["home"].status == "cached"
    assert len(world.network.postcode_requests()) == postcode_count + 1


# ---------------------------------------------------------------------------
# Background runtime
# ---------------------------------------------------------------------------


def test_runtime_boot_config_refresh_and_periodic_train_poll(tmp_path):
    store = ConfigStore(tmp_path / "config.json", watch_interval=0.02)
    store.load()
    assert store.config is not None

    real_now = {"value": datetime.now(timezone.utc)}
    world = make_world(
        tmp_path,
        clock_now=real_now,
        train_poll_seconds=0.12,
        weather_recheck_seconds=0.02,
    )
    world.data.start_runtime(store)
    try:
        wait_until(
            lambda: len(world.store.state.geocoding) == 2
            and len(world.store.state.weather) == 2
            and len(world.store.state.trains) == 2
            and world.status_path.exists(),
            message="boot refresh did not populate state and status",
        )
        assert world.data.runtime_running is True
        assert len(world.network.postcode_requests()) == 2
        assert len(world.network.weather_requests()) == 2
        initial_trains = len(world.network.train_requests())
        assert initial_trains >= 2
        status = json.loads(world.status_path.read_text(encoding="utf-8"))
        assert status["weather"]["home"]["status"] == "fresh"
        assert status["trains"]["stations"]["WLT"]["status"] == "live"

        # A web-style save triggers a fresh weather/train refresh through the
        # runtime listener, while cached postcodes are not looked up again.
        draft = json.loads(json.dumps(store.config.model_dump(mode="json")))
        draft["weather"]["locations"]["home"]["label"] = "Runtime Home"
        store.save(draft)
        wait_until(
            lambda: world.store.state.weather["home"].resolved_label == "Runtime Home"
            and len(world.network.weather_requests()) == 4
            and len(world.network.train_requests("WLT")) >= 2,
            message="config save did not trigger a data refresh",
        )
        assert len(world.network.postcode_requests()) == 2

        # Train polling repeats on the configured cadence; weather does not
        # refetch because its 30-minute interval is not due.
        wait_until(
            lambda: len(world.network.train_requests("WLT")) >= 3,
            message="periodic train poll did not run",
        )
        assert len(world.network.weather_requests()) == 4
        assert len(world.network.postcode_requests()) == 2
        assert world.store.state.weather["home"].resolved_label == "Runtime Home"
        assert SECRET not in world.state_path.read_text(encoding="utf-8")
        assert SECRET not in world.status_path.read_text(encoding="utf-8")
        latest_status = json.loads(world.status_path.read_text(encoding="utf-8"))
        assert latest_status["trains"]["stations"]["WLT"]["status"] == "live"
        assert latest_status["weather"]["home"]["snapshot"]["resolved_label"] == "Runtime Home"
    finally:
        world.data.stop_runtime()

    assert world.data.runtime_running is False

    # The config listener is removed on stop: later saves do nothing.
    counts = (
        len(world.network.weather_requests()),
        len(world.network.train_requests()),
    )
    draft = json.loads(json.dumps(store.config.model_dump(mode="json")))
    draft["weather"]["locations"]["home"]["label"] = "After Stop"
    store.save(draft)
    time.sleep(0.15)
    assert (
        len(world.network.weather_requests()),
        len(world.network.train_requests()),
    ) == counts


def test_runtime_rejects_invalid_lifecycle_use(tmp_path):
    store = ConfigStore(tmp_path / "config.json")
    world = make_world(tmp_path)
    with pytest.raises(RuntimeError):
        world.data.start_runtime(store)
    store.load()
    world.data.start_runtime(store)
    try:
        with pytest.raises(RuntimeError):
            world.data.start_runtime(store)
    finally:
        world.data.stop_runtime()

    # Constructing a DataService with an unloaded StateStore is rejected.
    unloaded = StateStore(tmp_path / "other-state.json")
    with pytest.raises(ValueError):
        DataService(
            unloaded,
            world.postcodes,
            world.weather,
            world.trains,
        )


# ---------------------------------------------------------------------------
# Default live wiring (no network calls in this test)
# ---------------------------------------------------------------------------


def test_build_data_service_wires_providers_and_environment(tmp_path):
    state = StateStore(tmp_path / "state.json")
    assert state.loaded is False
    service = build_data_service(
        state,
        status_path=tmp_path / "status.json",
        env={
            RDM_KEY_ENV: SECRET,
            "HELPERDISPLAY_LDBWS_BASE_URL": "https://example.test/ldbws/",
        },
    )
    assert state.loaded is True
    assert isinstance(service, DataService)
    assert service.postcodes.base_url == "https://api.postcodes.io"
    assert service.weather.base_url == "https://api.open-meteo.com/v1/forecast"
    assert service.trains.configured is True
    assert service.trains.base_url == "https://example.test/ldbws"
    assert SECRET not in repr(service.trains)
    assert not (tmp_path / "state.json").exists()
    assert not (tmp_path / "status.json").exists()

    no_key = build_data_service(StateStore(tmp_path / "state2.json"), env={})
    assert no_key.trains.configured is False

    explicit = build_data_service(
        StateStore(tmp_path / "state3.json"), env={}, train_api_key="explicit-key"
    )
    assert explicit.trains.configured is True
    assert "explicit-key" not in repr(explicit.trains)

    custom_base = build_data_service(
        StateStore(tmp_path / "state4.json"),
        env={"HELPERDISPLAY_LDBWS_BASE_URL": "https://env.example.test/base"},
        train_base_url="https://arg.example.test/base",
    )
    assert custom_base.trains.base_url == "https://arg.example.test/base"
    assert service._align_train_polls is True


def test_data_change_callback_and_boundary_aligned_train_polls(tmp_path):
    world = make_world(tmp_path)
    notifications = threading.Event()
    world.data.set_data_change_callback(notifications.set)
    store = ConfigStore(tmp_path / "config.json", watch_interval=0.02)
    store.load()
    assert store.config is not None

    world.data.refresh_all(store.config)
    assert notifications.is_set()
    notifications.clear()

    world.data.set_data_change_callback(None)
    world.data.refresh_due(store.config)
    assert not notifications.is_set()

    # Train polls target the wall-clock minute minus a few seconds (UTC-based so
    # DST changes never produce a duplicate or skipped poll).
    aligned = DataService(
        world.store,
        world.postcodes,
        world.weather,
        world.trains,
        clock=lambda: FIXED,
        align_train_polls=True,
        train_poll_seconds=60.0,
    )
    assert aligned._align_train_polls is True
    assert aligned._aligned_train_wait(FIXED) == pytest.approx(57.0)  # 14:31:00 - 3 s
    assert aligned._aligned_train_wait(FIXED + timedelta(seconds=58)) == pytest.approx(59.0)
    bst = datetime(2026, 7, 1, 13, 59, 30, tzinfo=timezone(timedelta(hours=1)))  # 12:59:30 UTC
    assert aligned._aligned_train_wait(bst) == pytest.approx(27.0)  # 13:00 UTC - 3 s

    # Short poll cadences keep their monotonic interval (used by fast tests).
    fast = DataService(
        world.store,
        world.postcodes,
        world.weather,
        world.trains,
        clock=lambda: FIXED,
        train_poll_seconds=0.12,
        align_train_polls=True,
    )
    assert fast._align_train_polls is False
