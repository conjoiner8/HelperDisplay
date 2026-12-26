"""Tests for the National Rail Darwin adapter: filtering, labels, status, caching,
timeouts, single-flight, key safety and failure isolation."""

from __future__ import annotations

import copy
import json
import logging
import threading
import time
from datetime import datetime, timedelta, timezone

import httpx
import pytest

from helperdisplay.config import validate_config_data
from helperdisplay.providers.http import JsonHttpClient, ProviderError
from helperdisplay.providers.trains_darwin import (
    DEFAULT_LDBWS_BASE_URL,
    LDBWS_USER_AGENT,
    RDM_KEY_ENV,
    TrainService,
    load_rdm_consumer_key,
    parse_station_board,
)
from helperdisplay.state import StateStore

from conftest import load_fixture

FIXED = datetime(2026, 12, 26, 14, 30, 0, tzinfo=timezone.utc)
HUBS = ("VIC", "LBG", "BFR", "CTK", "ZFD", "STP")
BASE_URL = "https://ldbws.example.test/api/20220120"
SECRET = "unit-test-rdm-key-do-not-leak-9f8e7d"
_ENV = object()


def config_with(config_dict, dotted: str, value):
    updated = copy.deepcopy(config_dict)
    parts = dotted.split(".")
    target = updated
    for part in parts[:-1]:
        target = target[int(part)] if isinstance(target, list) else target[part]
    target[parts[-1]] = value
    return validate_config_data(updated)


def parse_services(payload, *, hubs=HUBS, max_departures=10):
    return parse_station_board(payload, hubs=hubs, max_departures=max_departures)


def service(**overrides):
    values = {
        "std": "14:36",
        "etd": "On time",
        "platform": "2",
        "operator": "Southern",
        "operatorCode": "SN",
        "isCancelled": False,
        "serviceID": "SYN-SVC-1",
        "rsid": "SYN-RS-1",
        "destination": [{"locationName": "London Victoria", "crs": "VIC"}],
        "subsequentCallingPoints": [
            {
                "callingPoint": [
                    {
                        "locationName": "Clapham Junction",
                        "crs": "CLJ",
                        "st": "14:50",
                        "et": "14:50",
                        "isCancelled": False,
                    }
                ]
            }
        ],
    }
    values.update(overrides)
    return values


def board(*services, **root):
    payload = {
        "generatedAt": "2026-12-26T14:30:00.0000000Z",
        "crs": "WLT",
        "locationName": "Wallington",
        "trainServices": list(services),
    }
    payload.update(root)
    return payload


# ---------------------------------------------------------------------------
# Fixture-based filtering and normalisation
# ---------------------------------------------------------------------------


def test_wallington_board_filters_non_london_services_and_normalises_rows():
    payload = load_fixture("ldbws_wlt_board.json")
    parsed = parse_services(payload, max_departures=10)

    assert parsed.generated_at == datetime(2026, 12, 26, 14, 30, 30, 123456, tzinfo=timezone.utc)
    assert parsed.raw_service_count == 5
    assert parsed.board_is_truncated is False
    # The 14:30 Epsom service does not call at any central London hub.
    assert [row.scheduled_departure for row in parsed.departures] == [
        "14:36",
        "14:44",
        "14:50",
        "15:02",
    ]

    on_time, delayed, cancelled, delayed_no_time = parsed.departures

    assert on_time.destination_name == "London Victoria"
    assert on_time.destination_crs == "VIC"
    assert on_time.expected_departure_or_status == "On time"
    assert on_time.status_text == "On time"
    assert on_time.platform == "2"
    assert on_time.platform_text == "Plat 2"
    assert on_time.is_cancelled is False
    assert on_time.via_hub is None
    assert on_time.destination_display == "London Victoria"
    assert on_time.matched_hubs == ("VIC",)
    assert on_time.operator == "Southern"
    assert on_time.service_id == "WLT143600"
    assert any(point.crs == "VIC" for point in on_time.calling_points)

    assert delayed.destination_name == "London Bridge"
    assert delayed.destination_crs == "LBG"
    assert delayed.expected_departure_or_status == "Expected 14:47"
    assert delayed.platform is None
    assert delayed.platform_text == "Plat TBC"
    assert delayed.is_cancelled is False
    assert delayed.via_hub is None
    assert delayed.destination_display == "London Bridge"

    assert cancelled.expected_departure_or_status == "Cancelled"
    assert cancelled.status_text == "Cancelled"
    assert cancelled.is_cancelled is True
    assert cancelled.platform == "3"
    assert cancelled.via_hub is None
    assert cancelled.destination_display == "London Victoria"

    assert delayed_no_time.expected_departure_or_status == "Delayed"
    assert delayed_no_time.platform_text == "Plat TBC"
    assert delayed_no_time.is_cancelled is False


def test_default_two_departures_per_station():
    wlt = parse_services(load_fixture("ldbws_wlt_board.json"), max_departures=2)
    csh = parse_services(load_fixture("ldbws_csh_board.json"), max_departures=2)

    assert [row.scheduled_departure for row in wlt.departures] == ["14:36", "14:44"]
    assert [row.scheduled_departure for row in csh.departures] == ["14:39", "14:46"]


def test_carshalton_board_includes_thameslink_through_trains_with_via_hub():
    payload = load_fixture("ldbws_csh_board.json")
    parsed = parse_services(payload, max_departures=10)

    assert parsed.generated_at == datetime(2026, 12, 26, 14, 30, 45, tzinfo=timezone.utc)
    assert parsed.raw_service_count == 6
    assert parsed.board_is_truncated is False
    assert [row.scheduled_departure for row in parsed.departures] == [
        "14:39",
        "14:46",
        "14:54",
        "15:02",
    ]

    victoria, st_albans, luton, cancelled = parsed.departures

    assert victoria.destination_display == "London Victoria"
    assert victoria.via_hub is None
    assert victoria.platform_text == "Plat 1"
    assert victoria.expected_departure_or_status == "On time"
    assert victoria.operator == "Southern"

    assert st_albans.destination_name == "St Albans City"
    assert st_albans.destination_crs == "SAC"
    assert st_albans.expected_departure_or_status == "Expected 14:52"
    assert st_albans.platform == "2"
    assert st_albans.via_hub == "STP"
    assert st_albans.via_hub_name == "St Pancras"
    assert st_albans.destination_display == "St Albans City (via St Pancras)"
    assert st_albans.matched_hubs == ("BFR", "CTK", "ZFD", "STP")
    assert st_albans.operator == "Thameslink"
    assert len(st_albans.calling_points) == 9
    assert [point.crs for point in st_albans.calling_points[:4]] == ["MIJ", "SUU", "WIM", "BFR"]
    assert st_albans.calling_points[-1].crs == "SAC"

    assert luton.destination_name == "Luton"
    assert luton.destination_display == "Luton (via St Pancras)"
    assert luton.platform is None
    assert luton.platform_text == "Plat TBC"
    assert luton.expected_departure_or_status == "On time"

    # Destination itself is a hub, so no "via" label even though the calling
    # points may include other hubs.
    assert cancelled.destination_name == "London Bridge"
    assert cancelled.via_hub is None
    assert cancelled.destination_display == "London Bridge"
    assert cancelled.status_text == "Cancelled"
    assert cancelled.is_cancelled is True


def test_via_uses_last_matching_hub_in_calling_point_order_not_config_order():
    raw = service(
        destination=[{"locationName": "St Albans City", "crs": "SAC"}],
        subsequentCallingPoints=[
            {
                "callingPoint": [
                    {"locationName": "London Blackfriars", "crs": "BFR", "st": "15:10", "et": "15:10"},
                    {"locationName": "London St Pancras International", "crs": "STP", "st": "15:20", "et": "15:20"},
                    {"locationName": "Farringdon", "crs": "ZFD", "st": "15:30", "et": "15:30"},
                    {"locationName": "St Albans City", "crs": "SAC", "st": "16:00", "et": "16:00"},
                ]
            }
        ],
    )
    parsed = parse_services(board(raw), max_departures=1)
    departure = parsed.departures[0]
    assert departure.matched_hubs == ("BFR", "STP", "ZFD")
    assert departure.via_hub == "ZFD"
    assert departure.via_hub_name == "Farringdon"
    assert departure.destination_display == "St Albans City (via Farringdon)"


def test_destination_hub_with_no_calling_points_is_included_without_via():
    raw = service(
        destination=[{"locationName": "London Bridge", "crs": "LBG"}],
        subsequentCallingPoints=None,
    )
    departure = parse_services(board(raw), max_departures=1).departures[0]
    assert departure.destination_crs == "LBG"
    assert departure.matched_hubs == ("LBG",)
    assert departure.via_hub is None
    assert departure.calling_points == ()
    assert departure.destination_display == "London Bridge"


def test_unknown_configured_hub_uses_calling_point_name_for_via_label():
    raw = service(
        destination=[{"locationName": "Elsewhere", "crs": "ELS"}],
        subsequentCallingPoints=[
            {
                "callingPoint": [
                    {"locationName": "Custom Interchange", "crs": "XYZ", "st": "15:00", "et": "15:00"}
                ]
            }
        ],
    )
    departure = parse_services(board(raw), hubs=("XYZ",), max_departures=1).departures[0]
    assert departure.via_hub == "XYZ"
    assert departure.via_hub_name == "Custom Interchange"
    assert departure.destination_display == "Elsewhere (via Custom Interchange)"


def test_custom_hub_filter_changes_which_services_match():
    payload = load_fixture("ldbws_csh_board.json")
    parsed = parse_services(payload, hubs=("VIC",), max_departures=10)
    # With only VIC configured, the Thameslink services and London Bridge
    # service are excluded.
    assert [row.scheduled_departure for row in parsed.departures] == ["14:39"]
    assert parsed.departures[0].destination_display == "London Victoria"


def test_platforms_are_hidden_when_board_marks_them_hidden():
    payload = copy.deepcopy(load_fixture("ldbws_csh_board.json"))
    payload["platformsAreHidden"] = True
    parsed = parse_services(payload, max_departures=10)
    assert parsed.departures
    assert all(row.platform is None for row in parsed.departures)
    assert all(row.platform_text == "Plat TBC" for row in parsed.departures)


def test_truncated_board_flag_is_preserved_for_diagnostics():
    parsed = parse_services(load_fixture("ldbws_csh_truncated.json"), max_departures=10)
    assert parsed.board_is_truncated is True
    assert len(parsed.departures) == 2
    # With truncated calling points the best available hub is still derived.
    assert parsed.departures[1].via_hub == "BFR"


# ---------------------------------------------------------------------------
# Status and platform mapping
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("std", "etd", "expected_status", "expected_cancelled"),
    [
        ("14:36", "On time", "On time", False),
        ("14:36", "on time", "On time", False),
        ("14:36", "", "On time", False),
        ("14:36", None, "On time", False),
        ("14:36", "No report", "On time", False),
        ("14:36", "14:36", "On time", False),
        ("14:36", "14:41", "Expected 14:41", False),
        ("14:36", "9:05", "Expected 09:05", False),
        ("09:00", "9:05", "Expected 09:05", False),
        ("14:36", "Expected 14:45", "Expected 14:45", False),
        ("14:36", "Expected 14:36", "On time", False),
        ("14:36", "Delayed", "Delayed", False),
        ("14:36", "Cancelled", "Cancelled", True),
        ("14:36", "cancelled", "Cancelled", True),
        ("14:36", "something unexpected", "On time", False),
    ],
)
def test_status_mapping(std, etd, expected_status, expected_cancelled):
    raw = service(std=std, etd=etd, isCancelled=False)
    parsed = parse_services(board(raw), max_departures=1)
    departure = parsed.departures[0]
    assert departure.expected_departure_or_status == expected_status
    assert departure.status_text == expected_status
    assert departure.is_cancelled is expected_cancelled


def test_cancellation_flags_and_reason_map_to_cancelled():
    for overrides in (
        {"isCancelled": True, "etd": "On time"},
        {"isCancelled": False, "cancelReason": "A fault on this train", "etd": "14:40"},
        {"isCancelled": False, "etd": "Cancelled"},
    ):
        parsed = parse_services(board(service(**overrides)), max_departures=1)
        departure = parsed.departures[0]
        assert departure.is_cancelled is True
        assert departure.expected_departure_or_status == "Cancelled"
        assert departure.status_text == "Cancelled"


@pytest.mark.parametrize("platform", [None, "", "   ", "TBC", "tbc"])
def test_missing_or_tbc_platform_normalises_to_none(platform):
    parsed = parse_services(board(service(platform=platform)), max_departures=1)
    departure = parsed.departures[0]
    assert departure.platform is None
    assert departure.platform_text == "Plat TBC"


def test_numeric_platform_is_rendered_as_text():
    parsed = parse_services(board(service(platform=2)), max_departures=1)
    assert parsed.departures[0].platform == "2"
    assert parsed.departures[0].platform_text == "Plat 2"


# ---------------------------------------------------------------------------
# Parser tolerance and malformed input
# ---------------------------------------------------------------------------


def test_parser_tolerates_single_objects_and_flat_calling_points():
    raw = service(
        destination={"locationName": "St Albans City", "crs": "SAC"},
        subsequentCallingPoints=[
            {"locationName": "London St Pancras International", "crs": "STP", "st": "15:20", "et": "15:20"}
        ],
    )
    parsed = parse_services(board(raw), max_departures=1)
    departure = parsed.departures[0]
    assert departure.destination_name == "St Albans City"
    assert departure.via_hub == "STP"
    assert [point.crs for point in departure.calling_points] == ["STP"]
    assert departure.destination_display == "St Albans City (via St Pancras)"


def test_parser_tolerates_soap_style_result_wrapper_and_service_wrapper():
    inner = board(service())
    payload = {"GetDepBoardWithDetailsResult": inner}
    parsed = parse_services(payload, max_departures=1)
    assert len(parsed.departures) == 1

    wrapped = copy.deepcopy(inner)
    wrapped["trainServices"] = {"service": wrapped["trainServices"]}
    parsed = parse_services(wrapped, max_departures=1)
    assert len(parsed.departures) == 1

    wrapped_single = copy.deepcopy(inner)
    wrapped_single["trainServices"] = {"service": wrapped_single["trainServices"][0]}
    parsed = parse_services(wrapped_single, max_departures=1)
    assert len(parsed.departures) == 1


def test_parser_tolerates_bare_single_service_object():
    payload = board()
    payload["trainServices"] = service()
    parsed = parse_services(payload, max_departures=1)
    assert len(parsed.departures) == 1
    assert parsed.departures[0].destination_name == "London Victoria"
    assert parsed.raw_service_count == 1


def test_malformed_services_are_skipped_but_valid_rows_kept():
    payload = board(
        "not a service",
        {"etd": "On time", "destination": [{"locationName": "London Victoria", "crs": "VIC"}]},
        {"std": "25:99", "destination": [{"locationName": "London Victoria", "crs": "VIC"}]},
        {"std": "14:40"},  # no destination
        {"std": "14:41", "destination": []},
        service(std="14:44", destination=[{"locationName": "London Victoria", "crs": "VIC"}]),
    )
    parsed = parse_services(payload, max_departures=10)
    assert [row.scheduled_departure for row in parsed.departures] == ["14:44"]
    assert parsed.raw_service_count == 5


def test_missing_train_services_is_an_empty_board():
    parsed = parse_services({"generatedAt": "2026-12-26T14:30:00Z"}, max_departures=2)
    assert parsed.departures == ()
    assert parsed.raw_service_count == 0
    assert parsed.generated_at == datetime(2026, 12, 26, 14, 30, tzinfo=timezone.utc)


def test_generated_at_without_zone_is_treated_as_europe_london():
    parsed_services = parse_services(
        board(service(), generatedAt="2026-07-01T12:00:00"), max_departures=1
    )
    assert parsed_services.generated_at == datetime(2026, 7, 1, 11, 0, tzinfo=timezone.utc)


def test_invalid_generated_at_is_none():
    parsed = parse_services(board(service(), generatedAt="not-a-time"), max_departures=1)
    assert parsed.generated_at is None


@pytest.mark.parametrize(
    "payload",
    [
        None,
        [],
        "board",
        {"trainServices": "nope"},
        {"trainServices": {"unexpected": "shape"}},
    ],
)
def test_invalid_board_responses_raise_sanitised_provider_error(payload):
    with pytest.raises(ProviderError) as error:
        parse_services(payload)
    assert error.value.code == "invalid_response"
    assert error.value.transient is False


def test_soap_fault_maps_to_upstream_fault():
    with pytest.raises(ProviderError) as error:
        parse_services(load_fixture("ldbws_fault.json"))
    assert error.value.code == "upstream_fault"
    assert error.value.transient is False


def test_max_departures_must_be_positive():
    with pytest.raises(ValueError):
        parse_services(board(service()), max_departures=0)


# ---------------------------------------------------------------------------
# Service: requests, key handling, caching
# ---------------------------------------------------------------------------


class TrainRouter:
    """Thread-safe fake LDBWS endpoint."""

    def __init__(self) -> None:
        self.boards = {
            "WLT": load_fixture("ldbws_wlt_board.json"),
            "CSH": load_fixture("ldbws_csh_board.json"),
        }
        self.requests: list[httpx.Request] = []
        self.lock = threading.Lock()
        self.overrides: dict[str, object] = {}
        self.status_overrides: dict[str, httpx.Response] = {}

    def __call__(self, request: httpx.Request) -> httpx.Response:
        crs = request.url.path.rstrip("/").rsplit("/", 1)[-1]
        with self.lock:
            self.requests.append(request)
        override = self.overrides.get(crs)
        if callable(override):
            return override(request)
        if crs in self.status_overrides:
            return self.status_overrides[crs]
        payload = self.boards.get(crs)
        if payload is None:
            return httpx.Response(404, json={"error": "unknown crs"})
        return httpx.Response(200, json=payload)

    def requests_for(self, crs: str) -> list[httpx.Request]:
        with self.lock:
            return [request for request in self.requests if request.url.path.endswith(f"/{crs}")]


def make_trainservice(
    tmp_path,
    router: TrainRouter | None = None,
    *,
    key=_ENV,
    env=None,
    base_url=BASE_URL,
    http_kwargs: dict | None = None,
    **kwargs,
):
    store = StateStore(tmp_path / "state.json")
    store.load()
    fake_router = router or TrainRouter()
    client_options = {"max_attempts": 2, "sleep": lambda _: None, "user_agent": LDBWS_USER_AGENT}
    client_options.update(http_kwargs or {})
    http = JsonHttpClient(transport=httpx.MockTransport(fake_router), **client_options)
    construct: dict = {
        "clock": lambda: FIXED,
        "base_url": base_url,
        "poll_deadline_seconds": 5.0,
    }
    if key is _ENV:
        construct["env"] = {} if env is None else env
    else:
        construct["api_key"] = key
        if env is not None:
            construct["env"] = env
    construct.update(kwargs)
    train_service = TrainService(store, http, **construct)
    return train_service, fake_router, store


def test_poll_stations_requests_one_board_per_enabled_station_with_key_header(
    tmp_path, default_config
):
    train_service, router, store = make_trainservice(tmp_path, key=SECRET)
    assert train_service.configured is True
    assert train_service.base_url == BASE_URL.rstrip("/")

    outcomes = train_service.poll_stations(default_config.trains)

    assert {crs: outcome.status for crs, outcome in outcomes.items()} == {
        "WLT": "updated",
        "CSH": "updated",
    }
    assert len(router.requests) == 2
    for request in router.requests:
        assert request.method == "GET"
        assert request.headers["x-apikey"] == SECRET
        assert request.headers["user-agent"] == LDBWS_USER_AGENT
        assert "python" not in request.headers["user-agent"].lower()
        assert request.url.params["numRows"] == "10"
        assert request.url.params["timeOffset"] == "0"
        assert request.url.params["timeWindow"] == "120"
    assert {request.url.path.rsplit("/", 1)[-1] for request in router.requests} == {"WLT", "CSH"}
    for request in router.requests:
        assert request.url.path.startswith("/api/20220120/GetDepBoardWithDetails/")
        assert request.url.host == "ldbws.example.test"

    assert set(store.state.trains) == {"WLT", "CSH"}
    wlt = store.state.trains["WLT"]
    csh = store.state.trains["CSH"]
    assert wlt.station_label == "Wallington"
    assert wlt.fetched_at == FIXED
    assert wlt.generated_at == datetime(2026, 12, 26, 14, 30, 30, 123456, tzinfo=timezone.utc)
    assert wlt.central_london_crs == HUBS
    assert wlt.max_departures == 2
    assert wlt.raw_service_count == 5
    assert wlt.board_is_truncated is False
    assert [row.destination_display for row in wlt.departures] == [
        "London Victoria",
        "London Bridge",
    ]

    assert csh.station_label == "Carshalton"
    assert csh.max_departures == 2
    assert csh.raw_service_count == 6
    assert [row.destination_display for row in csh.departures] == [
        "London Victoria",
        "St Albans City (via St Pancras)",
    ]
    assert csh.departures[1].platform_text == "Plat 2"
    assert csh.departures[1].expected_departure_or_status == "Expected 14:52"

    data = json.loads(store.path.read_text(encoding="utf-8"))
    assert set(data["trains"]) == {"WLT", "CSH"}
    assert data["trains"]["CSH"]["departures"][1]["via_hub"] == "STP"


def test_default_base_url_is_rail_data_marketplace_product():
    assert DEFAULT_LDBWS_BASE_URL == (
        "https://api1.raildata.org.uk/1010-live-departure-board-dep1_2/LDBWS/api/20220120"
    )
    assert LDBWS_USER_AGENT.startswith("HelperDisplay/")


def test_base_url_can_be_overridden_by_argument_or_environment(tmp_path, default_config):
    service, router, _ = make_trainservice(
        tmp_path, key=SECRET, base_url="https://custom.example.test/ldbws///"
    )
    service.poll_stations(default_config.trains)
    assert all(request.url.host == "custom.example.test" for request in router.requests)
    assert all(
        request.url.path.startswith("/ldbws/GetDepBoardWithDetails/") for request in router.requests
    )

    other_tmp = tmp_path / "env"
    other_tmp.mkdir()
    service, router, _ = make_trainservice(
        other_tmp,
        key=_ENV,
        env={
            RDM_KEY_ENV: SECRET,
            "HELPERDISPLAY_LDBWS_BASE_URL": "https://env.example.test/base",
        },
        base_url=None,
    )
    service.poll_stations(default_config.trains)
    assert all(request.url.host == "env.example.test" for request in router.requests)


def test_env_key_is_read_trimmed_and_never_repr(tmp_path, default_config):
    assert load_rdm_consumer_key({}) is None
    assert load_rdm_consumer_key({RDM_KEY_ENV: "   "}) is None
    assert load_rdm_consumer_key({RDM_KEY_ENV: f"  {SECRET}  "}) == SECRET

    train_service, router, _ = make_trainservice(
        tmp_path, key=_ENV, env={RDM_KEY_ENV: f"  {SECRET}  "}
    )
    assert train_service.configured is True
    assert SECRET not in repr(train_service)
    train_service.poll_stations(default_config.trains)
    assert router.requests
    assert all(request.headers["x-apikey"] == SECRET for request in router.requests)


def test_explicit_key_argument_overrides_environment_and_none_means_unconfigured(
    tmp_path, default_config
):
    env = {RDM_KEY_ENV: "environment-key"}
    explicit, router, _ = make_trainservice(tmp_path / "a", key=SECRET, env=env)
    assert explicit.configured is True
    assert "environment-key" not in repr(explicit)
    explicit.poll_stations(default_config.trains)
    assert all(request.headers["x-apikey"] == SECRET for request in router.requests)

    # An explicit blank key disables trains even if the environment has one.
    disabled, router, _ = make_trainservice(tmp_path / "b", key="", env=env)
    assert disabled.configured is False
    # api_key=None is the default "read from environment" sentinel.
    from_env, _, _ = make_trainservice(tmp_path / "c", key=None, env=env)
    assert from_env.configured is True
    no_env, _, _ = make_trainservice(tmp_path / "d", key=None, env={})
    assert no_env.configured is False


def test_missing_key_is_not_an_error_and_no_request_is_made(tmp_path, default_config):
    train_service, router, store = make_trainservice(tmp_path, key=_ENV, env={})
    assert train_service.configured is False
    outcomes = train_service.poll_stations(default_config.trains)
    assert {outcome.status for outcome in outcomes.values()} == {"not_configured"}
    assert all(outcome.error.code == "not_configured" for outcome in outcomes.values())
    assert all(outcome.snapshot is None for outcome in outcomes.values())
    assert router.requests == []
    assert store.state.trains == {}
    assert not store.path.exists()
    assert SECRET not in repr(train_service)


def test_missing_key_still_reports_disabled_station_as_disabled(tmp_path, config_dict):
    config = config_with(config_dict, "trains.stations.1.enabled", False)
    train_service, router, _ = make_trainservice(tmp_path, key=_ENV, env={})
    outcomes = train_service.poll_stations(config.trains)
    assert outcomes["WLT"].status == "not_configured"
    assert outcomes["CSH"].status == "disabled"
    assert router.requests == []


def test_disabled_station_is_not_polled(tmp_path, config_dict):
    config = config_with(config_dict, "trains.stations.1.enabled", False)
    train_service, router, store = make_trainservice(tmp_path, key=SECRET)
    outcomes = train_service.poll_stations(config.trains)
    assert outcomes["WLT"].status == "updated"
    assert outcomes["CSH"].status == "disabled"
    assert outcomes["CSH"].snapshot is None
    assert len(router.requests) == 1
    assert router.requests[0].url.path.endswith("/WLT")
    assert set(store.state.trains) == {"WLT"}


def test_refresh_station_raises_not_configured_without_key(tmp_path, default_config):
    train_service, router, _ = make_trainservice(tmp_path, key=_ENV, env={})
    station = default_config.trains.stations[0]
    with pytest.raises(ProviderError) as error:
        train_service.refresh_station(station, default_config.trains.central_london_crs)
    assert error.value.code == "not_configured"
    assert router.requests == []


def test_state_reload_restores_last_good_boards_and_health_timestamp(tmp_path, default_config):
    train_service, _, store = make_trainservice(tmp_path, key=SECRET)
    train_service.poll_stations(default_config.trains)

    reopened = StateStore(store.path)
    reopened.load()
    assert reopened.issues == ()
    restarted = TrainService(
        reopened,
        JsonHttpClient(transport=httpx.MockTransport(TrainRouter())),
        api_key=SECRET,
        base_url=BASE_URL,
    )
    health = restarted.health("CSH")
    assert health.last_success_at == FIXED
    assert reopened.state.trains["CSH"].departures[1].destination_display == (
        "St Albans City (via St Pancras)"
    )


def test_custom_hub_filter_and_departure_count_are_stored_in_snapshot(tmp_path, config_dict):
    updated = copy.deepcopy(config_dict)
    updated["trains"]["central_london_crs"] = ["VIC"]
    updated["trains"]["stations"][1]["max_departures"] = 1
    config = validate_config_data(updated)
    train_service, _, store = make_trainservice(tmp_path, key=SECRET)
    outcomes = train_service.poll_stations(config.trains)
    assert outcomes["CSH"].status == "updated"
    snapshot = store.state.trains["CSH"]
    assert snapshot.central_london_crs == ("VIC",)
    assert snapshot.max_departures == 1
    assert [row.scheduled_departure for row in snapshot.departures] == ["14:39"]
    assert snapshot.matches_filter(hubs=("VIC",), max_departures=1) is True
    assert snapshot.matches_filter(hubs=("VIC", "LBG"), max_departures=1) is False
    assert snapshot.matches_filter(hubs=("VIC",), max_departures=2) is False


def test_empty_train_services_is_a_successful_empty_board(tmp_path, config_dict):
    config = config_with(config_dict, "trains.stations.1.enabled", False)
    router = TrainRouter()
    router.overrides["WLT"] = lambda request: httpx.Response(
        200, json={"generatedAt": "2026-12-26T14:30:00Z", "crs": "WLT", "trainServices": []}
    )
    train_service, _, store = make_trainservice(tmp_path, router, key=SECRET)
    outcomes = train_service.poll_stations(config.trains)
    assert outcomes["WLT"].status == "updated"
    wlt = store.state.trains["WLT"]
    assert wlt.departures == ()
    assert wlt.raw_service_count == 0
    assert wlt.fetched_at == FIXED


# ---------------------------------------------------------------------------
# Service: failure isolation, caching and freshness
# ---------------------------------------------------------------------------


def test_station_errors_are_isolated_and_keep_other_station_live(tmp_path, default_config):
    now = {"value": FIXED}
    train_service, router, store = make_trainservice(
        tmp_path, key=SECRET, clock=lambda: now["value"]
    )
    first = train_service.poll_stations(default_config.trains)
    assert {outcome.status for outcome in first.values()} == {"updated"}
    wlt_before = store.state.trains["WLT"]

    router.status_overrides["CSH"] = httpx.Response(503)
    later = FIXED + timedelta(seconds=60)
    now["value"] = later
    outcomes = train_service.poll_stations(default_config.trains)

    assert outcomes["WLT"].status == "updated"
    assert outcomes["WLT"].snapshot.fetched_at == later
    assert store.state.trains["WLT"].fetched_at == later
    assert store.state.trains["WLT"] != wlt_before

    assert outcomes["CSH"].status == "error"
    assert outcomes["CSH"].error.code == "upstream_unavailable"
    assert outcomes["CSH"].snapshot.fetched_at == FIXED
    # Last-good CSH board is preserved, not blanked, on a failed poll.
    assert store.state.trains["CSH"].fetched_at == FIXED
    assert store.state.trains["CSH"].departures[1].destination_display == (
        "St Albans City (via St Pancras)"
    )
    assert train_service.health("WLT").consecutive_failures == 0
    assert train_service.health("CSH").consecutive_failures == 1
    assert train_service.health("CSH").last_error_code == "upstream_unavailable"
    # Only CSH was retried (two attempts); WLT was requested once this poll.
    assert len(router.requests_for("WLT")) == 2
    assert len(router.requests_for("CSH")) == 3


@pytest.mark.parametrize(("status", "code"), [(401, "unauthorized"), (403, "forbidden")])
def test_auth_failures_are_not_retried_and_do_not_leak_key(
    tmp_path, default_config, caplog, status, code
):
    router = TrainRouter()
    router.status_overrides["WLT"] = httpx.Response(status, text=f"bad key {SECRET}")
    router.status_overrides["CSH"] = httpx.Response(status, text=f"bad key {SECRET}")
    train_service, _, store = make_trainservice(tmp_path, router, key=SECRET)
    with caplog.at_level(logging.DEBUG):
        outcomes = train_service.poll_stations(default_config.trains)

    assert {outcome.status for outcome in outcomes.values()} == {"error"}
    for outcome in outcomes.values():
        assert outcome.error.code == code
        assert outcome.error.status_code == status
        assert outcome.error.transient is False
        assert SECRET not in str(outcome.error)
        assert SECRET not in repr(outcome)
        assert train_service.health(outcome.crs).last_error_code == code
        assert SECRET not in (train_service.health(outcome.crs).last_error or "")
    # Two stations, one non-retried request each.
    assert len(router.requests) == 2
    assert store.state.trains == {}
    assert SECRET not in caplog.text
    assert SECRET not in repr(train_service)
    if store.path.exists():
        assert SECRET not in store.path.read_text(encoding="utf-8")


def test_successful_state_and_logs_never_contain_the_key(tmp_path, default_config, caplog):
    with caplog.at_level(logging.DEBUG):
        train_service, router, store = make_trainservice(tmp_path, key=SECRET)
        train_service.poll_stations(default_config.trains)

    state_text = store.path.read_text(encoding="utf-8")
    assert SECRET not in state_text
    assert SECRET not in caplog.text
    assert SECRET not in repr(train_service)
    for request in router.requests:
        assert request.headers["x-apikey"] == SECRET
    # Nothing key-like is written anywhere in the state directory.
    for path in tmp_path.iterdir():
        if path.is_file():
            assert SECRET not in path.read_text(encoding="utf-8", errors="ignore")


def test_http_timeout_is_reported_per_station_and_keeps_last_good(tmp_path, default_config):
    train_service, router, store = make_trainservice(tmp_path, key=SECRET)
    train_service.poll_stations(default_config.trains)

    def timing_out(request):
        raise httpx.ReadTimeout("simulated")

    router.overrides["CSH"] = timing_out
    outcomes = train_service.poll_stations(default_config.trains)
    assert outcomes["WLT"].status == "updated"
    assert outcomes["CSH"].status == "error"
    assert outcomes["CSH"].error.code == "timeout"
    assert outcomes["CSH"].error.transient is True
    assert store.state.trains["CSH"].fetched_at == FIXED
    assert len(router.requests_for("CSH")) == 3  # initial + two attempts


def test_invalid_json_and_faults_are_errors(tmp_path, default_config):
    train_service, router, _ = make_trainservice(tmp_path, key=SECRET)
    router.overrides["WLT"] = lambda request: httpx.Response(200, text="<html>nope</html>")
    router.overrides["CSH"] = lambda request: httpx.Response(
        200, json=load_fixture("ldbws_fault.json")
    )
    outcomes = train_service.poll_stations(default_config.trains)
    assert outcomes["WLT"].status == "error"
    assert outcomes["WLT"].error.code == "invalid_response"
    assert outcomes["CSH"].status == "error"
    assert outcomes["CSH"].error.code == "upstream_fault"


def test_freshness_window_for_cached_train_boards_is_three_minutes(tmp_path, default_config):
    train_service, _, store = make_trainservice(tmp_path, key=SECRET)
    train_service.poll_stations(default_config.trains)
    snapshot = store.state.trains["WLT"]
    from helperdisplay.state import is_trains_fresh

    assert is_trains_fresh(snapshot, FIXED) is True
    assert is_trains_fresh(snapshot, FIXED + timedelta(minutes=3)) is True
    assert is_trains_fresh(snapshot, FIXED + timedelta(minutes=3, seconds=1)) is False


# ---------------------------------------------------------------------------
# Service: single-flight and poll deadline
# ---------------------------------------------------------------------------


def test_single_flight_per_station_skips_overlapping_poll(tmp_path, config_dict):
    config = config_with(config_dict, "trains.stations.1.enabled", False)
    router = TrainRouter()
    entered = threading.Event()
    release = threading.Event()
    wlt_calls = {"count": 0}

    def blocking_wlt(request):
        wlt_calls["count"] += 1
        entered.set()
        assert release.wait(timeout=5.0)
        return httpx.Response(200, json=router.boards["WLT"])

    router.overrides["WLT"] = blocking_wlt
    train_service, router, store = make_trainservice(tmp_path, router, key=SECRET)
    first_results: dict = {}

    def first_poll():
        first_results["outcomes"] = train_service.poll_stations(config.trains)

    thread = threading.Thread(target=first_poll)
    thread.start()
    assert entered.wait(timeout=2.0)
    try:
        second = train_service.poll_stations(config.trains)
        assert second["WLT"].status == "in_flight"
        assert second["WLT"].error.code == "in_flight"
        assert second["WLT"].snapshot is None
        assert wlt_calls["count"] == 1
        assert train_service.health("WLT").consecutive_failures == 0
    finally:
        release.set()
        thread.join(timeout=3.0)

    assert not thread.is_alive()
    first = first_results["outcomes"]
    assert first["WLT"].status == "updated"
    assert store.state.trains["WLT"].fetched_at == FIXED
    assert wlt_calls["count"] == 1
    assert train_service.health("WLT").consecutive_failures == 0


def test_hard_poll_deadline_returns_timeout_and_ignores_late_requests(tmp_path, config_dict):
    config = config_with(config_dict, "trains.stations.1.enabled", False)
    router = TrainRouter()
    entered = threading.Event()
    release = threading.Event()
    completed = {"count": 0}

    def slow_wlt(request):
        entered.set()
        release.wait(timeout=5.0)
        completed["count"] += 1
        return httpx.Response(200, json=router.boards["WLT"])

    router.overrides["WLT"] = slow_wlt
    train_service, _, store = make_trainservice(
        tmp_path,
        router,
        key=SECRET,
        http_kwargs={"max_attempts": 1},
        poll_deadline_seconds=0.15,
    )
    started = time.monotonic()
    outcomes = train_service.poll_stations(config.trains)
    elapsed = time.monotonic() - started
    try:
        assert outcomes["WLT"].status == "error"
        assert outcomes["WLT"].error.code == "timeout"
        assert "deadline" in outcomes["WLT"].error.message
        assert outcomes["WLT"].snapshot is None
        assert train_service.health("WLT").consecutive_failures == 1
        assert elapsed < 0.6
    finally:
        release.set()

    # Wait for the abandoned worker to finish so it cannot touch the tmp dir
    # after the test ends. A late result after the deadline is ignored by the
    # poll, though the worker may still persist its board.
    deadline = time.monotonic() + 2.0
    while store.state.trains.get("WLT") is None and time.monotonic() < deadline:
        time.sleep(0.01)
    assert completed["count"] == 1


def test_deadline_seconds_argument_is_validated_and_respected(tmp_path, config_dict):
    config = config_with(config_dict, "trains.stations.1.enabled", False)
    train_service, _, _ = make_trainservice(tmp_path, key=SECRET)
    with pytest.raises(ValueError):
        train_service.poll_stations(config.trains, deadline_seconds=0)
    with pytest.raises(ValueError):
        train_service.poll_stations(config.trains, deadline_seconds=-1)
    with pytest.raises(ValueError):
        make_trainservice(tmp_path / "nested", key=SECRET, poll_deadline_seconds=0)
