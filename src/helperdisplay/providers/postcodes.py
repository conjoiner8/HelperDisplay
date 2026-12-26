"""Postcodes.io lookup with a persistent coordinates cache.

Only the postcode is sent to postcodes.io, over HTTPS, and only on an explicit
resolve (boot, config save/reload or the web UI's Look up action). Normal
weather refreshes read the cached coordinates from ``state.json`` and never
call the geocoder.
"""

from __future__ import annotations

import logging
import math
import threading
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime, timezone
from urllib.parse import quote

from ..config import normalize_uk_postcode
from ..state import Coordinates, GeocodeEntry, StateError, StateStore
from .http import JsonHttpClient, ProviderError

logger = logging.getLogger(__name__)

POSTCODES_BASE_URL = "https://api.postcodes.io"
POSTCODES_SOURCE = "postcodes.io"


@dataclass(frozen=True)
class ResolvedPostcode:
    postcode: str
    coordinates: Coordinates
    source: str
    resolved_at: datetime
    cached: bool

    def as_geocode_entry(self) -> GeocodeEntry:
        return GeocodeEntry(
            latitude=self.coordinates.latitude,
            longitude=self.coordinates.longitude,
            source=self.source,
            resolved_at=self.resolved_at,
        )


def _finite_number(value: object) -> float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    result = float(value)
    if not math.isfinite(result):
        return None
    return result


def parse_postcodes_response(payload: object) -> Coordinates:
    """Validate a postcodes.io lookup response and return its coordinates."""

    if not isinstance(payload, dict):
        raise ProviderError(
            "invalid_response", "postcodes.io returned an unexpected response", transient=False
        )
    result = payload.get("result")
    if not isinstance(result, dict):
        raise ProviderError(
            "invalid_response", "postcodes.io response did not include a result", transient=False
        )
    latitude = _finite_number(result.get("latitude"))
    longitude = _finite_number(result.get("longitude"))
    if latitude is None or longitude is None:
        raise ProviderError(
            "invalid_response", "postcodes.io response did not include coordinates", transient=False
        )
    try:
        return Coordinates(latitude=latitude, longitude=longitude)
    except ValueError:
        raise ProviderError(
            "invalid_response", "postcodes.io returned out-of-range coordinates", transient=False
        ) from None


class PostcodeService:
    """Resolve UK postcodes to coordinates, caching successes in state."""

    def __init__(
        self,
        state_store: StateStore,
        http: JsonHttpClient | None = None,
        *,
        clock: Callable[[], datetime] | None = None,
        base_url: str = POSTCODES_BASE_URL,
    ) -> None:
        self._state = state_store
        self._http = http or JsonHttpClient(connect_timeout=3.0, read_timeout=4.0, max_attempts=2)
        self._clock: Callable[[], datetime] = clock or (lambda: datetime.now(timezone.utc))
        self._base_url = base_url.rstrip("/")
        self._guard = threading.Lock()
        self._locks: dict[str, threading.Lock] = {}

    @property
    def base_url(self) -> str:
        return self._base_url

    def _postcode_lock(self, normalized: str) -> threading.Lock:
        with self._guard:
            lock = self._locks.get(normalized)
            if lock is None:
                lock = threading.Lock()
                self._locks[normalized] = lock
            return lock

    def get_cached(self, postcode: str) -> GeocodeEntry | None:
        """Return cached coordinates for a postcode without any network call."""

        try:
            normalized = normalize_uk_postcode(postcode)
        except ValueError:
            return None
        return self._state.state.geocoding.get(normalized)

    def resolve(self, postcode: str, *, refresh: bool = False) -> ResolvedPostcode:
        """Resolve a postcode, using the persistent cache unless ``refresh``.

        Raises ``ProviderError`` (code ``invalid_postcode``, ``postcode_not_found``
        or an HTTP/network code) without discarding any existing cache entry.
        """

        try:
            normalized = normalize_uk_postcode(postcode)
        except ValueError as error:
            raise ProviderError("invalid_postcode", str(error), transient=False) from None

        if not refresh:
            cached = self._state.state.geocoding.get(normalized)
            if cached is not None:
                return ResolvedPostcode(
                    postcode=normalized,
                    coordinates=cached.coordinates,
                    source=cached.source,
                    resolved_at=cached.resolved_at,
                    cached=True,
                )

        lock = self._postcode_lock(normalized)
        if not lock.acquire(blocking=False):
            raise ProviderError(
                "in_flight",
                f"a lookup for postcode {normalized} is already in progress",
                transient=True,
            )
        try:
            url = f"{self._base_url}/postcodes/{quote(normalized.replace(' ', ''), safe='')}"
            try:
                payload = self._http.get_json(url)
            except ProviderError as error:
                if error.code == "not_found":
                    raise ProviderError(
                        "postcode_not_found",
                        f"postcode {normalized} was not found",
                        transient=False,
                        status_code=error.status_code,
                    ) from None
                raise
            coordinates = parse_postcodes_response(payload)
            resolved_at = self._clock()
            if resolved_at.tzinfo is None or resolved_at.utcoffset() is None:
                raise ProviderError(
                    "invalid_clock", "postcode lookup clock must be timezone-aware", transient=False
                )
            resolved_at = resolved_at.astimezone(timezone.utc)
            entry = GeocodeEntry(
                latitude=coordinates.latitude,
                longitude=coordinates.longitude,
                source=POSTCODES_SOURCE,
                resolved_at=resolved_at,
            )
            try:
                self._state.put_geocode(normalized, entry)
            except StateError as error:
                raise ProviderError(
                    "state_error",
                    f"could not persist postcode coordinates: {error}",
                    transient=True,
                ) from None
            logger.info("resolved postcode %s via %s", normalized, POSTCODES_SOURCE)
            return ResolvedPostcode(
                postcode=normalized,
                coordinates=coordinates,
                source=POSTCODES_SOURCE,
                resolved_at=resolved_at,
                cached=False,
            )
        finally:
            lock.release()
