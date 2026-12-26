"""Persistent last-good data snapshots, postcode cache and freshness rules.

The service keeps its non-secret runtime data in a small atomic JSON file
(``state.json`` on the Pi). It contains:

* the postcode -> coordinates cache used by weather refreshes;
* the last good normalised weather snapshot per configured location;
* the last good normalised departure board per station.

Nothing in this module writes secrets, API keys or raw upstream responses.
Malformed entries are ignored individually on load so one bad snapshot cannot
prevent the app from starting; the file is only rewritten on the next update.
"""

from __future__ import annotations

import json
import logging
import math
import os
import tempfile
import threading
from collections.abc import Mapping
from dataclasses import dataclass, field, replace
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import MappingProxyType
from typing import Any

logger = logging.getLogger(__name__)

STATE_SCHEMA_VERSION = 1
STATE_FILE_MODE = 0o640

# Approved freshness windows.
WEATHER_MAX_AGE = timedelta(hours=3)
TRAIN_MAX_AGE = timedelta(minutes=3)

# Config location ids that may appear in weather snapshots.
WEATHER_LOCATION_IDS = ("home", "central_london")


class StateError(ValueError):
    """Raised when state cannot be persisted or decoded."""


# ---------------------------------------------------------------------------
# Validation / conversion helpers
# ---------------------------------------------------------------------------


def _require_aware_utc(value: datetime, name: str) -> datetime:
    if not isinstance(value, datetime) or value.tzinfo is None or value.utcoffset() is None:
        raise ValueError(f"{name} must be a timezone-aware datetime")
    return value.astimezone(timezone.utc)


def _format_dt(value: datetime) -> str:
    return _require_aware_utc(value, "timestamp").isoformat().replace("+00:00", "Z")


def _parse_dt(value: Any, name: str) -> datetime:
    if not isinstance(value, str):
        raise ValueError(f"{name} must be an ISO-8601 timestamp string")
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError as error:
        raise ValueError(f"{name} is not a valid ISO-8601 timestamp: {error}") from None
    if parsed.tzinfo is None or parsed.utcoffset() is None:
        raise ValueError(f"{name} must include a timezone offset")
    return parsed.astimezone(timezone.utc)


def _as_float(value: Any, name: str) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError(f"{name} must be a number")
    result = float(value)
    if not math.isfinite(result):
        raise ValueError(f"{name} must be finite")
    return result


def _as_int(value: Any, name: str) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        raise ValueError(f"{name} must be an integer")
    return value


def _as_str(value: Any, name: str, *, allow_empty: bool = False) -> str:
    if not isinstance(value, str):
        raise ValueError(f"{name} must be a string")
    if not allow_empty and not value.strip():
        raise ValueError(f"{name} must not be empty")
    return value


def _as_optional_str(value: Any, name: str) -> str | None:
    if value is None:
        return None
    return _as_str(value, name)


def _as_bool(value: Any, name: str) -> bool:
    if not isinstance(value, bool):
        raise ValueError(f"{name} must be a boolean")
    return value


def _as_mapping(value: Any, name: str) -> Mapping[str, Any]:
    if not isinstance(value, Mapping):
        raise ValueError(f"{name} must be an object")
    return value


# ---------------------------------------------------------------------------
# Core data models
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class Coordinates:
    latitude: float
    longitude: float

    def __post_init__(self) -> None:
        latitude = _as_float(self.latitude, "latitude")
        longitude = _as_float(self.longitude, "longitude")
        if not -90.0 <= latitude <= 90.0:
            raise ValueError("latitude must be between -90 and 90")
        if not -180.0 <= longitude <= 180.0:
            raise ValueError("longitude must be between -180 and 180")
        object.__setattr__(self, "latitude", latitude)
        object.__setattr__(self, "longitude", longitude)

    def as_dict(self) -> dict[str, float]:
        return {"latitude": self.latitude, "longitude": self.longitude}

    @classmethod
    def from_dict(cls, data: Any) -> "Coordinates":
        mapping = _as_mapping(data, "coordinates")
        return cls(
            latitude=_as_float(mapping.get("latitude"), "coordinates.latitude"),
            longitude=_as_float(mapping.get("longitude"), "coordinates.longitude"),
        )

    def close_to(self, other: "Coordinates", *, tolerance: float = 1e-5) -> bool:
        return (
            abs(self.latitude - other.latitude) <= tolerance
            and abs(self.longitude - other.longitude) <= tolerance
        )


@dataclass(frozen=True)
class GeocodeEntry:
    """Cached coordinates for a normalised postcode."""

    latitude: float
    longitude: float
    source: str
    resolved_at: datetime

    def __post_init__(self) -> None:
        latitude = _as_float(self.latitude, "latitude")
        longitude = _as_float(self.longitude, "longitude")
        Coordinates(latitude=latitude, longitude=longitude)
        object.__setattr__(self, "latitude", latitude)
        object.__setattr__(self, "longitude", longitude)
        object.__setattr__(self, "source", _as_str(self.source, "source"))
        object.__setattr__(self, "resolved_at", _require_aware_utc(self.resolved_at, "resolved_at"))

    @property
    def coordinates(self) -> Coordinates:
        return Coordinates(self.latitude, self.longitude)

    def as_dict(self) -> dict[str, Any]:
        return {
            "latitude": self.latitude,
            "longitude": self.longitude,
            "source": self.source,
            "resolved_at": _format_dt(self.resolved_at),
        }

    @classmethod
    def from_dict(cls, data: Any) -> "GeocodeEntry":
        mapping = _as_mapping(data, "geocode entry")
        return cls(
            latitude=_as_float(mapping.get("latitude"), "latitude"),
            longitude=_as_float(mapping.get("longitude"), "longitude"),
            source=_as_str(mapping.get("source"), "source"),
            resolved_at=_parse_dt(mapping.get("resolved_at"), "resolved_at"),
        )


@dataclass(frozen=True)
class WeatherSnapshot:
    """Last successful weather observation for one configured location."""

    location_id: str
    fetched_at: datetime
    current_temp_c: float
    weather_code: int
    high_c: float
    low_c: float
    rain_probability_pct: int | None
    resolved_label: str
    coordinates: Coordinates

    def __post_init__(self) -> None:
        object.__setattr__(self, "location_id", _as_str(self.location_id, "location_id"))
        object.__setattr__(self, "fetched_at", _require_aware_utc(self.fetched_at, "fetched_at"))
        object.__setattr__(self, "current_temp_c", _as_float(self.current_temp_c, "current_temp_c"))
        object.__setattr__(self, "high_c", _as_float(self.high_c, "high_c"))
        object.__setattr__(self, "low_c", _as_float(self.low_c, "low_c"))
        if not isinstance(self.weather_code, int) or isinstance(self.weather_code, bool):
            raise ValueError("weather_code must be an integer")
        if self.rain_probability_pct is not None:
            rain = _as_int(self.rain_probability_pct, "rain_probability_pct")
            if not 0 <= rain <= 100:
                raise ValueError("rain_probability_pct must be between 0 and 100")
            object.__setattr__(self, "rain_probability_pct", rain)
        object.__setattr__(self, "resolved_label", _as_str(self.resolved_label, "resolved_label"))
        if not isinstance(self.coordinates, Coordinates):
            raise ValueError("coordinates must be a Coordinates instance")

    def as_dict(self) -> dict[str, Any]:
        return {
            "location_id": self.location_id,
            "fetched_at": _format_dt(self.fetched_at),
            "current_temp_c": self.current_temp_c,
            "weather_code": self.weather_code,
            "high_c": self.high_c,
            "low_c": self.low_c,
            "rain_probability_pct": self.rain_probability_pct,
            "resolved_label": self.resolved_label,
            "coordinates": self.coordinates.as_dict(),
        }

    @classmethod
    def from_dict(cls, data: Any) -> "WeatherSnapshot":
        mapping = _as_mapping(data, "weather snapshot")
        rain = mapping.get("rain_probability_pct")
        if rain is not None:
            rain = _as_int(rain, "rain_probability_pct")
        return cls(
            location_id=_as_str(mapping.get("location_id"), "location_id"),
            fetched_at=_parse_dt(mapping.get("fetched_at"), "fetched_at"),
            current_temp_c=_as_float(mapping.get("current_temp_c"), "current_temp_c"),
            weather_code=_as_int(mapping.get("weather_code"), "weather_code"),
            high_c=_as_float(mapping.get("high_c"), "high_c"),
            low_c=_as_float(mapping.get("low_c"), "low_c"),
            rain_probability_pct=rain,
            resolved_label=_as_str(mapping.get("resolved_label"), "resolved_label"),
            coordinates=Coordinates.from_dict(mapping.get("coordinates")),
        )


@dataclass(frozen=True)
class CallingPoint:
    location_name: str
    crs: str
    scheduled_time: str | None = None
    estimated_time: str | None = None
    is_cancelled: bool = False

    def __post_init__(self) -> None:
        object.__setattr__(self, "location_name", _as_str(self.location_name, "location_name"))
        crs = _as_str(self.crs, "crs", allow_empty=True).strip().upper()
        object.__setattr__(self, "crs", crs)
        object.__setattr__(self, "scheduled_time", _as_optional_str(self.scheduled_time, "scheduled_time"))
        object.__setattr__(self, "estimated_time", _as_optional_str(self.estimated_time, "estimated_time"))
        object.__setattr__(self, "is_cancelled", _as_bool(self.is_cancelled, "is_cancelled"))

    def as_dict(self) -> dict[str, Any]:
        return {
            "location_name": self.location_name,
            "crs": self.crs,
            "scheduled_time": self.scheduled_time,
            "estimated_time": self.estimated_time,
            "is_cancelled": self.is_cancelled,
        }

    @classmethod
    def from_dict(cls, data: Any) -> "CallingPoint":
        mapping = _as_mapping(data, "calling point")
        return cls(
            location_name=_as_str(mapping.get("location_name"), "location_name"),
            crs=_as_str(mapping.get("crs"), "crs", allow_empty=True),
            scheduled_time=_as_optional_str(mapping.get("scheduled_time"), "scheduled_time"),
            estimated_time=_as_optional_str(mapping.get("estimated_time"), "estimated_time"),
            is_cancelled=_as_bool(mapping.get("is_cancelled", False), "is_cancelled"),
        )


@dataclass(frozen=True)
class TrainDeparture:
    """One normalised departure row, already filtered to the central hubs."""

    scheduled_departure: str
    expected_departure_or_status: str
    destination_name: str
    destination_crs: str
    platform: str | None
    is_cancelled: bool
    calling_points: tuple[CallingPoint, ...]
    matched_hubs: tuple[str, ...]
    via_hub: str | None
    via_hub_name: str | None
    operator: str | None = None
    service_id: str | None = None

    def __post_init__(self) -> None:
        object.__setattr__(self, "scheduled_departure", _as_str(self.scheduled_departure, "scheduled_departure"))
        object.__setattr__(
            self,
            "expected_departure_or_status",
            _as_str(self.expected_departure_or_status, "expected_departure_or_status"),
        )
        object.__setattr__(self, "destination_name", _as_str(self.destination_name, "destination_name"))
        destination_crs = _as_str(self.destination_crs, "destination_crs", allow_empty=True).strip().upper()
        object.__setattr__(self, "destination_crs", destination_crs)
        platform = self.platform
        if platform is not None:
            if not isinstance(platform, str):
                raise ValueError("platform must be a string")
            platform = platform.strip()
            if not platform or platform.upper() == "TBC":
                platform = None
        object.__setattr__(self, "platform", platform)
        object.__setattr__(self, "is_cancelled", _as_bool(self.is_cancelled, "is_cancelled"))
        calling_points = tuple(self.calling_points)
        for point in calling_points:
            if not isinstance(point, CallingPoint):
                raise ValueError("calling_points must contain CallingPoint values")
        object.__setattr__(self, "calling_points", calling_points)
        matched_hubs = tuple(str(hub).upper() for hub in self.matched_hubs)
        object.__setattr__(self, "matched_hubs", matched_hubs)
        via_hub = self.via_hub.strip().upper() if self.via_hub else None
        object.__setattr__(self, "via_hub", via_hub)
        if self.via_hub_name is not None:
            object.__setattr__(self, "via_hub_name", _as_str(self.via_hub_name, "via_hub_name"))
        if self.operator is not None:
            object.__setattr__(self, "operator", _as_str(self.operator, "operator"))
        if self.service_id is not None:
            object.__setattr__(self, "service_id", _as_str(self.service_id, "service_id"))

    @property
    def status_text(self) -> str:
        return "Cancelled" if self.is_cancelled else self.expected_departure_or_status

    @property
    def platform_text(self) -> str:
        return f"Plat {self.platform}" if self.platform else "Plat TBC"

    @property
    def destination_display(self) -> str:
        if self.via_hub is None:
            return self.destination_name
        hub = self.via_hub_name or self.via_hub
        return f"{self.destination_name} (via {hub})"

    def as_dict(self) -> dict[str, Any]:
        return {
            "scheduled_departure": self.scheduled_departure,
            "expected_departure_or_status": self.expected_departure_or_status,
            "destination_name": self.destination_name,
            "destination_crs": self.destination_crs,
            "platform": self.platform,
            "is_cancelled": self.is_cancelled,
            "operator": self.operator,
            "service_id": self.service_id,
            "via_hub": self.via_hub,
            "via_hub_name": self.via_hub_name,
            "matched_hubs": list(self.matched_hubs),
            "calling_points": [point.as_dict() for point in self.calling_points],
        }

    @classmethod
    def from_dict(cls, data: Any) -> "TrainDeparture":
        mapping = _as_mapping(data, "departure")
        calling = mapping.get("calling_points", [])
        if not isinstance(calling, list):
            raise ValueError("calling_points must be an array")
        matched = mapping.get("matched_hubs", [])
        if not isinstance(matched, list):
            raise ValueError("matched_hubs must be an array")
        return cls(
            scheduled_departure=_as_str(mapping.get("scheduled_departure"), "scheduled_departure"),
            expected_departure_or_status=_as_str(
                mapping.get("expected_departure_or_status"), "expected_departure_or_status"
            ),
            destination_name=_as_str(mapping.get("destination_name"), "destination_name"),
            destination_crs=_as_str(mapping.get("destination_crs"), "destination_crs", allow_empty=True),
            platform=_as_optional_str(mapping.get("platform"), "platform"),
            is_cancelled=_as_bool(mapping.get("is_cancelled", False), "is_cancelled"),
            calling_points=tuple(CallingPoint.from_dict(item) for item in calling),
            matched_hubs=tuple(str(item) for item in matched),
            via_hub=_as_optional_str(mapping.get("via_hub"), "via_hub"),
            via_hub_name=_as_optional_str(mapping.get("via_hub_name"), "via_hub_name"),
            operator=_as_optional_str(mapping.get("operator"), "operator"),
            service_id=_as_optional_str(mapping.get("service_id"), "service_id"),
        )


@dataclass(frozen=True)
class StationDepartures:
    """Last successful, already-filtered board for one configured station."""

    station_crs: str
    station_label: str
    fetched_at: datetime
    generated_at: datetime | None
    departures: tuple[TrainDeparture, ...]
    central_london_crs: tuple[str, ...] = ()
    max_departures: int | None = None
    raw_service_count: int = 0
    board_is_truncated: bool = False

    def __post_init__(self) -> None:
        crs = _as_str(self.station_crs, "station_crs").strip().upper()
        if len(crs) != 3:
            raise ValueError("station_crs must be a three-letter CRS code")
        object.__setattr__(self, "station_crs", crs)
        object.__setattr__(self, "station_label", _as_str(self.station_label, "station_label"))
        object.__setattr__(self, "fetched_at", _require_aware_utc(self.fetched_at, "fetched_at"))
        if self.generated_at is not None:
            object.__setattr__(self, "generated_at", _require_aware_utc(self.generated_at, "generated_at"))
        departures = tuple(self.departures)
        for departure in departures:
            if not isinstance(departure, TrainDeparture):
                raise ValueError("departures must contain TrainDeparture values")
        object.__setattr__(self, "departures", departures)
        hubs = tuple(str(hub).strip().upper() for hub in self.central_london_crs)
        object.__setattr__(self, "central_london_crs", hubs)
        if self.max_departures is not None:
            value = _as_int(self.max_departures, "max_departures")
            if value < 1:
                raise ValueError("max_departures must be at least 1")
            object.__setattr__(self, "max_departures", value)
        raw_count = _as_int(self.raw_service_count, "raw_service_count")
        if raw_count < 0:
            raise ValueError("raw_service_count must not be negative")
        object.__setattr__(self, "raw_service_count", raw_count)
        object.__setattr__(self, "board_is_truncated", _as_bool(self.board_is_truncated, "board_is_truncated"))

    def matches_filter(self, *, hubs: tuple[str, ...] | list[str], max_departures: int) -> bool:
        return self.central_london_crs == tuple(hubs) and self.max_departures == max_departures

    def as_dict(self) -> dict[str, Any]:
        return {
            "station_crs": self.station_crs,
            "station_label": self.station_label,
            "fetched_at": _format_dt(self.fetched_at),
            "generated_at": _format_dt(self.generated_at) if self.generated_at is not None else None,
            "central_london_crs": list(self.central_london_crs),
            "max_departures": self.max_departures,
            "raw_service_count": self.raw_service_count,
            "board_is_truncated": self.board_is_truncated,
            "departures": [departure.as_dict() for departure in self.departures],
        }

    @classmethod
    def from_dict(cls, data: Any) -> "StationDepartures":
        mapping = _as_mapping(data, "station board")
        hubs = mapping.get("central_london_crs", [])
        if not isinstance(hubs, list):
            raise ValueError("central_london_crs must be an array")
        departures = mapping.get("departures", [])
        if not isinstance(departures, list):
            raise ValueError("departures must be an array")
        generated_raw = mapping.get("generated_at")
        generated_at = _parse_dt(generated_raw, "generated_at") if generated_raw is not None else None
        max_departures = mapping.get("max_departures")
        if max_departures is not None:
            max_departures = _as_int(max_departures, "max_departures")
        return cls(
            station_crs=_as_str(mapping.get("station_crs"), "station_crs"),
            station_label=_as_str(mapping.get("station_label"), "station_label"),
            fetched_at=_parse_dt(mapping.get("fetched_at"), "fetched_at"),
            generated_at=generated_at,
            departures=tuple(TrainDeparture.from_dict(item) for item in departures),
            central_london_crs=tuple(str(item) for item in hubs),
            max_departures=max_departures,
            raw_service_count=_as_int(mapping.get("raw_service_count", 0), "raw_service_count"),
            board_is_truncated=_as_bool(mapping.get("board_is_truncated", False), "board_is_truncated"),
        )


def _frozen_map(values: Mapping[str, Any] | None = None) -> Mapping[str, Any]:
    return MappingProxyType(dict(values or {}))


@dataclass(frozen=True)
class State:
    """Immutable view of all persisted runtime data."""

    schema_version: int = STATE_SCHEMA_VERSION
    geocoding: Mapping[str, GeocodeEntry] = field(default_factory=_frozen_map)
    weather: Mapping[str, WeatherSnapshot] = field(default_factory=_frozen_map)
    trains: Mapping[str, StationDepartures] = field(default_factory=_frozen_map)

    def __post_init__(self) -> None:
        if self.schema_version != STATE_SCHEMA_VERSION:
            raise ValueError(f"unsupported state schema_version {self.schema_version!r}")
        object.__setattr__(self, "geocoding", _frozen_map(self.geocoding))
        object.__setattr__(self, "weather", _frozen_map(self.weather))
        object.__setattr__(self, "trains", _frozen_map(self.trains))

    def with_geocode(self, postcode: str, entry: GeocodeEntry) -> "State":
        geocoding = dict(self.geocoding)
        geocoding[postcode] = entry
        return replace(self, geocoding=_frozen_map(geocoding))

    def with_weather(self, snapshot: WeatherSnapshot) -> "State":
        weather = dict(self.weather)
        weather[snapshot.location_id] = snapshot
        return replace(self, weather=_frozen_map(weather))

    def with_station(self, snapshot: StationDepartures) -> "State":
        trains = dict(self.trains)
        trains[snapshot.station_crs] = snapshot
        return replace(self, trains=_frozen_map(trains))


# ---------------------------------------------------------------------------
# Freshness
# ---------------------------------------------------------------------------


def age_of(fetched_at: datetime, now: datetime) -> timedelta:
    """Age of a snapshot, clamped at zero to tolerate minor clock steps."""

    fetched = _require_aware_utc(fetched_at, "fetched_at")
    current = _require_aware_utc(now, "now")
    delta = current - fetched
    return delta if delta > timedelta(0) else timedelta(0)


def is_weather_fresh(snapshot: WeatherSnapshot, now: datetime) -> bool:
    return age_of(snapshot.fetched_at, now) <= WEATHER_MAX_AGE


def is_trains_fresh(snapshot: StationDepartures, now: datetime) -> bool:
    return age_of(snapshot.fetched_at, now) <= TRAIN_MAX_AGE


def weather_refresh_due(snapshot: WeatherSnapshot | None, now: datetime, refresh_minutes: int) -> bool:
    if snapshot is None:
        return True
    return age_of(snapshot.fetched_at, now) >= timedelta(minutes=refresh_minutes)


# ---------------------------------------------------------------------------
# Serialisation
# ---------------------------------------------------------------------------


def state_to_dict(state: State) -> dict[str, Any]:
    return {
        "schema_version": STATE_SCHEMA_VERSION,
        "geocoding": {
            postcode: state.geocoding[postcode].as_dict() for postcode in sorted(state.geocoding)
        },
        "weather": {
            location_id: state.weather[location_id].as_dict() for location_id in sorted(state.weather)
        },
        "trains": {crs: state.trains[crs].as_dict() for crs in sorted(state.trains)},
    }


def state_to_json_bytes(state: State) -> bytes:
    text = json.dumps(state_to_dict(state), indent=2, ensure_ascii=False)
    return (text + "\n").encode("utf-8")


def empty_state() -> State:
    return State()


def parse_state_data(data: Any) -> tuple[State, tuple[str, ...]]:
    """Decode a state document, skipping invalid entries with readable issues."""

    issues: list[str] = []
    if not isinstance(data, Mapping):
        return empty_state(), ("state file root must be a JSON object",)
    version = data.get("schema_version")
    if version != STATE_SCHEMA_VERSION or isinstance(version, bool):
        return empty_state(), (
            f"unsupported state schema_version {version!r}; expected {STATE_SCHEMA_VERSION}",
        )

    geocoding: dict[str, GeocodeEntry] = {}
    raw_geocoding = data.get("geocoding", {})
    if isinstance(raw_geocoding, Mapping):
        for postcode, raw_entry in raw_geocoding.items():
            try:
                if not isinstance(postcode, str) or not postcode.strip():
                    raise ValueError("postcode key must be a non-empty string")
                geocoding[postcode] = GeocodeEntry.from_dict(raw_entry)
            except (ValueError, TypeError, KeyError) as error:
                issues.append(f"geocoding[{postcode!r}]: {error}")
    elif raw_geocoding is not None:
        issues.append("geocoding: expected an object; ignored")

    weather: dict[str, WeatherSnapshot] = {}
    raw_weather = data.get("weather", {})
    if isinstance(raw_weather, Mapping):
        for location_id, raw_entry in raw_weather.items():
            try:
                if not isinstance(location_id, str) or not location_id:
                    raise ValueError("location key must be a non-empty string")
                snapshot = WeatherSnapshot.from_dict(raw_entry)
                if snapshot.location_id != location_id:
                    raise ValueError(
                        f"location_id {snapshot.location_id!r} does not match key {location_id!r}"
                    )
                weather[location_id] = snapshot
            except (ValueError, TypeError, KeyError) as error:
                issues.append(f"weather[{location_id!r}]: {error}")
    elif raw_weather is not None:
        issues.append("weather: expected an object; ignored")

    trains: dict[str, StationDepartures] = {}
    raw_trains = data.get("trains", {})
    if isinstance(raw_trains, Mapping):
        for crs, raw_entry in raw_trains.items():
            try:
                if not isinstance(crs, str) or not crs:
                    raise ValueError("station key must be a non-empty string")
                snapshot = StationDepartures.from_dict(raw_entry)
                if snapshot.station_crs != crs.upper():
                    raise ValueError(
                        f"station_crs {snapshot.station_crs!r} does not match key {crs!r}"
                    )
                trains[snapshot.station_crs] = snapshot
            except (ValueError, TypeError, KeyError) as error:
                issues.append(f"trains[{crs!r}]: {error}")
    elif raw_trains is not None:
        issues.append("trains: expected an object; ignored")

    return (
        State(schema_version=STATE_SCHEMA_VERSION, geocoding=geocoding, weather=weather, trains=trains),
        tuple(issues),
    )


# ---------------------------------------------------------------------------
# Atomic store
# ---------------------------------------------------------------------------


def _atomic_write(target: Path, data: bytes, *, mode: int = STATE_FILE_MODE) -> None:
    target.parent.mkdir(parents=True, exist_ok=True)
    fd, temp_name = tempfile.mkstemp(prefix=f".{target.name}.", suffix=".tmp", dir=target.parent)
    temp_path = Path(temp_name)
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(data)
            handle.flush()
            os.fsync(handle.fileno())
        try:
            os.chmod(temp_path, mode)
        except OSError:  # pragma: no cover - Windows / restricted filesystems
            pass
        os.replace(temp_path, target)
    except BaseException:
        try:
            temp_path.unlink(missing_ok=True)
        except OSError:
            pass
        raise


class StateStore:
    """Thread-safe owner of ``state.json`` with atomic persistence."""

    def __init__(self, path: Path | str) -> None:
        self._path = Path(path)
        self._lock = threading.RLock()
        self._loaded = False
        self._state = empty_state()
        self._issues: tuple[str, ...] = ()

    @property
    def path(self) -> Path:
        return self._path

    @property
    def loaded(self) -> bool:
        with self._lock:
            return self._loaded

    @property
    def issues(self) -> tuple[str, ...]:
        """Problems found while loading the state file (never fatal)."""

        with self._lock:
            return self._issues

    @property
    def state(self) -> State:
        with self._lock:
            self._require_loaded()
            return self._state

    def _require_loaded(self) -> None:
        if not self._loaded:
            raise RuntimeError("StateStore.load() must be called before use")

    def load(self) -> State:
        """Load state from disk, tolerating a missing, corrupt or partial file.

        A corrupt file is left untouched for inspection; the service runs with
        the valid entries (or an empty state) and rewrites the file on the
        next successful provider update.
        """

        with self._lock:
            issues: list[str] = []
            state = empty_state()
            if not self._path.exists():
                self._state = state
                self._issues = ()
                self._loaded = True
                return state
            try:
                raw = self._path.read_bytes()
            except OSError as error:
                logger.warning("could not read state file %s: %s", self._path, error)
                self._state = state
                self._issues = (f"could not read state file: {error}",)
                self._loaded = True
                return state
            try:
                data = json.loads(raw.decode("utf-8"))
            except (UnicodeDecodeError, json.JSONDecodeError) as error:
                issues.append(f"state file is not valid UTF-8 JSON: {error}")
            else:
                state, parse_issues = parse_state_data(data)
                issues.extend(parse_issues)
            if issues:
                for issue in issues:
                    logger.warning("state file %s: %s", self._path, issue)
            self._state = state
            self._issues = tuple(issues)
            self._loaded = True
            return state

    def _commit(self, new_state: State) -> State:
        try:
            data = state_to_json_bytes(new_state)
            _atomic_write(self._path, data)
        except OSError as error:
            raise StateError(f"could not write state file: {error}") from error
        self._state = new_state
        self._issues = ()
        return new_state

    def put_geocode(self, postcode: str, entry: GeocodeEntry) -> State:
        """Persist a resolved postcode, keyed by normalised postcode."""

        with self._lock:
            self._require_loaded()
            normalized = postcode.strip().upper()
            new_state = self._state.with_geocode(normalized, entry)
            if new_state != self._state:
                return self._commit(new_state)
            return self._state

    def put_weather(self, snapshot: WeatherSnapshot) -> State:
        with self._lock:
            self._require_loaded()
            new_state = self._state.with_weather(snapshot)
            if new_state != self._state:
                return self._commit(new_state)
            return self._state

    def put_station(self, snapshot: StationDepartures) -> State:
        with self._lock:
            self._require_loaded()
            new_state = self._state.with_station(snapshot)
            if new_state != self._state:
                return self._commit(new_state)
            return self._state
