"""National Rail Darwin Live Departure Board adapter via Rail Data Marketplace.

One ``GetDepBoardWithDetails`` request is made per enabled station. Services
are filtered to those calling at (or terminating at) a configured central
London hub; through trains get a ``(via <last hub>)`` label. The RDM Consumer
key is read from ``HELPERDISPLAY_RDM_CONSUMER_KEY``, sent only in the
``x-apikey`` header, and is never logged, persisted or included in errors.
"""

from __future__ import annotations

import logging
import os
import re
import threading
import time
from collections.abc import Callable, Mapping, Sequence
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import dataclass, replace
from datetime import datetime, timezone
from typing import Any, Literal
from urllib.parse import quote
from zoneinfo import ZoneInfo

from ..config import StationConfig, TrainsConfig
from ..state import (
    CallingPoint,
    StateError,
    StateStore,
    StationDepartures,
    TrainDeparture,
)
from .http import JsonHttpClient, ProviderError

logger = logging.getLogger(__name__)

DEFAULT_LDBWS_BASE_URL = (
    "https://api1.raildata.org.uk/1010-live-departure-board-dep1_2/LDBWS/api/20220120"
)
RDM_KEY_ENV = "HELPERDISPLAY_RDM_CONSUMER_KEY"
LDBWS_BASE_URL_ENV = "HELPERDISPLAY_LDBWS_BASE_URL"
LDBWS_USER_AGENT = "HelperDisplay/0.2 (+https://github.com/helperdisplay)"
NOT_CONFIGURED_MESSAGE = (
    "Rail Data Marketplace consumer key is not configured "
    "(HELPERDISPLAY_RDM_CONSUMER_KEY)"
)

# GetDepBoardWithDetails returns at most ten rows in Darwin. Ten gives enough
# candidates for the default two departures per station after filtering.
BOARD_ROWS = 10
DEFAULT_POLL_DEADLINE_SECONDS = 8.0

LONDON = ZoneInfo("Europe/London")

# Short hub names used inside through-train "(via ...)" labels. Exact wording
# can be tuned against the 648 x 480 layout in Phase 3; unknown configured hubs
# use the calling-point name supplied by Darwin.
VIA_HUB_DISPLAY_NAMES: dict[str, str] = {
    "VIC": "Victoria",
    "LBG": "London Bridge",
    "BFR": "Blackfriars",
    "CTK": "City Thameslink",
    "ZFD": "Farringdon",
    "STP": "St Pancras",
}

_HHMM = re.compile(r"^(\d{1,2}):(\d{2})$")


def load_rdm_consumer_key(env: Mapping[str, str] | None = None) -> str | None:
    """Read the RDM Consumer key from the environment (never logged)."""

    source = os.environ if env is None else env
    value = source.get(RDM_KEY_ENV)
    if value is None:
        return None
    stripped = value.strip()
    return stripped or None


def _now_utc(value: datetime | None, clock: Callable[[], datetime]) -> datetime:
    current = value if value is not None else clock()
    if current.tzinfo is None or current.utcoffset() is None:
        raise ValueError("now must be timezone-aware")
    return current.astimezone(timezone.utc)


def _parse_iso(value: Any) -> datetime | None:
    if not isinstance(value, str) or not value.strip():
        return None
    text = value.strip().replace("Z", "+00:00").replace("z", "+00:00")
    # .NET timestamps sometimes carry seven fractional digits; Python's
    # datetime.fromisoformat accepts at most six on Python 3.11.
    text = re.sub(
        r"\.(\d{6})\d+",
        r".\1",
        text,
        count=1,
    )
    try:
        parsed = datetime.fromisoformat(text)
    except ValueError:
        return None
    if parsed.tzinfo is None or parsed.utcoffset() is None:
        parsed = parsed.replace(tzinfo=LONDON)
    return parsed.astimezone(timezone.utc)


def _normalize_hhmm(value: Any) -> str | None:
    if not isinstance(value, str):
        return None
    match = _HHMM.fullmatch(value.strip())
    if not match:
        return None
    hour, minute = int(match.group(1)), int(match.group(2))
    if hour > 23 or minute > 59:
        return None
    return f"{hour:02d}:{minute:02d}"


def _as_sequence(value: Any) -> list[Any]:
    if value is None:
        return []
    if isinstance(value, list):
        return value
    return [value]


def _extract_board_root(payload: Any) -> Mapping[str, Any]:
    if not isinstance(payload, Mapping):
        raise ProviderError("invalid_response", "train board response was not an object", transient=False)
    root: Mapping[str, Any] = payload
    # The RDM REST product returns trainServices at the top level. Tolerate a
    # single SOAP-style result wrapper in case a gateway adds one.
    for wrapper in ("GetDepBoardWithDetailsResult", "GetStationBoardResult"):
        inner = root.get(wrapper)
        if isinstance(inner, Mapping) and "trainServices" not in root:
            root = inner
            break
    if "fault" in root and "trainServices" not in root:
        raise ProviderError("upstream_fault", "train board service returned a fault", transient=False)
    return root


def _extract_services(root: Mapping[str, Any]) -> list[Mapping[str, Any]]:
    raw = root.get("trainServices")
    if raw is None:
        return []
    if isinstance(raw, Mapping):
        # Tolerate {"service": [...]} wrappers and a single service object;
        # RDM normally returns a plain list.
        if "service" in raw:
            raw = raw["service"]
            if isinstance(raw, Mapping):
                raw = [raw]
        elif any(key in raw for key in ("std", "etd", "destination", "serviceID", "operator")):
            raw = [raw]
    if not isinstance(raw, list):
        raise ProviderError("invalid_response", "trainServices was not an array", transient=False)
    services: list[Mapping[str, Any]] = []
    for item in raw:
        if isinstance(item, Mapping):
            services.append(item)
    return services


def _extract_calling_points(service: Mapping[str, Any]) -> tuple[CallingPoint, ...]:
    containers = _as_sequence(service.get("subsequentCallingPoints"))
    raw_points: list[Any] | None = None
    for container in containers:
        if not isinstance(container, Mapping):
            continue
        points = container.get("callingPoint")
        if isinstance(points, list):
            raw_points = points
            break
        if isinstance(points, Mapping):
            raw_points = [points]
            break
    if raw_points is None:
        # Already-flat calling-point arrays are accepted for resilience.
        if any(
            isinstance(item, Mapping) and ("crs" in item or "locationName" in item)
            for item in containers
        ):
            raw_points = [item for item in containers if isinstance(item, Mapping)]
        else:
            raw_points = []

    calling_points: list[CallingPoint] = []
    for raw in raw_points:
        if not isinstance(raw, Mapping):
            continue
        crs = raw.get("crs")
        crs_text = crs.strip().upper() if isinstance(crs, str) else ""
        name = raw.get("locationName")
        name_text = name.strip() if isinstance(name, str) else ""
        if not name_text:
            if not crs_text:
                continue
            name_text = crs_text
        scheduled = raw.get("st")
        estimated = raw.get("et") if raw.get("et") is not None else raw.get("at")
        try:
            calling_points.append(
                CallingPoint(
                    location_name=name_text,
                    crs=crs_text,
                    scheduled_time=scheduled.strip() if isinstance(scheduled, str) and scheduled.strip() else None,
                    estimated_time=(
                        estimated.strip() if isinstance(estimated, str) and estimated.strip() else None
                    ),
                    is_cancelled=raw.get("isCancelled") is True,
                )
            )
        except ValueError:
            continue
    return tuple(calling_points)


def _status_from_etd(raw_etd: Any, std: str, is_cancelled: bool) -> tuple[str, bool]:
    etd = raw_etd.strip() if isinstance(raw_etd, str) else ""
    if is_cancelled or etd.casefold() == "cancelled":
        return "Cancelled", True
    if not etd or etd.casefold() in {"on time", "no report"}:
        return "On time", False
    normalized = _normalize_hhmm(etd)
    if normalized is not None:
        return ("On time" if normalized == std else f"Expected {normalized}"), False
    if etd.casefold().startswith("expected "):
        trailing = _normalize_hhmm(etd.split(None, 1)[1])
        if trailing is not None:
            return ("On time" if trailing == std else f"Expected {trailing}"), False
    if etd.casefold().startswith("delayed"):
        return "Delayed", False
    # Any other unrecognised estimate is treated as unknown, which maps to
    # "On time" rather than exposing raw upstream text.
    return "On time", False


def _parse_destination(service: Mapping[str, Any]) -> tuple[str, str]:
    destinations = _as_sequence(service.get("destination"))
    for destination in destinations:
        if not isinstance(destination, Mapping):
            continue
        name = destination.get("locationName")
        if not isinstance(name, str) or not name.strip():
            continue
        crs = destination.get("crs")
        return name.strip(), (crs.strip().upper() if isinstance(crs, str) else "")
    raise ValueError("service has no destination")


def _parse_service(
    service: Mapping[str, Any],
    *,
    hub_codes: frozenset[str],
) -> TrainDeparture | None:
    std = _normalize_hhmm(service.get("std"))
    if std is None:
        raise ValueError("service has no valid scheduled departure time")
    destination_name, destination_crs = _parse_destination(service)
    raw_cancel_reason = service.get("cancelReason")
    has_cancel_reason = isinstance(raw_cancel_reason, str) and bool(raw_cancel_reason.strip())
    is_cancelled_flag = service.get("isCancelled") is True or has_cancel_reason
    status_text, is_cancelled = _status_from_etd(service.get("etd"), std, is_cancelled_flag)

    platform_raw = service.get("platform")
    platform: str | None = None
    if isinstance(platform_raw, (str, int)) and not isinstance(platform_raw, bool):
        candidate = str(platform_raw).strip()
        if candidate and candidate.upper() != "TBC":
            platform = candidate

    calling_points = _extract_calling_points(service)
    matched: list[str] = []
    for point in calling_points:
        if point.crs in hub_codes and point.crs not in matched:
            matched.append(point.crs)
    if destination_crs in hub_codes and destination_crs not in matched:
        matched.append(destination_crs)

    if destination_crs in hub_codes:
        matched_any = True
        via_hub: str | None = None
    else:
        matched_any = bool(matched)
        via_hub = matched[-1] if matched else None
    if not matched_any:
        return None

    via_hub_name: str | None = None
    if via_hub is not None:
        via_hub_name = VIA_HUB_DISPLAY_NAMES.get(via_hub)
        if via_hub_name is None:
            for point in calling_points:
                if point.crs == via_hub and point.location_name:
                    via_hub_name = point.location_name
                    break
        via_hub_name = via_hub_name or via_hub

    operator_raw = service.get("operator")
    operator = operator_raw.strip() if isinstance(operator_raw, str) and operator_raw.strip() else None
    service_id_raw = service.get("serviceID")
    service_id = (
        service_id_raw.strip() if isinstance(service_id_raw, str) and service_id_raw.strip() else None
    )

    return TrainDeparture(
        scheduled_departure=std,
        expected_departure_or_status=status_text,
        destination_name=destination_name,
        destination_crs=destination_crs,
        platform=platform,
        is_cancelled=is_cancelled,
        calling_points=calling_points,
        matched_hubs=tuple(matched),
        via_hub=via_hub,
        via_hub_name=via_hub_name,
        operator=operator,
        service_id=service_id,
    )


@dataclass(frozen=True)
class ParsedBoard:
    generated_at: datetime | None
    departures: tuple[TrainDeparture, ...]
    raw_service_count: int
    board_is_truncated: bool


def parse_station_board(
    payload: Any,
    *,
    hubs: Sequence[str],
    max_departures: int,
) -> ParsedBoard:
    """Parse, filter and limit one Darwin station board."""

    if max_departures < 1:
        raise ValueError("max_departures must be at least 1")
    root = _extract_board_root(payload)
    services = _extract_services(root)
    hub_codes = frozenset(str(code).strip().upper() for code in hubs)
    platforms_hidden = root.get("platformsAreHidden") is True

    departures: list[TrainDeparture] = []
    skipped = 0
    for service in services:
        try:
            departure = _parse_service(service, hub_codes=hub_codes)
        except ValueError:
            skipped += 1
            continue
        if departure is None:
            continue
        if platforms_hidden and departure.platform is not None:
            departure = replace(departure, platform=None)
        departures.append(departure)
        if len(departures) >= max_departures:
            break

    if skipped:
        logger.debug("skipped %d malformed train service(s) in board", skipped)
    truncated = root.get("isTruncated") is True
    return ParsedBoard(
        generated_at=_parse_iso(root.get("generatedAt")),
        departures=tuple(departures),
        raw_service_count=len(services),
        board_is_truncated=truncated,
    )


@dataclass(frozen=True)
class TrainHealth:
    last_attempt_at: datetime | None = None
    last_success_at: datetime | None = None
    last_error: str | None = None
    last_error_code: str | None = None
    consecutive_failures: int = 0


StationPollStatus = Literal["updated", "error", "not_configured", "disabled", "in_flight"]


@dataclass(frozen=True)
class StationPollOutcome:
    crs: str
    status: StationPollStatus
    snapshot: StationDepartures | None = None
    error: ProviderError | None = None


class TrainService:
    """Fetch, filter, cache and report Darwin departure boards."""

    def __init__(
        self,
        state_store: StateStore,
        http: JsonHttpClient | None = None,
        *,
        clock: Callable[[], datetime] | None = None,
        api_key: str | None = None,
        env: Mapping[str, str] | None = None,
        base_url: str | None = None,
        poll_deadline_seconds: float = DEFAULT_POLL_DEADLINE_SECONDS,
        monotonic: Callable[[], float] = time.monotonic,
    ) -> None:
        if poll_deadline_seconds <= 0:
            raise ValueError("poll_deadline_seconds must be positive")
        self._state = state_store
        self._http = http or JsonHttpClient(
            connect_timeout=3.0,
            read_timeout=6.0,
            max_attempts=2,
            user_agent=LDBWS_USER_AGENT,
        )
        self._clock: Callable[[], datetime] = clock or (lambda: datetime.now(timezone.utc))
        if api_key is not None:
            self._api_key: str | None = api_key.strip() or None
        else:
            self._api_key = load_rdm_consumer_key(env)
        environment = os.environ if env is None else env
        self._base_url = (
            base_url
            or environment.get(LDBWS_BASE_URL_ENV)
            or DEFAULT_LDBWS_BASE_URL
        ).rstrip("/")
        self._poll_deadline_seconds = float(poll_deadline_seconds)
        self._monotonic = monotonic

        self._guard = threading.RLock()
        self._locks: dict[str, threading.Lock] = {}
        self._health: dict[str, TrainHealth] = {}
        for crs, snapshot in self._state.state.trains.items():
            self._health[crs] = TrainHealth(last_success_at=snapshot.fetched_at)

    def __repr__(self) -> str:
        # Never include the API key in reprs or debug output.
        return (
            f"TrainService(configured={self.configured!r}, base_url={self._base_url!r})"
        )

    @property
    def configured(self) -> bool:
        return self._api_key is not None

    @property
    def base_url(self) -> str:
        return self._base_url

    def health(self, crs: str) -> TrainHealth:
        with self._guard:
            return self._health.get(crs, TrainHealth())

    def all_health(self) -> dict[str, TrainHealth]:
        with self._guard:
            return dict(self._health)

    def _station_lock(self, crs: str) -> threading.Lock:
        with self._guard:
            lock = self._locks.get(crs)
            if lock is None:
                lock = threading.Lock()
                self._locks[crs] = lock
            return lock

    def _record_success(self, crs: str, now: datetime) -> None:
        with self._guard:
            self._health[crs] = TrainHealth(
                last_attempt_at=now,
                last_success_at=now,
                last_error=None,
                last_error_code=None,
                consecutive_failures=0,
            )

    def _record_failure(self, crs: str, now: datetime, error: ProviderError) -> None:
        with self._guard:
            previous = self._health.get(crs, TrainHealth())
            self._health[crs] = replace(
                previous,
                last_attempt_at=now,
                last_error=error.message,
                last_error_code=error.code,
                consecutive_failures=previous.consecutive_failures + 1,
            )

    def refresh_station(
        self,
        station: StationConfig,
        hubs: Sequence[str],
        *,
        now: datetime | None = None,
        deadline: float | None = None,
    ) -> StationDepartures:
        """Fetch one station board, filter it and persist the snapshot.

        Raises ``ProviderError`` (including ``not_configured`` and ``in_flight``)
        without replacing a valid cached snapshot on failure.
        """

        if self._api_key is None:
            raise ProviderError(
                "not_configured",
                NOT_CONFIGURED_MESSAGE,
                transient=False,
            )
        current = _now_utc(now, self._clock)
        crs = station.crs
        lock = self._station_lock(crs)
        if not lock.acquire(blocking=False):
            raise ProviderError(
                "in_flight", f"a request for {crs} is already in progress", transient=True
            )
        try:
            url = f"{self._base_url}/GetDepBoardWithDetails/{quote(crs, safe='')}"
            headers = {"x-apikey": self._api_key}
            try:
                payload = self._http.get_json(
                    url,
                    params={"numRows": BOARD_ROWS, "timeOffset": 0, "timeWindow": 120},
                    headers=headers,
                    deadline=deadline,
                )
                parsed = parse_station_board(
                    payload,
                    hubs=hubs,
                    max_departures=station.max_departures,
                )
                snapshot = StationDepartures(
                    station_crs=crs,
                    station_label=station.label,
                    fetched_at=current,
                    generated_at=parsed.generated_at,
                    departures=parsed.departures,
                    central_london_crs=tuple(str(hub).upper() for hub in hubs),
                    max_departures=station.max_departures,
                    raw_service_count=parsed.raw_service_count,
                    board_is_truncated=parsed.board_is_truncated,
                )
                self._state.put_station(snapshot)
            except ProviderError as error:
                self._record_failure(crs, current, error)
                raise
            except StateError as error:
                failure = ProviderError(
                    "state_error", f"could not persist train data for {crs}: {error}", transient=True
                )
                self._record_failure(crs, current, failure)
                raise failure from None
            self._record_success(crs, current)
            return snapshot
        finally:
            lock.release()

    def _worker(
        self,
        station: StationConfig,
        hubs: tuple[str, ...],
        current: datetime,
        deadline: float,
    ) -> StationPollOutcome:
        try:
            snapshot = self.refresh_station(station, hubs, now=current, deadline=deadline)
        except ProviderError as error:
            if error.code == "in_flight":
                status: StationPollStatus = "in_flight"
            elif error.code == "not_configured":
                status = "not_configured"
            else:
                status = "error"
            return StationPollOutcome(
                crs=station.crs,
                status=status,
                snapshot=self._state.state.trains.get(station.crs),
                error=error,
            )
        except Exception:  # noqa: BLE001 - a worker must never crash the poller
            logger.exception("unexpected error while refreshing train station %s", station.crs)
            return StationPollOutcome(
                crs=station.crs,
                status="error",
                snapshot=self._state.state.trains.get(station.crs),
                error=ProviderError("unexpected_error", "train refresh failed unexpectedly", transient=True),
            )
        return StationPollOutcome(crs=station.crs, status="updated", snapshot=snapshot)

    def poll_stations(
        self,
        trains: TrainsConfig,
        *,
        now: datetime | None = None,
        deadline_seconds: float | None = None,
    ) -> dict[str, StationPollOutcome]:
        """Poll all stations in parallel, isolating failures per station.

        ``deadline_seconds`` bounds the wait for the whole poll. A request that
        misses it is reported as a timeout and retried on the next poll.
        """

        current = _now_utc(now, self._clock)
        hubs = tuple(trains.central_london_crs)
        outcomes: dict[str, StationPollOutcome] = {}
        pending: list[StationConfig] = []
        for station in trains.stations:
            if not station.enabled:
                outcomes[station.crs] = StationPollOutcome(
                    crs=station.crs,
                    status="disabled",
                    snapshot=self._state.state.trains.get(station.crs),
                )
            elif self._api_key is None:
                outcomes[station.crs] = StationPollOutcome(
                    crs=station.crs,
                    status="not_configured",
                    snapshot=self._state.state.trains.get(station.crs),
                    error=ProviderError(
                        "not_configured",
                        NOT_CONFIGURED_MESSAGE,
                        transient=False,
                    ),
                )
            else:
                pending.append(station)

        if not pending:
            return outcomes

        bound = self._poll_deadline_seconds if deadline_seconds is None else float(deadline_seconds)
        if bound <= 0:
            raise ValueError("deadline_seconds must be positive")
        deadline = self._monotonic() + bound
        executor = ThreadPoolExecutor(
            max_workers=len(pending),
            thread_name_prefix="helperdisplay-trains",
        )
        futures = {
            executor.submit(self._worker, station, hubs, current, deadline): station for station in pending
        }
        try:
            remaining = max(0.0, deadline - self._monotonic())
            for future in as_completed(futures, timeout=remaining):
                station = futures[future]
                try:
                    outcomes[station.crs] = future.result()
                except Exception:  # noqa: BLE001 - defensive; _worker catches normally
                    logger.exception("train poll worker failed for %s", station.crs)
                    outcomes[station.crs] = StationPollOutcome(
                        crs=station.crs,
                        status="error",
                        snapshot=self._state.state.trains.get(station.crs),
                        error=ProviderError(
                            "unexpected_error", "train refresh failed unexpectedly", transient=True
                        ),
                    )
        except TimeoutError:
            deadline_error = ProviderError(
                "timeout", "train poll deadline exceeded", transient=True
            )
            for future, station in futures.items():
                if station.crs in outcomes:
                    continue
                self._record_failure(station.crs, current, deadline_error)
                outcomes[station.crs] = StationPollOutcome(
                    crs=station.crs,
                    status="error",
                    snapshot=self._state.state.trains.get(station.crs),
                    error=deadline_error,
                )
        finally:
            executor.shutdown(wait=False, cancel_futures=True)
        return outcomes
