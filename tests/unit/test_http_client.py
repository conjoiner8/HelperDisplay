"""Tests for the shared JSON HTTP client: timeouts, retries, backoff and safety."""

from __future__ import annotations

import json

import httpx
import pytest

from helperdisplay.providers.http import JsonHttpClient, ProviderError, describe_http_error


class FakeClock:
    """Deterministic monotonic clock whose sleep advances time."""

    def __init__(self) -> None:
        self.now = 0.0
        self.sleeps: list[float] = []

    def monotonic(self) -> float:
        return self.now

    def sleep(self, seconds: float) -> None:
        self.sleeps.append(seconds)
        self.now += seconds


def make_client(handler, **kwargs) -> tuple[JsonHttpClient, list[httpx.Request], FakeClock]:
    requests: list[httpx.Request] = []

    def recording_handler(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        return handler(request)

    clock = FakeClock()
    client = JsonHttpClient(
        transport=httpx.MockTransport(recording_handler),
        sleep=clock.sleep,
        monotonic=clock.monotonic,
        **kwargs,
    )
    return client, requests, clock


def test_success_sends_params_headers_and_custom_user_agent():
    client, requests, clock = make_client(
        lambda request: httpx.Response(200, json={"ok": True}),
        user_agent="HelperDisplay-Test/1.0",
    )
    result = client.get_json(
        "https://example.test/board",
        params={"numRows": 10},
        headers={"x-apikey": "test-key-value"},
    )
    assert result == {"ok": True}
    assert len(requests) == 1
    request = requests[0]
    assert str(request.url) == "https://example.test/board?numRows=10"
    assert request.headers["user-agent"] == "HelperDisplay-Test/1.0"
    assert request.headers["accept"] == "application/json"
    assert request.headers["x-apikey"] == "test-key-value"
    assert clock.sleeps == []


def test_transient_500_is_retried_then_succeeds():
    responses = [httpx.Response(503, text="down"), httpx.Response(200, json={"ok": 1})]
    client, requests, clock = make_client(lambda request: responses.pop(0), max_attempts=3)
    assert client.get_json("https://example.test") == {"ok": 1}
    assert len(requests) == 2
    assert clock.sleeps == [0.25]


def test_retries_use_capped_exponential_backoff():
    client, requests, clock = make_client(
        lambda request: httpx.Response(500, text="nope"),
        max_attempts=5,
        backoff_base=0.25,
        backoff_cap=0.75,
    )
    with pytest.raises(ProviderError) as error:
        client.get_json("https://example.test")
    assert error.value.code == "upstream_unavailable"
    assert error.value.transient is True
    assert error.value.status_code == 500
    assert len(requests) == 5
    assert clock.sleeps == [0.25, 0.5, 0.75, 0.75]


def test_429_is_transient_and_retried():
    responses = [httpx.Response(429), httpx.Response(200, json=[])]
    client, requests, _ = make_client(lambda request: responses.pop(0), max_attempts=2)
    assert client.get_json("https://example.test") == []
    assert len(requests) == 2


@pytest.mark.parametrize("status", [408, 425])
def test_retryable_client_status_is_transient_and_retried(status):
    responses = [httpx.Response(status), httpx.Response(200, json={"ok": True})]
    client, requests, clock = make_client(lambda request: responses.pop(0), max_attempts=2)
    assert client.get_json("https://example.test") == {"ok": True}
    assert len(requests) == 2
    assert clock.sleeps == [0.25]
    error = describe_http_error(status)
    assert error.transient is True
    assert error.status_code == status


@pytest.mark.parametrize(
    ("status", "code"),
    [(401, "unauthorized"), (403, "forbidden"), (404, "not_found"), (400, "http_error")],
)
def test_client_errors_are_not_retried(status, code):
    client, requests, clock = make_client(
        lambda request: httpx.Response(status, text="sensitive upstream body"), max_attempts=4
    )
    with pytest.raises(ProviderError) as error:
        client.get_json("https://example.test")
    assert error.value.code == code
    assert error.value.transient is False
    assert error.value.status_code == status
    assert len(requests) == 1
    assert clock.sleeps == []


def test_timeout_is_transient_and_retried():
    def handler(request):
        if len(calls) == 1:
            raise httpx.ReadTimeout("simulated read timeout")
        return httpx.Response(200, json={"ok": True})

    calls: list[int] = []

    def counting_handler(request):
        calls.append(1)
        return handler(request)

    client, requests, clock = make_client(counting_handler, max_attempts=2)
    assert client.get_json("https://example.test") == {"ok": True}
    assert len(requests) == 2
    assert clock.sleeps == [0.25]


def test_network_error_is_sanitised_and_transient():
    def handler(request):
        raise httpx.ConnectError("secret-ish internal detail should not surface")

    client, requests, _ = make_client(handler, max_attempts=2)
    with pytest.raises(ProviderError) as error:
        client.get_json("https://example.test")
    assert error.value.code == "network"
    assert error.value.transient is True
    assert "secret-ish" not in error.value.message
    assert "internal detail" not in error.value.message
    assert len(requests) == 2


def test_connect_timeout_is_reported_as_timeout():
    def handler(request):
        raise httpx.ConnectTimeout("slow connect")

    client, _, _ = make_client(handler, max_attempts=1)
    with pytest.raises(ProviderError) as error:
        client.get_json("https://example.test")
    assert error.value.code == "timeout"
    assert error.value.transient is True


def test_invalid_json_is_not_retried():
    client, requests, clock = make_client(
        lambda request: httpx.Response(200, text="<html>not json</html>"), max_attempts=3
    )
    with pytest.raises(ProviderError) as error:
        client.get_json("https://example.test")
    assert error.value.code == "invalid_response"
    assert error.value.transient is False
    assert len(requests) == 1
    assert clock.sleeps == []


def test_expired_deadline_fails_before_making_a_request():
    client, requests, _ = make_client(lambda request: httpx.Response(200, json={}))
    with pytest.raises(ProviderError) as error:
        client.get_json("https://example.test", deadline=0.0)
    assert error.value.code == "timeout"
    assert error.value.transient is True
    assert requests == []


def test_deadline_bounds_retries_and_backoff():
    clock = FakeClock()
    requests: list[httpx.Request] = []

    def handler(request):
        requests.append(request)
        return httpx.Response(503)

    client = JsonHttpClient(
        transport=httpx.MockTransport(handler),
        sleep=clock.sleep,
        monotonic=clock.monotonic,
        max_attempts=6,
        backoff_base=0.2,
        backoff_cap=5.0,
    )
    with pytest.raises(ProviderError) as error:
        client.get_json("https://example.test", deadline=0.5)
    assert error.value.code == "upstream_unavailable"
    # attempt 1 at t=0, backoff 0.2; attempt 2 at t=0.2, next backoff 0.4 would
    # pass the 0.5 deadline, so it stops without another sleep.
    assert len(requests) == 2
    assert clock.sleeps == [0.2]


def test_deadline_shortens_http_timeout(monkeypatch):
    seen_timeouts: list[httpx.Timeout] = []
    real_client = httpx.Client

    def fake_client(*args, **kwargs):
        timeout = kwargs.get("timeout")
        if isinstance(timeout, httpx.Timeout):
            seen_timeouts.append(timeout)
        return real_client(*args, **kwargs)

    monkeypatch.setattr(httpx, "Client", fake_client)
    clock = FakeClock()
    clock.now = 0.0
    client = JsonHttpClient(
        connect_timeout=3.0,
        read_timeout=5.0,
        transport=httpx.MockTransport(lambda request: httpx.Response(503)),
        sleep=clock.sleep,
        monotonic=clock.monotonic,
        max_attempts=2,
        backoff_base=0.1,
    )
    with pytest.raises(ProviderError):
        client.get_json("https://example.test", deadline=0.5)
    assert seen_timeouts
    first = seen_timeouts[0]
    assert first.connect == pytest.approx(0.5)
    assert first.read == pytest.approx(0.5)
    # Second attempt has even less time left (0.4 s after backoff).
    assert seen_timeouts[1].read == pytest.approx(0.4)


def test_error_never_includes_secret_header_or_response_body():
    secret = "super-secret-rdm-key-value"
    body = json.dumps({"error": f"invalid key {secret}"})

    def handler(request):
        return httpx.Response(401, text=body)

    client, requests, _ = make_client(handler)
    with pytest.raises(ProviderError) as error:
        client.get_json("https://example.test", headers={"x-apikey": secret})
    assert requests[0].headers["x-apikey"] == secret
    message = str(error.value)
    assert secret not in message
    assert body not in message
    assert secret not in repr(error.value)


def test_describe_http_error_maps_5xx_and_unknown_status():
    assert describe_http_error(502).code == "upstream_unavailable"
    assert describe_http_error(502).transient is True
    assert describe_http_error(418).code == "http_error"
    assert describe_http_error(418).transient is False


def test_client_configuration_validation():
    with pytest.raises(ValueError):
        JsonHttpClient(connect_timeout=0)
    with pytest.raises(ValueError):
        JsonHttpClient(read_timeout=-1)
    with pytest.raises(ValueError):
        JsonHttpClient(max_attempts=0)
    with pytest.raises(ValueError):
        JsonHttpClient(backoff_base=-0.1)
    client = JsonHttpClient(transport=httpx.MockTransport(lambda r: httpx.Response(200, json={})))
    with pytest.raises(ValueError):
        client.get_json("https://example.test", max_attempts=0)
