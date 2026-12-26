"""Open-Meteo weather provider with last-good caching and capped backoff.

Weather refreshes always use coordinates: either manual latitude/longitude
from config, or coordinates resolved from the cached postcode lookup. This
module never calls the postcode geocoder and never sends a postcode to
Open-Meteo.
"""

from __future__ import annotations

import logging
import math
import threading
from collections.abc import Callable, Mapping
from dataclasses import dataclass, replace
from datetime import datetime, timedelta, timezone
from typing import Any, Literal

from ..config import Config, WeatherLocation
from ..state import (
    Coordinates,
    StateError,
    StateStore,
    WeatherSnapshot,
    age_of,
    is_weather_fresh,
    weather_refresh_due,
)
from .http import JsonHttpClient, ProviderError

logger = logging.getLogger(__name__)

OPEN_METEO_BASE_URL = "https://api.open-meteo.com/v1/forecast"
DEFAULT_RETRY_BASE_SECONDS = 60.0
DEFAULT_RETRY_CAP_SECONDS = 900.0

WeatherOutcomeStatus = Literal[
    "updated",
    "error",
    "unresolved",
    "skipped_in_flight",
    "skipped_backoff",
    "not_due",
]


@dataclass(frozen=True)
class WeatherRefreshOutcome:
    location_id: str
    status: WeatherOutcomeStatus
    snapshot: WeatherSnapshot | None = None
    error: ProviderError | None = None


@dataclass(frozen=True)
class WeatherHealth:
    last_attempt_at: datetime | None = None
    last_success_at: datetime | None = None
    last_error: str | None = None
    last_error_code: str | None = None
    consecutive_failures: int = 0
    next_retry_at: datetime | None = None


def _now_utc(value: datetime | None, clock: Callable[[], datetime]) -> datetime:
    current = value if value is not None else clock()
    if current.tzinfo is None or current.utcoffset() is None:
        raise ValueError("now must be timezone-aware")
    return current.astimezone(timezone.utc)


def _number(value: Any, name: str) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ProviderError("invalid_response", f"Open-Meteo {name} was not a number", transient=False)
    result = float(value)
    if not math.isfinite(result):
        raise ProviderError("invalid_response", f"Open-Meteo {name} was not finite", transient=False)
    return result


def _weather_code(value: Any) -> int:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ProviderError("invalid_response", "Open-Meteo weather_code was not a number", transient=False)
    number = float(value)
    if not math.isfinite(number) or not number.is_integer():
        raise ProviderError("invalid_response", "Open-Meteo weather_code was not an integer", transient=False)
    return int(number)


def _rain_probability(value: Any) -> int | None:
    if value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ProviderError(
            "invalid_response",
            "Open-Meteo precipitation_probability_max was not a number",
            transient=False,
        )
    number = float(value)
    if not math.isfinite(number) or not 0 <= number <= 100:
        raise ProviderError(
            "invalid_response",
            "Open-Meteo precipitation_probability_max was out of range",
            transient=False,
        )
    return int(round(number))


def _first(values: Any, name: str) -> Any:
    if not isinstance(values, list) or not values:
        raise ProviderError("invalid_response", f"Open-Meteo daily {name} was missing", transient=False)
    return values[0]


def parse_weather_response(
    payload: Any,
    *,
    location_id: str,
    label: str,
    coordinates: Coordinates,
    fetched_at: datetime,
) -> WeatherSnapshot:
    """Convert an Open-Meteo forecast response into a normalised snapshot."""

    if not isinstance(payload, Mapping):
        raise ProviderError("invalid_response", "Open-Meteo response was not an object", transient=False)
    current = payload.get("current")
    daily = payload.get("daily")
    if not isinstance(current, Mapping):
        raise ProviderError("invalid_response", "Open-Meteo response was missing current weather", transient=False)
    if not isinstance(daily, Mapping):
        raise ProviderError("invalid_response", "Open-Meteo response was missing daily weather", transient=False)

    try:
        return WeatherSnapshot(
            location_id=location_id,
            fetched_at=fetched_at,
            current_temp_c=_number(current.get("temperature_2m"), "current temperature_2m"),
            weather_code=_weather_code(current.get("weather_code")),
            high_c=_number(_first(daily.get("temperature_2m_max"), "temperature_2m_max"), "daily high"),
            low_c=_number(_first(daily.get("temperature_2m_min"), "temperature_2m_min"), "daily low"),
            rain_probability_pct=_rain_probability(
                _first(daily.get("precipitation_probability_max"), "precipitation_probability_max")
            ),
            resolved_label=label,
            coordinates=coordinates,
        )
    except ValueError as error:
        raise ProviderError("invalid_response", f"invalid Open-Meteo values: {error}", transient=False) from None


class WeatherService:
    """Fetch and cache weather for the two configured locations."""

    def __init__(
        self,
        state_store: StateStore,
        http: JsonHttpClient | None = None,
        *,
        clock: Callable[[], datetime] | None = None,
        base_url: str = OPEN_METEO_BASE_URL,
        retry_base_seconds: float = DEFAULT_RETRY_BASE_SECONDS,
        retry_cap_seconds: float = DEFAULT_RETRY_CAP_SECONDS,
    ) -> None:
        if retry_base_seconds <= 0 or retry_cap_seconds <= 0:
            raise ValueError("retry delays must be positive")
        if retry_cap_seconds < retry_base_seconds:
            raise ValueError("retry_cap_seconds must be at least retry_base_seconds")
        self._state = state_store
        self._http = http or JsonHttpClient(connect_timeout=3.0, read_timeout=6.0, max_attempts=2)
        self._clock: Callable[[], datetime] = clock or (lambda: datetime.now(timezone.utc))
        self._base_url = base_url
        self._retry_base = float(retry_base_seconds)
        self._retry_cap = float(retry_cap_seconds)

        self._guard = threading.RLock()
        self._locks: dict[str, threading.Lock] = {}
        self._health: dict[str, WeatherHealth] = {}
        for location_id, snapshot in self._state.state.weather.items():
            self._health[location_id] = WeatherHealth(last_success_at=snapshot.fetched_at)

    @property
    def base_url(self) -> str:
        return self._base_url

    def health(self, location_id: str) -> WeatherHealth:
        with self._guard:
            return self._health.get(location_id, WeatherHealth())

    def all_health(self) -> dict[str, WeatherHealth]:
        with self._guard:
            return dict(self._health)

    def _location_lock(self, location_id: str) -> threading.Lock:
        with self._guard:
            lock = self._locks.get(location_id)
            if lock is None:
                lock = threading.Lock()
                self._locks[location_id] = lock
            return lock

    def _record_success(self, location_id: str, now: datetime) -> None:
        with self._guard:
            self._health[location_id] = WeatherHealth(
                last_attempt_at=now,
                last_success_at=now,
                last_error=None,
                last_error_code=None,
                consecutive_failures=0,
                next_retry_at=None,
            )

    def _record_failure(self, location_id: str, now: datetime, error: ProviderError) -> None:
        with self._guard:
            previous = self._health.get(location_id, WeatherHealth())
            if error.code == "location_unresolved":
                # No tight retry; the next explicit save/reload or boot
                # re-resolves the postcode (a cached coordinate is used if one
                # becomes available later).
                self._health[location_id] = replace(
                    previous,
                    last_attempt_at=None,
                    last_error=error.message,
                    last_error_code=error.code,
                    next_retry_at=None,
                )
                return
            failures = previous.consecutive_failures + 1
            delay = min(self._retry_cap, self._retry_base * (2 ** (failures - 1)))
            self._health[location_id] = replace(
                previous,
                last_attempt_at=now,
                last_error=error.message,
                last_error_code=error.code,
                consecutive_failures=failures,
                next_retry_at=now + timedelta(seconds=delay),
            )

    def _expected_coordinates(self, location: WeatherLocation) -> Coordinates:
        if location.postcode is not None:
            entry = self._state.state.geocoding.get(location.postcode)
            if entry is None:
                raise ProviderError(
                    "location_unresolved",
                    f"weather location '{location.label}' has no resolved coordinates",
                    transient=False,
                )
            return entry.coordinates
        assert location.latitude is not None and location.longitude is not None
        return Coordinates(location.latitude, location.longitude)

    def _snapshot_matches(self, snapshot: WeatherSnapshot | None, coordinates: Coordinates) -> bool:
        return snapshot is not None and snapshot.coordinates.close_to(coordinates)

    def refresh_location(
        self,
        location_id: str,
        location: WeatherLocation,
        *,
        now: datetime | None = None,
    ) -> WeatherSnapshot:
        """Fetch weather for one location, ignoring schedule and backoff.

        Raises ``ProviderError`` on any failure; the previous snapshot remains
        in the state store.
        """

        current = _now_utc(now, self._clock)
        lock = self._location_lock(location_id)
        if not lock.acquire(blocking=False):
            raise ProviderError(
                "in_flight", "a weather request is already in progress", transient=True
            )
        try:
            try:
                coordinates = self._expected_coordinates(location)
            except ProviderError as error:
                self._record_failure(location_id, current, error)
                raise
            params = {
                "latitude": f"{coordinates.latitude:.6f}",
                "longitude": f"{coordinates.longitude:.6f}",
                "current": "temperature_2m,weather_code",
                "daily": "temperature_2m_max,temperature_2m_min,precipitation_probability_max",
                "timezone": "Europe/London",
                "forecast_days": "1",
                "temperature_unit": "celsius",
            }
            try:
                payload = self._http.get_json(self._base_url, params=params)
                snapshot = parse_weather_response(
                    payload,
                    location_id=location_id,
                    label=location.label,
                    coordinates=coordinates,
                    fetched_at=current,
                )
                self._state.put_weather(snapshot)
            except ProviderError as error:
                self._record_failure(location_id, current, error)
                raise
            except StateError as error:
                failure = ProviderError(
                    "state_error", f"could not persist weather data: {error}", transient=True
                )
                self._record_failure(location_id, current, failure)
                raise failure from None
            self._record_success(location_id, current)
            return snapshot
        finally:
            lock.release()

    def _outcome_from_refresh(
        self, location_id: str, location: WeatherLocation, current: datetime
    ) -> WeatherRefreshOutcome:
        try:
            snapshot = self.refresh_location(location_id, location, now=current)
        except ProviderError as error:
            status: WeatherOutcomeStatus
            if error.code == "in_flight":
                status = "skipped_in_flight"
            elif error.code == "location_unresolved":
                status = "unresolved"
            else:
                status = "error"
            return WeatherRefreshOutcome(
                location_id=location_id,
                status=status,
                snapshot=self._state.state.weather.get(location_id),
                error=error,
            )
        return WeatherRefreshOutcome(location_id=location_id, status="updated", snapshot=snapshot)

    def refresh_all(
        self, config: Config, *, now: datetime | None = None
    ) -> dict[str, WeatherRefreshOutcome]:
        """Refresh both locations immediately (boot and config save/reload)."""

        current = _now_utc(now, self._clock)
        locations = (
            ("home", config.weather.locations.home),
            ("central_london", config.weather.locations.central_london),
        )
        return {
            location_id: self._outcome_from_refresh(location_id, location, current)
            for location_id, location in locations
        }

    def refresh_due(
        self, config: Config, *, now: datetime | None = None
    ) -> dict[str, WeatherRefreshOutcome]:
        """Refresh locations whose refresh interval or retry time has arrived."""

        current = _now_utc(now, self._clock)
        outcomes: dict[str, WeatherRefreshOutcome] = {}
        locations = (
            ("home", config.weather.locations.home),
            ("central_london", config.weather.locations.central_london),
        )
        for location_id, location in locations:
            existing = self._state.state.weather.get(location_id)
            try:
                coordinates = self._expected_coordinates(location)
            except ProviderError as error:
                outcomes[location_id] = WeatherRefreshOutcome(
                    location_id=location_id, status="unresolved", snapshot=existing, error=error
                )
                continue
            if self._snapshot_matches(existing, coordinates) and not weather_refresh_due(
                existing, current, config.weather.refresh_minutes
            ):
                outcomes[location_id] = WeatherRefreshOutcome(
                    location_id=location_id, status="not_due", snapshot=existing
                )
                continue
            health = self.health(location_id)
            if health.next_retry_at is not None and current < health.next_retry_at:
                outcomes[location_id] = WeatherRefreshOutcome(
                    location_id=location_id, status="skipped_backoff", snapshot=existing
                )
                continue
            outcomes[location_id] = self._outcome_from_refresh(location_id, location, current)
        return outcomes

    def seconds_until_due(self, config: Config, *, now: datetime | None = None) -> float | None:
        """Seconds until the next scheduled weather attempt, or None if blocked."""

        current = _now_utc(now, self._clock)
        delays: list[float] = []
        locations = (
            ("home", config.weather.locations.home),
            ("central_london", config.weather.locations.central_london),
        )
        for location_id, location in locations:
            try:
                coordinates = self._expected_coordinates(location)
            except ProviderError:
                continue
            existing = self._state.state.weather.get(location_id)
            if self._snapshot_matches(existing, coordinates) and existing is not None:
                due_at = existing.fetched_at + timedelta(minutes=config.weather.refresh_minutes)
                delay = max(0.0, (due_at - current).total_seconds())
            else:
                delay = 0.0
            health = self.health(location_id)
            if health.next_retry_at is not None:
                retry_delay = max(0.0, (health.next_retry_at - current).total_seconds())
                delay = max(delay, retry_delay)
            delays.append(delay)
        if not delays:
            return None
        return min(delays)

    def freshness(self, location_id: str, *, now: datetime | None = None) -> bool:
        current = _now_utc(now, self._clock)
        snapshot = self._state.state.weather.get(location_id)
        return snapshot is not None and is_weather_fresh(snapshot, current)
