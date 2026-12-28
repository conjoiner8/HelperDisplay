"""Data service: ties postcode, weather and train adapters to state and config.

Direct methods (``resolve_locations``, ``refresh_all``, ``refresh_due``) are
synchronous and easy to test. ``start_runtime`` adds the background schedule:
an initial refresh on boot, a fresh weather/train fetch after each valid config
change, train polls every 60 seconds, and weather on its configured interval
with capped retry backoff. Display painting never waits on this thread.
"""

from __future__ import annotations

import json
import logging
import os
import tempfile
import threading
import time
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Literal
from zoneinfo import ZoneInfo

from ..config import Config, ConfigEvent, ConfigStore
from ..state import (
    WEATHER_LOCATION_IDS,
    Coordinates,
    StateStore,
    is_trains_fresh,
    is_weather_fresh,
    _format_dt,
)
from .http import JsonHttpClient, ProviderError
from .postcodes import PostcodeService
from .trains_darwin import (
    DEFAULT_POLL_DEADLINE_SECONDS,
    LDBWS_USER_AGENT,
    NOT_CONFIGURED_MESSAGE,
    StationPollOutcome,
    TrainService,
)
from .weather_openmeteo import WeatherRefreshOutcome, WeatherService

logger = logging.getLogger(__name__)

LONDON = ZoneInfo("Europe/London")
DEFAULT_TRAIN_POLL_SECONDS = 60.0
DEFAULT_WEATHER_RECHECK_SECONDS = 60.0
TRAIN_POLL_LEAD_SECONDS = 3.0

ResolutionStatus = Literal["resolved", "cached", "coordinates", "unresolved"]


@dataclass(frozen=True)
class LocationResolution:
    location_id: str
    label: str
    mode: Literal["postcode", "coordinates"]
    status: ResolutionStatus
    postcode: str | None
    coordinates: Coordinates | None
    error: str | None = None
    checked_at: datetime | None = None

    def as_dict(self) -> dict[str, Any]:
        return {
            "location_id": self.location_id,
            "label": self.label,
            "mode": self.mode,
            "status": self.status,
            "postcode": self.postcode,
            "coordinates": self.coordinates.as_dict() if self.coordinates else None,
            "error": self.error,
            "checked_at": _format_dt(self.checked_at) if self.checked_at else None,
        }


def _now_utc(value: datetime | None, clock: Callable[[], datetime]) -> datetime:
    current = value if value is not None else clock()
    if current.tzinfo is None or current.utcoffset() is None:
        raise ValueError("now must be timezone-aware")
    return current.astimezone(timezone.utc)


def _write_json_atomic(path: Path, payload: Mapping[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    data = (json.dumps(payload, indent=2, ensure_ascii=False) + "\n").encode("utf-8")
    fd, temp_name = tempfile.mkstemp(prefix=f".{path.name}.", suffix=".tmp", dir=path.parent)
    temp_path = Path(temp_name)
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(data)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temp_path, path)
    except BaseException:
        try:
            temp_path.unlink(missing_ok=True)
        except OSError:
            pass
        raise


class DataService:
    """Coordinates provider calls, cached state, freshness and health status."""

    def __init__(
        self,
        state_store: StateStore,
        postcodes: PostcodeService,
        weather: WeatherService,
        trains: TrainService,
        *,
        clock: Callable[[], datetime] | None = None,
        monotonic: Callable[[], float] = time.monotonic,
        train_poll_seconds: float = DEFAULT_TRAIN_POLL_SECONDS,
        train_deadline_seconds: float = DEFAULT_POLL_DEADLINE_SECONDS,
        weather_recheck_seconds: float = DEFAULT_WEATHER_RECHECK_SECONDS,
        status_path: Path | str | None = None,
        on_data_change: Callable[[], None] | None = None,
        align_train_polls: bool = False,
        train_poll_lead_seconds: float = TRAIN_POLL_LEAD_SECONDS,
    ) -> None:
        if not state_store.loaded:
            raise ValueError("StateStore.load() must be called before creating DataService")
        if train_poll_seconds <= 0 or train_deadline_seconds <= 0 or weather_recheck_seconds <= 0:
            raise ValueError("intervals and deadlines must be positive")
        if train_poll_lead_seconds < 0:
            raise ValueError("train_poll_lead_seconds must be non-negative")
        self.state_store = state_store
        self.postcodes = postcodes
        self.weather = weather
        self.trains = trains
        self._clock: Callable[[], datetime] = clock or (lambda: datetime.now(timezone.utc))
        self._monotonic = monotonic
        self._train_poll_seconds = float(train_poll_seconds)
        self._train_deadline_seconds = float(train_deadline_seconds)
        self._weather_recheck_seconds = float(weather_recheck_seconds)
        self._status_path = Path(status_path) if status_path is not None else None
        self._on_data_change = on_data_change
        self._align_train_polls = bool(align_train_polls) and self._train_poll_seconds >= 30.0
        self._train_poll_lead_seconds = float(train_poll_lead_seconds)

        self._guard = threading.RLock()
        self._resolutions: dict[str, LocationResolution] = {}
        self._store: ConfigStore | None = None
        self._thread: threading.Thread | None = None
        self._stop_event = threading.Event()
        self._wake = threading.Event()
        self._config_dirty = False
        self._listener_added = False

    # -- resolution ---------------------------------------------------------

    def resolve_locations(
        self,
        config: Config,
        *,
        refresh: bool = False,
        now: datetime | None = None,
    ) -> dict[str, LocationResolution]:
        """Resolve/check both weather locations.

        Cached coordinates are used without any network call. With
        ``refresh=False`` a lookup only happens when no cached coordinates
        exist (boot, first save of a new postcode). ``refresh=True`` forces a
        fresh postcodes.io lookup but still keeps using a cached value if the
        lookup fails. Manual-coordinate locations never call the geocoder.
        """

        current = _now_utc(now, self._clock)
        locations = (
            ("home", config.weather.locations.home),
            ("central_london", config.weather.locations.central_london),
        )
        resolutions: dict[str, LocationResolution] = {}
        for location_id, location in locations:
            if location.postcode is None:
                assert location.latitude is not None and location.longitude is not None
                resolutions[location_id] = LocationResolution(
                    location_id=location_id,
                    label=location.label,
                    mode="coordinates",
                    status="coordinates",
                    postcode=None,
                    coordinates=Coordinates(location.latitude, location.longitude),
                    checked_at=current,
                )
                continue

            postcode = location.postcode
            cached = self.postcodes.get_cached(postcode)
            if cached is not None and not refresh:
                resolutions[location_id] = LocationResolution(
                    location_id=location_id,
                    label=location.label,
                    mode="postcode",
                    status="cached",
                    postcode=postcode,
                    coordinates=cached.coordinates,
                    checked_at=current,
                )
                continue

            try:
                resolved = self.postcodes.resolve(postcode, refresh=refresh)
            except ProviderError as error:
                cached = self.postcodes.get_cached(postcode)
                if cached is not None:
                    resolutions[location_id] = LocationResolution(
                        location_id=location_id,
                        label=location.label,
                        mode="postcode",
                        status="cached",
                        postcode=postcode,
                        coordinates=cached.coordinates,
                        error=error.message,
                        checked_at=current,
                    )
                else:
                    resolutions[location_id] = LocationResolution(
                        location_id=location_id,
                        label=location.label,
                        mode="postcode",
                        status="unresolved",
                        postcode=postcode,
                        coordinates=None,
                        error=error.message,
                        checked_at=current,
                    )
            except Exception:  # noqa: BLE001 - a lookup bug must not kill the loop
                logger.exception("unexpected postcode lookup failure")
                resolutions[location_id] = LocationResolution(
                    location_id=location_id,
                    label=location.label,
                    mode="postcode",
                    status="unresolved",
                    postcode=postcode,
                    coordinates=None,
                    error="postcode lookup failed unexpectedly",
                    checked_at=current,
                )
            else:
                resolutions[location_id] = LocationResolution(
                    location_id=location_id,
                    label=location.label,
                    mode="postcode",
                    status="cached" if resolved.cached else "resolved",
                    postcode=postcode,
                    coordinates=resolved.coordinates,
                    checked_at=current,
                )

        with self._guard:
            self._resolutions.update(resolutions)
        return resolutions

    @staticmethod
    def _resolution_matches(resolution: LocationResolution, location: Any) -> bool:
        if resolution.label != location.label or resolution.mode != location.mode:
            return False
        if location.mode == "postcode":
            return resolution.postcode == location.postcode
        return (
            resolution.coordinates is not None
            and resolution.coordinates.close_to(
                Coordinates(location.latitude, location.longitude)
            )
        )

    def resolutions(self, config: Config | None = None) -> dict[str, LocationResolution]:
        """Latest known resolution per location.

        If resolution has not run yet, cached coordinates are reported without
        performing any lookup. Entries that no longer match the configuration
        (for example a changed postcode, label or coordinate) are rebuilt from
        the cache without network access.
        """

        with self._guard:
            current = dict(self._resolutions)
        if config is not None:
            locations = (
                ("home", config.weather.locations.home),
                ("central_london", config.weather.locations.central_london),
            )
            for location_id, location in locations:
                existing = current.get(location_id)
                if existing is not None and self._resolution_matches(existing, location):
                    continue
                if location.postcode is None:
                    assert location.latitude is not None and location.longitude is not None
                    current[location_id] = LocationResolution(
                        location_id=location_id,
                        label=location.label,
                        mode="coordinates",
                        status="coordinates",
                        postcode=None,
                        coordinates=Coordinates(location.latitude, location.longitude),
                    )
                else:
                    cached = self.postcodes.get_cached(location.postcode)
                    current[location_id] = LocationResolution(
                        location_id=location_id,
                        label=location.label,
                        mode="postcode",
                        status="cached" if cached is not None else "unresolved",
                        postcode=location.postcode,
                        coordinates=cached.coordinates if cached else None,
                        error=None if cached is not None else "location not resolved yet",
                    )
        return current

    # -- refresh operations -------------------------------------------------

    def refresh_weather(
        self, config: Config, *, now: datetime | None = None
    ) -> dict[str, WeatherRefreshOutcome]:
        return self.weather.refresh_all(config, now=now)

    def refresh_trains(
        self,
        config: Config,
        *,
        now: datetime | None = None,
        deadline_seconds: float | None = None,
    ) -> dict[str, StationPollOutcome]:
        return self.trains.poll_stations(
            config.trains,
            now=now,
            deadline_seconds=deadline_seconds,
        )

    def refresh_all(
        self,
        config: Config,
        *,
        refresh_postcodes: bool = False,
        now: datetime | None = None,
    ) -> dict[str, Any]:
        """Resolve locations then fetch weather and trains immediately.

        Used on boot and after a valid config change. Failures are isolated per
        location/station and recorded in health/status; this method does not
        raise for ordinary upstream failures.
        """

        current = _now_utc(now, self._clock)
        try:
            self.resolve_locations(config, refresh=refresh_postcodes, now=current)
        except Exception:  # noqa: BLE001 - defensive; resolve_locations catches
            logger.exception("unexpected failure resolving weather locations")
        try:
            self.weather.refresh_all(config, now=current)
        except Exception:  # noqa: BLE001 - defensive; keep trains going
            logger.exception("unexpected failure refreshing weather")
        try:
            self.trains.poll_stations(
                config.trains,
                now=current,
                deadline_seconds=self._train_deadline_seconds,
            )
        except Exception:  # noqa: BLE001 - defensive; status still reports
            logger.exception("unexpected failure refreshing trains")
        status = self.status(config, now=current)
        self._write_status(status)
        return status

    def refresh_due(self, config: Config, *, now: datetime | None = None) -> dict[str, Any]:
        """Run only the scheduled weather checks (trains are polled separately)."""

        current = _now_utc(now, self._clock)
        weather_outcomes: dict[str, WeatherRefreshOutcome] = {}
        try:
            weather_outcomes = self.weather.refresh_due(config, now=current)
        except Exception:  # noqa: BLE001 - keep the runtime alive
            logger.exception("unexpected failure during scheduled weather refresh")
        # A skipped_backoff/not_due/unresolved outcome does not change any
        # stored data; only rewrite the status file after a real attempt.
        if any(
            outcome.status in ("updated", "error") for outcome in weather_outcomes.values()
        ):
            status = self.status(config, now=current)
            self._write_status(status)
            return status
        return self.status(config, now=current)

    # -- status -------------------------------------------------------------

    def _weather_snapshot_matches(self, location_id: str, resolutions: Mapping[str, LocationResolution]) -> bool:
        resolution = resolutions.get(location_id)
        snapshot = self.state_store.state.weather.get(location_id)
        if snapshot is None or resolution is None or resolution.coordinates is None:
            return False
        return snapshot.coordinates.close_to(resolution.coordinates)

    def status(self, config: Config, *, now: datetime | None = None) -> dict[str, Any]:
        """Return a JSON-safe health/freshness summary (never contains secrets)."""

        current = _now_utc(now, self._clock)
        state = self.state_store.state
        resolutions = self.resolutions(config)
        weather_payload: dict[str, Any] = {}
        for location_id in WEATHER_LOCATION_IDS:
            location = getattr(config.weather.locations, location_id)
            resolution = resolutions.get(location_id)
            snapshot = state.weather.get(location_id)
            health = self.weather.health(location_id)
            matches = self._weather_snapshot_matches(location_id, resolutions)
            fresh = bool(snapshot is not None and matches and is_weather_fresh(snapshot, current))
            if fresh:
                display_status = "fresh"
            elif resolution is None or resolution.status == "unresolved":
                display_status = "unresolved"
            elif health.last_error is not None or health.last_attempt_at is not None or snapshot is not None:
                display_status = "unavailable"
            else:
                display_status = "pending"
            age_seconds = None
            updated_time = None
            if snapshot is not None:
                age_seconds = max(0, int((current - snapshot.fetched_at).total_seconds()))
                updated_time = snapshot.fetched_at.astimezone(LONDON).strftime("%H:%M")
            weather_payload[location_id] = {
                "label": location.label,
                "mode": location.mode,
                "postcode": location.postcode,
                "resolution": resolution.as_dict() if resolution is not None else None,
                "status": display_status,
                "fresh": fresh,
                "age_seconds": age_seconds,
                "updated_time": updated_time,
                "last_success_at": _format_dt(snapshot.fetched_at) if snapshot is not None else None,
                "last_error": health.last_error
                or (resolution.error if resolution is not None else None),
                "last_attempt_at": _format_dt(health.last_attempt_at)
                if health.last_attempt_at is not None
                else None,
                "next_retry_at": _format_dt(health.next_retry_at)
                if health.next_retry_at is not None
                else None,
                "consecutive_failures": health.consecutive_failures,
                # Only expose data that may be displayed: fresh last-good data
                # for the currently resolved coordinates.
                "snapshot": snapshot.as_dict() if fresh else None,
            }

        station_payload: dict[str, Any] = {}
        hubs = tuple(config.trains.central_london_crs)
        configured = self.trains.configured
        for station in config.trains.stations:
            snapshot = state.trains.get(station.crs)
            health = self.trains.health(station.crs)
            matches = bool(
                snapshot is not None
                and snapshot.matches_filter(hubs=hubs, max_departures=station.max_departures)
            )
            fresh = bool(
                configured
                and station.enabled
                and snapshot is not None
                and matches
                and is_trains_fresh(snapshot, current)
            )
            last_error = health.last_error
            if not station.enabled:
                display_status = "disabled"
            elif not configured:
                display_status = "not_configured"
                last_error = last_error or NOT_CONFIGURED_MESSAGE
            elif fresh:
                display_status = "live"
            elif health.last_error is not None or health.last_attempt_at is not None or snapshot is not None:
                display_status = "unavailable"
            else:
                display_status = "pending"
            age_seconds = None
            if snapshot is not None:
                age_seconds = max(0, int((current - snapshot.fetched_at).total_seconds()))
            station_payload[station.crs] = {
                "label": station.label,
                "enabled": station.enabled,
                "max_departures": station.max_departures,
                "status": display_status,
                "fresh": fresh,
                "age_seconds": age_seconds,
                "last_success_at": _format_dt(snapshot.fetched_at) if snapshot is not None else None,
                "last_error": last_error,
                "last_attempt_at": _format_dt(health.last_attempt_at)
                if health.last_attempt_at is not None
                else None,
                "consecutive_failures": health.consecutive_failures,
                # Stale boards are replaced by "unavailable"; the last-success
                # timestamp remains for diagnostics.
                "snapshot": snapshot.as_dict() if fresh else None,
            }

        return {
            "schema_version": 1,
            "generated_at": _format_dt(current),
            "geocoding": {
                postcode: state.geocoding[postcode].as_dict() for postcode in sorted(state.geocoding)
            },
            "weather": weather_payload,
            "trains": {
                "configured": configured,
                "source": "National Rail",
                "message": None if configured else NOT_CONFIGURED_MESSAGE,
                "stations": station_payload,
            },
        }

    def set_data_change_callback(self, callback: Callable[[], None] | None) -> None:
        """Register a callback fired whenever new data or status is available."""

        with self._guard:
            self._on_data_change = callback

    def _write_status(self, status: Mapping[str, Any]) -> None:
        path = self._status_path
        if path is not None:
            try:
                _write_json_atomic(path, status)
            except OSError as error:
                logger.warning("could not write data status file %s: %s", path, error)
        callback = self._on_data_change
        if callback is not None:
            try:
                callback()
            except Exception:  # noqa: BLE001 - a UI/coordinator error must not break data
                logger.exception("data change notification failed")

    def _aligned_train_wait(self, current: datetime) -> float:
        """Seconds until the next wall-clock minute minus the poll lead time.

        Anchoring on UTC keeps the schedule continuous across Europe/London DST
        transitions. The hard poll deadline means a slow upstream cannot hold up
        the minute tick even if it misses this target.
        """

        utc = current.astimezone(timezone.utc)
        boundary = utc.replace(second=0, microsecond=0) + timedelta(minutes=1)
        if (boundary - utc).total_seconds() <= self._train_poll_lead_seconds:
            boundary += timedelta(minutes=1)
        return max(0.05, (boundary - utc).total_seconds() - self._train_poll_lead_seconds)

    # -- background runtime -------------------------------------------------

    @property
    def runtime_running(self) -> bool:
        thread = self._thread
        return thread is not None and thread.is_alive()

    def start_runtime(self, store: ConfigStore) -> None:
        """Start the background data schedule for a loaded config store."""

        if not store.loaded:
            raise RuntimeError("ConfigStore.load() must be called before start_runtime()")
        with self._guard:
            if self._thread is not None and self._thread.is_alive():
                raise RuntimeError("DataService runtime is already running")
            self._store = store
            self._stop_event.clear()
            self._wake.clear()
            self._config_dirty = True
            store.add_listener(self._on_config_event)
            self._listener_added = True
            thread = threading.Thread(
                target=self._runtime_loop,
                name="helperdisplay-data",
                daemon=True,
            )
            self._thread = thread
            thread.start()

    def stop_runtime(self, *, timeout: float = 5.0) -> None:
        store = self._store
        if store is not None and self._listener_added:
            store.remove_listener(self._on_config_event)
            self._listener_added = False
        self._stop_event.set()
        self._wake.set()
        thread = self._thread
        if thread is not None and thread is not threading.current_thread():
            thread.join(timeout=timeout)
            if thread.is_alive():
                logger.warning("data runtime did not stop within %.1fs", timeout)
        self._thread = None

    def _on_config_event(self, event: ConfigEvent) -> None:
        # Only applied configs trigger a refresh; rejected direct edits leave
        # the last good data and config in place.
        if event.kind != "applied":
            return
        with self._guard:
            self._config_dirty = True
        self._wake.set()

    def _runtime_loop(self) -> None:
        store = self._store
        assert store is not None
        next_train = self._monotonic()
        config: Config | None = None
        while not self._stop_event.is_set():
            try:
                with self._guard:
                    dirty = self._config_dirty
                    if dirty:
                        self._config_dirty = False
                if dirty:
                    config = store.config
                    current = _now_utc(None, self._clock)
                    self.refresh_all(config, refresh_postcodes=False, now=current)
                    next_train = self._monotonic() + (
                        self._aligned_train_wait(current)
                        if self._align_train_polls
                        else self._train_poll_seconds
                    )
                    continue

                if config is None:
                    config = store.config

                current = _now_utc(None, self._clock)
                weather_outcomes = self.weather.refresh_due(config, now=current)
                if any(
                    outcome.status in ("updated", "error")
                    for outcome in weather_outcomes.values()
                ):
                    self._write_status(self.status(config, now=current))

                if self._monotonic() >= next_train:
                    current = _now_utc(None, self._clock)
                    self.trains.poll_stations(
                        config.trains,
                        now=current,
                        deadline_seconds=self._train_deadline_seconds,
                    )
                    next_train = self._monotonic() + (
                        self._aligned_train_wait(current)
                        if self._align_train_polls
                        else self._train_poll_seconds
                    )
                    self._write_status(self.status(config, now=current))

                current = _now_utc(None, self._clock)
                weather_wait = self.weather.seconds_until_due(config, now=current)
                waits = [max(0.05, next_train - self._monotonic())]
                if weather_wait is None:
                    waits.append(max(self._weather_recheck_seconds, 0.05))
                else:
                    waits.append(max(0.05, min(weather_wait, self._weather_recheck_seconds)))
                self._wake.wait(min(waits))
                self._wake.clear()
            except Exception:  # noqa: BLE001 - runtime must survive and retry
                logger.exception("data runtime cycle failed; continuing")
                self._stop_event.wait(1.0)
                self._wake.clear()


def build_data_service(
    state_store: StateStore,
    *,
    clock: Callable[[], datetime] | None = None,
    status_path: Path | str | None = None,
    env: Mapping[str, str] | None = None,
    train_api_key: str | None = None,
    train_base_url: str | None = None,
    on_data_change: Callable[[], None] | None = None,
    align_train_polls: bool = True,
) -> DataService:
    """Construct the default live providers wired to one state store."""

    if not state_store.loaded:
        state_store.load()
    postcode_http = JsonHttpClient(connect_timeout=3.0, read_timeout=4.0, max_attempts=2)
    weather_http = JsonHttpClient(connect_timeout=3.0, read_timeout=6.0, max_attempts=2)
    train_http = JsonHttpClient(
        connect_timeout=3.0,
        read_timeout=6.0,
        max_attempts=2,
        user_agent=LDBWS_USER_AGENT,
    )
    postcodes = PostcodeService(state_store, postcode_http, clock=clock, base_url="https://api.postcodes.io")
    weather = WeatherService(state_store, weather_http, clock=clock)
    trains = TrainService(
        state_store,
        train_http,
        clock=clock,
        api_key=train_api_key,
        env=env,
        base_url=train_base_url,
    )
    return DataService(
        state_store,
        postcodes,
        weather,
        trains,
        clock=clock,
        status_path=status_path,
        on_data_change=on_data_change,
        align_train_polls=align_train_polls,
    )
