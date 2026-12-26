"""Shared HTTP helper for data providers: timeouts, bounded retries, no secrets in errors."""

from __future__ import annotations

import time
from collections.abc import Callable, Mapping
from typing import Any

import httpx


class ProviderError(Exception):
    """A sanitised provider failure suitable for status displays and logs.

    Messages never include request headers, secrets or upstream response
    bodies. ``code`` is stable for tests and status handling; ``transient``
    says whether a later scheduled attempt may succeed without a code change.
    """

    def __init__(
        self,
        code: str,
        message: str,
        *,
        transient: bool = False,
        status_code: int | None = None,
    ) -> None:
        self.code = code
        self.message = message
        self.transient = transient
        self.status_code = status_code
        super().__init__(message)

    def __repr__(self) -> str:
        return (
            f"ProviderError(code={self.code!r}, message={self.message!r}, "
            f"transient={self.transient!r}, status_code={self.status_code!r})"
        )


def describe_http_error(status_code: int) -> ProviderError:
    """Map an HTTP status to a short, non-sensitive error."""

    if status_code == 401:
        return ProviderError(
            "unauthorized",
            "upstream rejected the credentials (HTTP 401)",
            transient=False,
            status_code=status_code,
        )
    if status_code == 403:
        return ProviderError(
            "forbidden",
            "upstream refused access (HTTP 403); check the subscription/credentials",
            transient=False,
            status_code=status_code,
        )
    if status_code == 404:
        return ProviderError("not_found", "upstream returned HTTP 404", transient=False, status_code=404)
    if status_code in (408, 425):
        return ProviderError(
            "timeout",
            f"upstream asked the client to retry (HTTP {status_code})",
            transient=True,
            status_code=status_code,
        )
    if status_code == 429:
        return ProviderError(
            "rate_limited",
            "upstream rate limit reached (HTTP 429)",
            transient=True,
            status_code=status_code,
        )
    if 500 <= status_code <= 599:
        return ProviderError(
            "upstream_unavailable",
            f"upstream is temporarily unavailable (HTTP {status_code})",
            transient=True,
            status_code=status_code,
        )
    return ProviderError(
        "http_error",
        f"upstream returned HTTP {status_code}",
        transient=False,
        status_code=status_code,
    )


class JsonHttpClient:
    """Small synchronous JSON GET client with explicit timeouts and retries.

    Retries only transient conditions (timeouts, connection failures, HTTP
    408/425/429 and 5xx), with a short capped exponential delay. A ``deadline``
    (a ``time.monotonic`` value) bounds the whole call including retries.
    """

    def __init__(
        self,
        *,
        connect_timeout: float = 3.0,
        read_timeout: float = 5.0,
        max_attempts: int = 2,
        backoff_base: float = 0.25,
        backoff_cap: float = 1.0,
        user_agent: str = "HelperDisplay/0.2 (+https://github.com/helperdisplay)",
        transport: httpx.BaseTransport | None = None,
        sleep: Callable[[float], None] = time.sleep,
        monotonic: Callable[[], float] = time.monotonic,
    ) -> None:
        if connect_timeout <= 0 or read_timeout <= 0:
            raise ValueError("timeouts must be positive")
        if max_attempts < 1:
            raise ValueError("max_attempts must be at least 1")
        if backoff_base < 0 or backoff_cap < 0:
            raise ValueError("backoff values must not be negative")
        self.connect_timeout = float(connect_timeout)
        self.read_timeout = float(read_timeout)
        self.max_attempts = int(max_attempts)
        self.backoff_base = float(backoff_base)
        self.backoff_cap = float(backoff_cap)
        self.user_agent = user_agent
        self._transport = transport
        self._sleep = sleep
        self._monotonic = monotonic

    def get_json(
        self,
        url: str,
        *,
        params: Mapping[str, Any] | None = None,
        headers: Mapping[str, str] | None = None,
        deadline: float | None = None,
        max_attempts: int | None = None,
    ) -> Any:
        attempts = self.max_attempts if max_attempts is None else int(max_attempts)
        if attempts < 1:
            raise ValueError("max_attempts must be at least 1")
        request_headers = {"Accept": "application/json", "User-Agent": self.user_agent}
        if headers:
            request_headers.update(headers)

        last_error: ProviderError | None = None
        for attempt in range(attempts):
            remaining = self._remaining(deadline)
            if remaining is not None and remaining <= 0:
                raise last_error or ProviderError(
                    "timeout", "upstream request deadline exceeded", transient=True
                )
            try:
                return self._attempt(url, params, request_headers, remaining)
            except ProviderError as error:
                last_error = error
                if not error.transient or attempt == attempts - 1:
                    raise
                delay = min(self.backoff_cap, self.backoff_base * (2**attempt))
                remaining = self._remaining(deadline)
                if remaining is not None and delay >= remaining:
                    raise
                if delay > 0:
                    self._sleep(delay)
        raise last_error or ProviderError("http_error", "upstream request failed")  # pragma: no cover

    def _remaining(self, deadline: float | None) -> float | None:
        if deadline is None:
            return None
        return max(0.0, deadline - self._monotonic())

    def _attempt(
        self,
        url: str,
        params: Mapping[str, Any] | None,
        headers: Mapping[str, str],
        remaining: float | None,
    ) -> Any:
        """Perform one HTTP GET and return decoded JSON, or raise ProviderError."""

        connect = self.connect_timeout
        read = self.read_timeout
        if remaining is not None:
            connect = min(connect, remaining)
            read = min(read, remaining)
        timeout = httpx.Timeout(connect=connect, read=read, write=read, pool=connect)
        try:
            with httpx.Client(
                timeout=timeout,
                transport=self._transport,
                follow_redirects=False,
            ) as client:
                response = client.get(url, params=params, headers=headers)
        except httpx.TimeoutException as error:
            raise ProviderError(
                "timeout",
                f"upstream request timed out ({type(error).__name__})",
                transient=True,
            ) from None
        except httpx.HTTPError as error:
            raise ProviderError(
                "network",
                f"could not reach upstream ({type(error).__name__})",
                transient=True,
            ) from None

        status = response.status_code
        if not 200 <= status <= 299:
            raise describe_http_error(status)
        try:
            return response.json()
        except ValueError:
            raise ProviderError(
                "invalid_response",
                "upstream returned a non-JSON response",
                transient=False,
                status_code=status,
            ) from None

