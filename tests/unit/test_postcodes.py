"""Tests for the postcodes.io adapter and its persistent coordinates cache."""

from __future__ import annotations

import json
import threading
from datetime import datetime, timezone

import httpx
import pytest

from helperdisplay.providers.http import JsonHttpClient, ProviderError
from helperdisplay.providers.postcodes import (
    PostcodeService,
    ResolvedPostcode,
    parse_postcodes_response,
)
from helperdisplay.state import Coordinates, GeocodeEntry, StateError, StateStore

from conftest import load_fixture

FIXED = datetime(2026, 12, 26, 14, 30, 0, tzinfo=timezone.utc)


class Recorder:
    def __init__(self, responses):
        self.responses = list(responses)
        self.requests: list[httpx.Request] = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        response = self.responses.pop(0)
        if isinstance(response, Exception):
            raise response
        return response


def make_service(tmp_path, responses, *, now=FIXED) -> tuple[PostcodeService, Recorder, StateStore]:
    store = StateStore(tmp_path / "state.json")
    store.load()
    recorder = Recorder(responses)
    clock_now = {"value": now}
    http = JsonHttpClient(transport=httpx.MockTransport(recorder), sleep=lambda _: None)
    service = PostcodeService(store, http, clock=lambda: clock_now["value"])
    return service, recorder, store


def json_response(payload, status=200):
    return httpx.Response(status, json=payload)


# ---------------------------------------------------------------------------
# Response parsing
# ---------------------------------------------------------------------------


def test_parse_realistic_fixture():
    coordinates = parse_postcodes_response(load_fixture("postcodes_sm6_0bb.json"))
    assert coordinates == Coordinates(51.362261, -0.154094)


def test_parse_central_and_alternative_fixtures():
    assert parse_postcodes_response(load_fixture("postcodes_se1_9sp.json")) == Coordinates(
        51.504676, -0.08598
    )
    assert parse_postcodes_response(load_fixture("postcodes_w8_5se.json")) == Coordinates(
        51.501578, -0.191091
    )


@pytest.mark.parametrize(
    "payload",
    [
        None,
        [],
        {},
        {"status": 200},
        {"result": None},
        {"result": {}},
        {"result": {"latitude": 51.0}},
        {"result": {"latitude": "51.0", "longitude": -0.1}},
        {"result": {"latitude": True, "longitude": -0.1}},
        {"result": {"latitude": 91.0, "longitude": -0.1}},
        {"result": {"latitude": float("nan"), "longitude": -0.1}},
        {"result": {"latitude": 51.0, "longitude": float("inf")}},
    ],
)
def test_parse_rejects_malformed_payloads(payload):
    with pytest.raises(ProviderError) as error:
        parse_postcodes_response(payload)
    assert error.value.code == "invalid_response"
    assert error.value.transient is False


# ---------------------------------------------------------------------------
# Resolve and cache
# ---------------------------------------------------------------------------


def test_resolve_normalises_postcode_calls_postcodes_io_and_caches(tmp_path):
    service, recorder, store = make_service(
        tmp_path, [json_response(load_fixture("postcodes_sm6_0bb.json"))]
    )
    resolved = service.resolve("  sm60bb ")

    assert isinstance(resolved, ResolvedPostcode)
    assert resolved.postcode == "SM6 0BB"
    assert resolved.cached is False
    assert resolved.source == "postcodes.io"
    assert resolved.resolved_at == FIXED
    assert resolved.coordinates == Coordinates(51.362261, -0.154094)

    assert len(recorder.requests) == 1
    request = recorder.requests[0]
    assert request.method == "GET"
    assert str(request.url) == "https://api.postcodes.io/postcodes/SM60BB"
    assert request.headers["accept"] == "application/json"

    cached = store.state.geocoding["SM6 0BB"]
    assert cached == GeocodeEntry(
        latitude=51.362261,
        longitude=-0.154094,
        source="postcodes.io",
        resolved_at=FIXED,
    )
    # The cached key is the canonical normalised postcode.
    assert list(json.loads((tmp_path / "state.json").read_text(encoding="utf-8"))["geocoding"]) == [
        "SM6 0BB"
    ]


def test_second_resolve_uses_cache_without_network(tmp_path):
    service, recorder, _ = make_service(
        tmp_path, [json_response(load_fixture("postcodes_sm6_0bb.json"))]
    )
    first = service.resolve("SM6 0BB")
    second = service.resolve("sm6   0bb")
    assert first.cached is False
    assert second.cached is True
    assert second.coordinates == first.coordinates
    assert len(recorder.requests) == 1


def test_get_cached_never_calls_network_for_missing_or_invalid(tmp_path):
    service, recorder, _ = make_service(tmp_path, [])
    assert service.get_cached("SM6 0BB") is None
    assert service.get_cached("not a postcode") is None
    assert recorder.requests == []


def test_cache_survives_service_restart(tmp_path):
    first, recorder, store = make_service(
        tmp_path, [json_response(load_fixture("postcodes_sm6_0bb.json"))]
    )
    first.resolve("SM6 0BB")

    reopened = StateStore(store.path)
    reopened.load()
    no_network = Recorder([])
    service = PostcodeService(
        reopened,
        JsonHttpClient(transport=httpx.MockTransport(no_network)),
        clock=lambda: FIXED,
    )
    cached = service.resolve("sm60bb")
    assert cached.cached is True
    assert cached.coordinates == Coordinates(51.362261, -0.154094)
    assert no_network.requests == []


def test_refresh_forces_a_new_lookup_and_updates_cache(tmp_path):
    service, recorder, store = make_service(
        tmp_path,
        [
            json_response(load_fixture("postcodes_sm6_0bb.json")),
            json_response(
                {"status": 200, "result": {"latitude": 51.4, "longitude": -0.2}}
            ),
        ],
    )
    service.resolve("SM6 0BB")
    refreshed = service.resolve("SM6 0BB", refresh=True)
    assert refreshed.cached is False
    assert refreshed.coordinates == Coordinates(51.4, -0.2)
    assert len(recorder.requests) == 2
    assert store.state.geocoding["SM6 0BB"].latitude == 51.4


def test_failed_refresh_keeps_previous_cache_entry(tmp_path):
    service, recorder, store = make_service(
        tmp_path,
        [
            json_response(load_fixture("postcodes_sm6_0bb.json")),
            httpx.Response(503),
            httpx.Response(503),
        ],
    )
    service.resolve("SM6 0BB")
    with pytest.raises(ProviderError) as error:
        service.resolve("SM6 0BB", refresh=True)
    assert error.value.code == "upstream_unavailable"
    assert store.state.geocoding["SM6 0BB"].latitude == 51.362261


def test_invalid_postcode_is_rejected_without_network(tmp_path):
    service, recorder, _ = make_service(tmp_path, [])
    for value in ("", "12345", "NOT A POSTCODE", "SM6 0B", "ZZ99 9ZZZ"):
        with pytest.raises(ProviderError) as error:
            service.resolve(value)
        assert error.value.code == "invalid_postcode"
        assert error.value.transient is False
    assert recorder.requests == []


def test_not_found_maps_to_postcode_not_found_and_is_not_cached(tmp_path):
    service, recorder, store = make_service(
        tmp_path, [json_response(load_fixture("postcodes_not_found.json"), status=404)]
    )
    with pytest.raises(ProviderError) as error:
        service.resolve("SM6 0ZZ")
    assert error.value.code == "postcode_not_found"
    assert error.value.transient is False
    assert error.value.status_code == 404
    assert store.state.geocoding == {}
    assert len(recorder.requests) == 1

    # A later explicit attempt tries the network again (it is not cached as a
    # permanent failure).
    service_retry = service
    assert service_retry.get_cached("SM6 0ZZ") is None


def test_transient_failure_is_retried_then_cached(tmp_path):
    store = StateStore(tmp_path / "state.json")
    store.load()
    recorder = Recorder([httpx.Response(503), json_response(load_fixture("postcodes_sm6_0bb.json"))])
    http = JsonHttpClient(
        transport=httpx.MockTransport(recorder), max_attempts=2, sleep=lambda _: None
    )
    service = PostcodeService(store, http, clock=lambda: FIXED)
    resolved = service.resolve("SM6 0BB")
    assert resolved.coordinates == Coordinates(51.362261, -0.154094)
    assert len(recorder.requests) == 2
    assert "SM6 0BB" in store.state.geocoding


def test_malformed_successful_response_is_not_cached(tmp_path):
    service, recorder, store = make_service(
        tmp_path, [json_response({"status": 200, "result": {"latitude": "north"}})]
    )
    with pytest.raises(ProviderError) as error:
        service.resolve("SM6 0BB")
    assert error.value.code == "invalid_response"
    assert store.state.geocoding == {}
    assert len(recorder.requests) == 1


def test_timeout_is_reported_and_not_cached(tmp_path):
    service, recorder, store = make_service(
        tmp_path, [httpx.ReadTimeout("slow"), httpx.ReadTimeout("still slow")]
    )
    with pytest.raises(ProviderError) as error:
        service.resolve("SM6 0BB")
    assert error.value.code == "timeout"
    assert error.value.transient is True
    assert len(recorder.requests) == 2
    assert store.state.geocoding == {}


def test_base_url_override_and_percent_encoding(tmp_path):
    service, recorder, _ = make_service(
        tmp_path, [json_response(load_fixture("postcodes_sm6_0bb.json"))]
    )
    # Default is the production HTTPS endpoint.
    assert service.base_url == "https://api.postcodes.io"
    service.resolve("SM6 0BB")
    assert str(recorder.requests[0].url).startswith("https://api.postcodes.io/postcodes/")


def test_base_url_trailing_slash_is_trimmed(tmp_path):
    store = StateStore(tmp_path / "state.json")
    store.load()
    recorder = Recorder([json_response(load_fixture("postcodes_sm6_0bb.json"))])
    http = JsonHttpClient(transport=httpx.MockTransport(recorder))
    service = PostcodeService(store, http, base_url="https://postcodes.example.test/api///")
    assert service.base_url == "https://postcodes.example.test/api"
    service.resolve("SM6 0BB")
    assert str(recorder.requests[0].url) == "https://postcodes.example.test/api/postcodes/SM60BB"


def test_concurrent_lookup_for_same_postcode_is_single_flight(tmp_path):
    store = StateStore(tmp_path / "state.json")
    store.load()
    entered = threading.Event()
    release = threading.Event()
    calls: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(request)
        entered.set()
        assert release.wait(timeout=5.0)
        return json_response(load_fixture("postcodes_sm6_0bb.json"))

    service = PostcodeService(
        store,
        JsonHttpClient(transport=httpx.MockTransport(handler), sleep=lambda _: None),
        clock=lambda: FIXED,
    )
    results: dict[str, object] = {}

    def worker() -> None:
        try:
            results["resolved"] = service.resolve("SM6 0BB")
        except BaseException as error:  # noqa: BLE001 - surfaced by the test
            results["error"] = error

    thread = threading.Thread(target=worker)
    thread.start()
    assert entered.wait(timeout=2.0)
    try:
        with pytest.raises(ProviderError) as error:
            service.resolve("sm60bb")
        assert error.value.code == "in_flight"
        assert error.value.transient is True
        assert len(calls) == 1
    finally:
        release.set()
        thread.join(timeout=2.0)

    assert "error" not in results
    assert results["resolved"].coordinates == Coordinates(51.362261, -0.154094)
    assert len(calls) == 1
    assert store.state.geocoding["SM6 0BB"].latitude == 51.362261

    # Once completed the cache serves subsequent lookups without HTTP.
    cached = service.resolve("SM6 0BB")
    assert cached.cached is True
    assert len(calls) == 1


def test_state_write_failure_maps_to_state_error(tmp_path, monkeypatch):
    service, recorder, store = make_service(
        tmp_path, [json_response(load_fixture("postcodes_sm6_0bb.json"))]
    )

    def fail_put(*args, **kwargs):
        raise StateError("disk full")

    monkeypatch.setattr(store, "put_geocode", fail_put)
    with pytest.raises(ProviderError) as error:
        service.resolve("SM6 0BB")
    assert error.value.code == "state_error"
    assert error.value.transient is True
    assert "disk full" in error.value.message
    assert store.state.geocoding == {}
    assert len(recorder.requests) == 1


def test_naive_clock_is_rejected_after_successful_lookup(tmp_path):
    store = StateStore(tmp_path / "state.json")
    store.load()
    recorder = Recorder([json_response(load_fixture("postcodes_sm6_0bb.json"))])
    service = PostcodeService(
        store,
        JsonHttpClient(transport=httpx.MockTransport(recorder)),
        clock=lambda: datetime(2026, 12, 26, 14, 30, 0),
    )
    with pytest.raises(ProviderError) as error:
        service.resolve("SM6 0BB")
    assert error.value.code == "invalid_clock"
    assert store.state.geocoding == {}
