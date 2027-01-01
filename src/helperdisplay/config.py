"""Config schema, validation and the atomic, file-watching config store.

The approved design (docs/ARCHITECTURE.md, section 6) makes
``config.json`` the single source of truth. This module owns:

* the Pydantic schema (schema version 1) and its validation rules;
* bundled safe defaults;
* atomic, validated saves with a one-generation ``.bak`` rollback copy;
* boot-time fallback to ``.bak`` and then bundled defaults;
* detection of direct file edits (valid edits are applied, invalid edits are
  reported and left untouched while the last good config stays active).

The store never writes secrets. It is independent of any web framework and of
the display hardware so it can be unit-tested and reused by the simulator.
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
import re
import tempfile
import threading
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from datetime import datetime, timezone
from importlib import resources
from pathlib import Path
from typing import Annotated, Any, Literal

from pydantic import (
    BaseModel,
    BeforeValidator,
    ConfigDict,
    Field,
    StringConstraints,
    ValidationError,
    field_validator,
    model_validator,
)

from . import limits
from .render import fit, layout

logger = logging.getLogger(__name__)

SCHEMA_VERSION = 1
DEFAULT_WATCH_INTERVAL_SECONDS = 2.0
BACKUP_SUFFIX = ".bak"
CONFIG_FILE_MODE = 0o640

_UK_POSTCODE_OUTWARD_INWARD = re.compile(r"^[A-Z]{1,2}[0-9][A-Z0-9]?[0-9][A-Z]{2}$")
# Redacted placeholder used in public examples (e.g. SM6 XXX): a valid outward
# code with XXX instead of the inward code. It is accepted by the schema so the
# bundled public default config loads; postcodes.io will report it unresolved
# until a real postcode (or manual coordinates) is configured.
_UK_POSTCODE_REDACTED = re.compile(r"^[A-Z]{1,2}[0-9][A-Z0-9]?XXX$")
_CHILD_ID_PATTERN = re.compile(r"^[a-z0-9][a-z0-9_-]*$")


# ---------------------------------------------------------------------------
# Normalisers and reusable annotated field types
# ---------------------------------------------------------------------------


def normalize_uk_postcode(value: str) -> str:
    """Return a canonical upper-case UK postcode with a single space.

    Format validation only; this does not claim the postcode exists (that is
    postcodes.io's job in Phase 2). The redacted public-example form with an
    inward code of ``XXX`` (for example ``SM6 XXX``) is accepted as a format
    placeholder but cannot resolve via postcodes.io. Raises ``ValueError`` for
    malformed input.
    """

    compact = "".join(value.strip().upper().split())
    if compact == "GIR0AA":
        return "GIR 0AA"
    if not (
        _UK_POSTCODE_OUTWARD_INWARD.fullmatch(compact)
        or _UK_POSTCODE_REDACTED.fullmatch(compact)
    ):
        raise ValueError("not a valid UK postcode")
    return f"{compact[:-3]} {compact[-3:]}"


def _normalize_postcode_input(value: object) -> object:
    if isinstance(value, str):
        return normalize_uk_postcode(value)
    return value


def _normalize_crs_input(value: object) -> object:
    if isinstance(value, str):
        return value.strip().upper()
    return value


def _to_tuple(value: object) -> object:
    # Accept JSON arrays but store them as tuples so a validated config
    # snapshot (including its lists) cannot be mutated in place.
    if isinstance(value, list):
        return tuple(value)
    return value


def _unique_ci(values: tuple[str, ...] | list[str]) -> bool:
    folded = [item.casefold() for item in values]
    return len(folded) == len(set(folded))


UkPostcode = Annotated[
    str,
    BeforeValidator(_normalize_postcode_input),
    StringConstraints(min_length=5, max_length=8),
]
CrsCode = Annotated[
    str,
    BeforeValidator(_normalize_crs_input),
    StringConstraints(min_length=3, max_length=3, pattern=r"^[A-Z]{3}$"),
]

LocationLabel = Annotated[
    str,
    StringConstraints(
        strip_whitespace=True,
        min_length=1,
        max_length=limits.MAX_LOCATION_LABEL_CHARS,
    ),
]
StationLabel = Annotated[
    str,
    StringConstraints(
        strip_whitespace=True,
        min_length=1,
        max_length=limits.MAX_STATION_LABEL_CHARS,
    ),
]
ChildName = Annotated[
    str,
    StringConstraints(
        strip_whitespace=True,
        min_length=1,
        max_length=limits.MAX_CHILD_NAME_CHARS,
    ),
]
ChildId = Annotated[
    str,
    StringConstraints(
        strip_whitespace=True,
        min_length=1,
        max_length=limits.MAX_CHILD_ID_CHARS,
        pattern=_CHILD_ID_PATTERN.pattern,
    ),
]
UniformNote = Annotated[
    str,
    StringConstraints(
        strip_whitespace=True,
        max_length=limits.MAX_UNIFORM_CHARS,
    ),
]
ActivityText = Annotated[
    str,
    StringConstraints(
        strip_whitespace=True,
        min_length=1,
        max_length=limits.MAX_ACTIVITY_CHARS,
    ),
]
ActivityList = Annotated[
    tuple[ActivityText, ...],
    BeforeValidator(_to_tuple),
    Field(max_length=limits.MAX_ACTIVITIES_PER_SLOT),
]
HubList = Annotated[
    tuple[CrsCode, ...],
    BeforeValidator(_to_tuple),
    Field(min_length=limits.MIN_CENTRAL_HUBS, max_length=limits.MAX_CENTRAL_HUBS),
]
StationList = Annotated[
    tuple["StationConfig", ...],
    BeforeValidator(_to_tuple),
    Field(max_length=limits.MAX_STATIONS),
]
ChildList = Annotated[
    tuple["ChildConfig", ...],
    BeforeValidator(_to_tuple),
    Field(max_length=limits.MAX_CHILDREN),
]


# ---------------------------------------------------------------------------
# Errors
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class ConfigIssue:
    """One validation problem, suitable for logs and the web UI."""

    path: str
    message: str
    type: str

    def as_dict(self) -> dict[str, str]:
        return {"path": self.path, "message": self.message, "type": self.type}

    def __str__(self) -> str:
        return f"{self.path}: {self.message}" if self.path else self.message


class ConfigValidationError(ValueError):
    """Raised when config data fails schema validation or JSON decoding."""

    def __init__(self, issues: list[ConfigIssue] | tuple[ConfigIssue, ...], *, prefix: str = ""):
        self.issues: tuple[ConfigIssue, ...] = tuple(issues)
        detail = "; ".join(str(issue) for issue in self.issues[:4])
        if len(self.issues) > 4:
            detail += f"; ... ({len(self.issues) - 4} more)"
        message = f"{prefix}{detail}" if prefix else detail
        super().__init__(message or "invalid configuration")


def _issue_from_pydantic(error: Mapping[str, Any]) -> ConfigIssue:
    path = ".".join(str(part) for part in error.get("loc", ()))
    message = str(error.get("msg", "invalid value"))
    prefix = "Value error, "
    if message.startswith(prefix):
        message = message[len(prefix) :]
    return ConfigIssue(path=path, message=message, type=str(error.get("type", "value_error")))


# ---------------------------------------------------------------------------
# Schema
# ---------------------------------------------------------------------------


class _Model(BaseModel):
    # Strict JSON types (no silent "2" -> 2 coercion), immutable, no extras.
    model_config = ConfigDict(
        extra="forbid",
        frozen=True,
        strict=True,
        validate_default=True,
    )


def _reject_bool(value: object) -> object:
    raise ValueError("must be a JSON boolean (true or false)")


# Strict booleans still accept 0/1 in some Pydantic versions; keep bools honest.
_StrictBool = Annotated[bool, BeforeValidator(lambda v: v if isinstance(v, bool) else _reject_bool(v))]


class WeatherLocation(_Model):
    """A weather location: either a UK postcode or manual coordinates, never both."""

    label: LocationLabel
    postcode: UkPostcode | None = None
    latitude: Annotated[float, Field(ge=-90.0, le=90.0)] | None = None
    longitude: Annotated[float, Field(ge=-180.0, le=180.0)] | None = None

    @model_validator(mode="after")
    def _exactly_one_mode(self) -> "WeatherLocation":
        has_postcode = self.postcode is not None
        has_latitude = self.latitude is not None
        has_longitude = self.longitude is not None
        if has_postcode and (has_latitude or has_longitude):
            raise ValueError("provide either postcode or latitude/longitude, not both")
        if not has_postcode and not (has_latitude and has_longitude):
            raise ValueError("provide either a postcode or both latitude and longitude")
        return self

    @property
    def mode(self) -> Literal["postcode", "coordinates"]:
        return "postcode" if self.postcode is not None else "coordinates"

    @field_validator("label")
    @classmethod
    def _label_fits_panel(cls, value: str) -> str:
        font = fit.get_font(13, bold=True)
        if not fit.label_fits(value.upper(), font, layout.WEATHER_LABEL_MAX_WIDTH):
            raise ValueError("label does not fit the weather column on the display")
        return value


class WeatherLocations(_Model):
    home: WeatherLocation
    central_london: WeatherLocation


class WeatherConfig(_Model):
    refresh_minutes: Annotated[
        int,
        Field(
            ge=limits.MIN_WEATHER_REFRESH_MINUTES,
            le=limits.MAX_WEATHER_REFRESH_MINUTES,
        ),
    ]
    locations: WeatherLocations


class StationConfig(_Model):
    crs: CrsCode
    label: StationLabel
    max_departures: Annotated[
        int,
        Field(
            ge=limits.MIN_DEPARTURES_PER_STATION,
            le=limits.MAX_DEPARTURES_PER_STATION,
        ),
    ]
    enabled: _StrictBool

    @field_validator("label")
    @classmethod
    def _label_fits_panel(cls, value: str) -> str:
        font = fit.get_font(14, bold=True)
        if not fit.label_fits(value.upper(), font, layout.TRAIN_HEADING_MAX_WIDTH):
            raise ValueError("label does not fit the trains section on the display")
        return value


class TrainsConfig(_Model):
    central_london_crs: HubList
    stations: StationList

    @field_validator("central_london_crs")
    @classmethod
    def _unique_hubs(cls, value: tuple[str, ...]) -> tuple[str, ...]:
        if len(set(value)) != len(value):
            raise ValueError("central_london_crs must not contain duplicates")
        return value

    @field_validator("stations")
    @classmethod
    def _unique_stations(cls, value: tuple[StationConfig, ...]) -> tuple[StationConfig, ...]:
        codes = [station.crs for station in value]
        if len(set(codes)) != len(codes):
            raise ValueError("stations must not contain duplicate CRS codes")
        return value

    @field_validator("stations")
    @classmethod
    def _total_enabled_departures_fit(cls, value: tuple[StationConfig, ...]) -> tuple[StationConfig, ...]:
        total = sum(station.max_departures for station in value if station.enabled)
        if total > limits.MAX_TOTAL_DEPARTURES:
            raise ValueError(
                f"enabled stations request {total} departure lines; the display fits at most "
                f"{limits.MAX_TOTAL_DEPARTURES} total departure lines"
            )
        return value


class RotaEntry(_Model):
    uniform: UniformNote
    before: ActivityList
    after: ActivityList

    @field_validator("uniform")
    @classmethod
    def _uniform_fits_panel(cls, value: str) -> str:
        if not fit.kids_cell_fits(value, "uniform"):
            raise ValueError("uniform note does not fit the Uniform / Pack column")
        return value

    @field_validator("before")
    @classmethod
    def _before_fits_panel(cls, value: tuple[str, ...]) -> tuple[str, ...]:
        if not fit.kids_cell_fits(", ".join(value), "before"):
            raise ValueError("before-school activities do not fit the Before School column")
        return value

    @field_validator("after")
    @classmethod
    def _after_fits_panel(cls, value: tuple[str, ...]) -> tuple[str, ...]:
        if not fit.kids_cell_fits(", ".join(value), "after"):
            raise ValueError("after-school activities do not fit the After School column")
        return value


class Rota(_Model):
    mon: RotaEntry
    tue: RotaEntry
    wed: RotaEntry
    thu: RotaEntry
    fri: RotaEntry
    sat: RotaEntry
    sun: RotaEntry


class ChildConfig(_Model):
    id: ChildId
    name: ChildName
    rota: Rota

    @field_validator("name")
    @classmethod
    def _name_fits_panel(cls, value: str) -> str:
        if not fit.kids_cell_fits(value, "child"):
            raise ValueError("name does not fit the children column on the display")
        return value


class DisplayConfig(_Model):
    full_refresh_minutes: Annotated[
        int,
        Field(
            ge=limits.MIN_FULL_REFRESH_MINUTES,
            le=limits.MAX_FULL_REFRESH_MINUTES,
        ),
    ]


class WebConfig(_Model):
    # Install/config-file setting only; not editable from the web UI.
    port: Annotated[int, Field(ge=1, le=65535)]


class Config(_Model):
    schema_version: Literal[1]
    weather: WeatherConfig
    trains: TrainsConfig
    children: ChildList
    display: DisplayConfig
    web: WebConfig

    @model_validator(mode="after")
    def _unique_children(self) -> "Config":
        ids = [child.id for child in self.children]
        if len(set(ids)) != len(ids):
            raise ValueError("children ids must be unique")
        if not _unique_ci([child.name for child in self.children]):
            raise ValueError("children names must be unique")
        return self


# ---------------------------------------------------------------------------
# Parsing and serialisation
# ---------------------------------------------------------------------------


def issues_from_validation_error(error: ValidationError) -> list[ConfigIssue]:
    return [_issue_from_pydantic(item) for item in error.errors()]


def validate_config_data(data: Any, *, prefix: str = "") -> Config:
    """Validate already-decoded JSON data and return an immutable ``Config``."""

    try:
        return Config.model_validate(data)
    except ValidationError as error:
        raise ConfigValidationError(issues_from_validation_error(error), prefix=prefix) from None


def parse_config_json(raw: bytes | str, *, prefix: str = "") -> Config:
    """Decode and validate config JSON bytes or text."""

    if isinstance(raw, bytes):
        try:
            text = raw.decode("utf-8")
        except UnicodeDecodeError as error:
            raise ConfigValidationError(
                [ConfigIssue("", f"config is not valid UTF-8: {error}", "encoding_invalid")],
                prefix=prefix,
            ) from None
    else:
        text = raw
    try:
        data = json.loads(text)
    except json.JSONDecodeError as error:
        raise ConfigValidationError(
            [
                ConfigIssue(
                    "",
                    f"invalid JSON: {error.msg} (line {error.lineno}, column {error.colno})",
                    "json_invalid",
                )
            ],
            prefix=prefix,
        ) from None
    return validate_config_data(data, prefix=prefix)


def config_to_dict(config: Config) -> dict[str, Any]:
    """Return a plain JSON-compatible dict (stable field order).

    Unset optional fields (for example latitude/longitude on a postcode
    location) are omitted, matching the documented config.json shape.
    """

    return config.model_dump(mode="json", exclude_none=True)


def config_to_json_bytes(config: Config) -> bytes:
    """Canonical on-disk representation: 2-space JSON, UTF-8, trailing newline."""

    text = json.dumps(config_to_dict(config), indent=2, ensure_ascii=False)
    return (text + "\n").encode("utf-8")


def default_config_bytes() -> bytes:
    """Raw bytes of the bundled safe-default config.json."""

    return resources.files("helperdisplay").joinpath("defaults/config.json").read_bytes()


def load_default_config() -> Config:
    """Validate and return the bundled safe-default config."""

    return parse_config_json(default_config_bytes())


# ---------------------------------------------------------------------------
# Store
# ---------------------------------------------------------------------------

EventKind = Literal["applied", "rejected"]
EventSource = Literal["boot", "save", "restore", "external"]


@dataclass(frozen=True)
class ConfigEvent:
    """Notification emitted after a file change has been evaluated."""

    kind: EventKind
    source: EventSource
    config: Config
    revision: int
    issues: tuple[ConfigIssue, ...] = ()
    # True when the change should trigger an immediate full e-ink refresh.
    full_refresh_requested: bool = False


@dataclass(frozen=True)
class ExternalEditError:
    """Details of an invalid direct edit that was rejected without being applied."""

    issues: tuple[ConfigIssue, ...]
    detected_at: datetime
    content_sha256: str


class ConfigStore:
    """Thread-safe owner of the active config and its file on disk.

    Typical use::

        store = ConfigStore(Path("/var/lib/helperdisplay/config.json"))
        store.load()
        store.add_listener(on_event)
        store.start_watching()
        ...
        store.save(draft)   # validated, atomic, then notify listeners

    Call :meth:`load` before any other operation. All public methods are safe to
    call from multiple threads, including the background watcher.
    """

    def __init__(
        self,
        path: Path | str,
        *,
        watch_interval: float = DEFAULT_WATCH_INTERVAL_SECONDS,
        clock: Callable[[], datetime] | None = None,
    ) -> None:
        if watch_interval <= 0:
            raise ValueError("watch_interval must be positive")
        self._path = Path(path)
        self._backup_path = self._path.with_name(self._path.name + BACKUP_SUFFIX)
        self._watch_interval = float(watch_interval)
        self._clock: Callable[[], datetime] = clock or (lambda: datetime.now(timezone.utc))

        self._lock = threading.RLock()
        self._loaded = False
        self._config: Config | None = None
        self._revision = 0
        self._last_good_bytes: bytes | None = None
        self._last_good_source: EventSource = "boot"
        self._last_applied_at: datetime | None = None
        self._last_applied_source: EventSource | None = None

        # Fingerprint of the file contents we have already evaluated (whether
        # written by us, applied, or rejected). Prevents repeated events.
        self._observed_path: Path | None = None
        self._observed_signature: tuple[Any, ...] | None = None

        self._boot_issues: tuple[ConfigIssue, ...] = ()
        self._boot_used_backup = False
        self._external_error: ExternalEditError | None = None

        self._listeners: list[Callable[[ConfigEvent], None]] = []
        self._watcher_stop = threading.Event()
        self._watcher_thread: threading.Thread | None = None

    # -- properties ---------------------------------------------------------

    @property
    def path(self) -> Path:
        return self._path

    @property
    def backup_path(self) -> Path:
        return self._backup_path

    @property
    def loaded(self) -> bool:
        with self._lock:
            return self._loaded

    @property
    def config(self) -> Config:
        with self._lock:
            return self._require_loaded()

    @property
    def revision(self) -> int:
        with self._lock:
            return self._revision

    @property
    def last_good_bytes(self) -> bytes | None:
        with self._lock:
            return self._last_good_bytes

    @property
    def last_good_source(self) -> EventSource:
        with self._lock:
            return self._last_good_source

    @property
    def last_applied_at(self) -> datetime | None:
        with self._lock:
            return self._last_applied_at

    @property
    def last_applied_source(self) -> EventSource | None:
        with self._lock:
            return self._last_applied_source

    @property
    def boot_issues(self) -> tuple[ConfigIssue, ...]:
        with self._lock:
            return self._boot_issues

    @property
    def boot_used_backup(self) -> bool:
        with self._lock:
            return self._boot_used_backup

    @property
    def external_error(self) -> ExternalEditError | None:
        with self._lock:
            return self._external_error

    @property
    def watching(self) -> bool:
        with self._lock:
            return self._watcher_thread is not None and self._watcher_thread.is_alive()

    # -- listeners ----------------------------------------------------------

    def add_listener(self, listener: Callable[[ConfigEvent], None]) -> None:
        with self._lock:
            self._listeners.append(listener)

    def remove_listener(self, listener: Callable[[ConfigEvent], None]) -> None:
        with self._lock:
            try:
                self._listeners.remove(listener)
            except ValueError:
                pass

    def _emit(self, event: ConfigEvent) -> None:
        with self._lock:
            listeners = list(self._listeners)
        for listener in listeners:
            try:
                listener(event)
            except Exception:  # pragma: no cover - defensive isolation
                logger.exception("config listener failed; continuing")

    # -- load ---------------------------------------------------------------

    def load(self) -> Config:
        """Load config on boot, applying the approved fallback order.

        1. A valid ``config.json`` is used as-is.
        2. A missing ``config.json`` with a valid ``.bak`` restores the backup
           into place.
        3. A missing ``config.json`` with no usable backup is bootstrapped from
           bundled defaults.
        4. An unreadable/invalid ``config.json`` falls back to a valid ``.bak``.
        5. If ``.bak`` is also unusable, bundled defaults are used in memory.

        In cases where an existing file is unusable it is left untouched for
        inspection and ``boot_issues`` records why. Listeners are not called
        for the initial load; callers paint the first frame themselves.
        """

        with self._lock:
            config, raw, source, issues, used_backup = self._load_from_disk()
            self._loaded = True
            self._config = config
            self._revision = 0
            self._last_good_bytes = raw if raw is not None else config_to_json_bytes(config)
            self._last_good_source = source
            self._last_applied_at = self._clock()
            self._last_applied_source = source
            self._boot_issues = tuple(issues)
            self._boot_used_backup = used_backup
            self._external_error = None
            # Observe whatever is actually on disk now (valid, invalid or
            # missing) so the watcher does not re-report the boot problem
            # until the file changes again.
            self._observed_path = self._path
            self._observed_signature = self._current_file_fingerprint()
        return config

    def _load_from_disk(
        self,
    ) -> tuple[Config, bytes | None, EventSource, list[ConfigIssue], bool]:
        issues: list[ConfigIssue] = []
        path = self._path
        backup = self._backup_path

        if not path.exists():
            # If a previous valid config exists, recover it into place.
            if backup.exists():
                try:
                    backup_raw = backup.read_bytes()
                    backup_config = parse_config_json(backup_raw)
                    self._write_atomic(path, backup_raw, mode=CONFIG_FILE_MODE)
                    issues.append(
                        ConfigIssue(
                            "",
                            "config.json was missing; restored the last-good backup",
                            "config_missing",
                        )
                    )
                    return backup_config, backup_raw, "boot", issues, True
                except ConfigValidationError as error:
                    issues.extend(
                        ConfigIssue(
                            issue.path,
                            f"backup was not usable ({issue.message})",
                            issue.type,
                        )
                        for issue in error.issues
                    )
                except Exception as error:  # noqa: BLE001 - boot must still succeed
                    logger.exception("could not restore backup %s", backup)
                    issues.append(
                        ConfigIssue("", f"could not restore backup: {error}", "backup_restore_failed")
                    )

            # Fresh install (or no usable backup): start from bundled defaults
            # and write them so the file exists on disk.
            try:
                defaults_raw = default_config_bytes()
                defaults = parse_config_json(defaults_raw)
                self._path.parent.mkdir(parents=True, exist_ok=True)
                self._write_atomic(path, defaults_raw, mode=CONFIG_FILE_MODE)
                return defaults, defaults_raw, "defaults", issues, False
            except Exception as error:  # noqa: BLE001 - boot must still succeed
                logger.exception("could not write bundled default config to %s", path)
                issues.append(
                    ConfigIssue(
                        "",
                        f"could not create default config file: {error}",
                        "config_write_failed",
                    )
                )
                defaults = load_default_config()
                return defaults, None, "defaults", issues, False

        # A config file exists. Try it first.
        config_raw: bytes | None = None
        config_error: ConfigValidationError | None = None
        try:
            config_raw = path.read_bytes()
            return parse_config_json(config_raw), config_raw, "boot", [], False
        except ConfigValidationError as error:
            config_error = error
        except OSError as error:
            config_error = ConfigValidationError(
                [ConfigIssue("", f"could not read config file: {error}", "file_unreadable")]
            )

        # Fall back to the previous valid config, if it is usable.
        if backup.exists():
            try:
                backup_raw = backup.read_bytes()
                backup_config = parse_config_json(backup_raw)
                issues.extend(
                    ConfigIssue(
                        issue.path,
                        f"config.json was not usable ({issue.message}); loaded last-good backup",
                        issue.type,
                    )
                    for issue in config_error.issues
                )
                return backup_config, backup_raw, "boot", issues, True
            except ConfigValidationError as backup_error:
                issues.extend(config_error.issues)
                issues.extend(
                    ConfigIssue(
                        issue.path,
                        f"backup was also not usable ({issue.message})",
                        issue.type,
                    )
                    for issue in backup_error.issues
                )
                issues.append(
                    ConfigIssue("", "no usable backup; started with bundled defaults", "backup_missing")
                )
            except OSError as error:
                issues.extend(config_error.issues)
                issues.append(ConfigIssue("", f"backup could not be read: {error}", "file_unreadable"))
                issues.append(
                    ConfigIssue("", "no usable backup; started with bundled defaults", "backup_missing")
                )
        else:
            issues.extend(config_error.issues)
            issues.append(
                ConfigIssue("", "no usable backup; started with bundled defaults", "backup_missing")
            )

        defaults = load_default_config()
        return defaults, None, "defaults", issues, False

    # -- save / restore -----------------------------------------------------

    def save(self, draft: Config | Mapping[str, Any]) -> Config:
        """Validate, save atomically and apply a config from the web UI/API."""

        return self._save(draft, source="save")

    def restore(self, draft: Config | Mapping[str, Any] | bytes | str) -> Config:
        """Validate and apply a restored backup, with the same guarantees as save."""

        if isinstance(draft, (bytes, str)):
            config = parse_config_json(draft)
            return self._save(config, source="restore")
        return self._save(draft, source="restore")

    def _save(self, draft: Config | Mapping[str, Any], *, source: Literal["save", "restore"]) -> Config:
        with self._lock:
            self._require_loaded()
            config = draft if isinstance(draft, Config) else validate_config_data(draft)
            new_raw = config_to_json_bytes(config)
        return self._apply_local_write(config, new_raw, source=source)

    def _apply_local_write(
        self, config: Config, new_raw: bytes, *, source: Literal["save", "restore"]
    ) -> Config:
        event: ConfigEvent
        with self._lock:
            self._require_loaded()
            path = self._path
            backup = self._backup_path
            path.parent.mkdir(parents=True, exist_ok=True)

            # 1. Back up the current valid config before replacing the file.
            #    Never copy an invalid external edit into .bak.
            previous_good = self._last_good_bytes
            if previous_good is not None and previous_good != new_raw:
                if not backup.exists() or backup.read_bytes() != previous_good:
                    self._write_atomic(backup, previous_good, mode=CONFIG_FILE_MODE)

            # 2. Write the new validated file atomically.
            self._write_atomic(path, new_raw, mode=CONFIG_FILE_MODE)

            # 3. Commit in-memory state only after the file is safely in place.
            self._config = config
            self._revision += 1
            self._last_good_bytes = new_raw
            self._last_good_source = source
            self._last_applied_at = self._clock()
            self._last_applied_source = source
            self._external_error = None
            self._observed_path = path
            self._observed_signature = self._fingerprint_for_bytes(new_raw, self._stat_signature(path))
            event = ConfigEvent(
                kind="applied",
                source=source,
                config=config,
                revision=self._revision,
                full_refresh_requested=True,
            )
        self._emit(event)
        return config

    # -- external edit detection -------------------------------------------

    def poll(self) -> ConfigEvent | None:
        """Evaluate the config file once. Returns an event if a new change was seen.

        This is called by the background watcher every ``watch_interval``
        seconds, and can be called directly in tests.
        """

        event: ConfigEvent | None = None
        with self._lock:
            self._require_loaded()
            path = self._path

            # Read and hash the file on every poll. The config is tiny, and
            # hashing (not just mtime/size) catches same-size edits that an
            # editor or copy preserves timestamps for.
            try:
                raw = path.read_bytes()
            except FileNotFoundError:
                raw = None
                read_error: OSError | None = None
            except OSError as error:
                raw = None
                read_error = error
            else:
                read_error = None

            if raw is None:
                observed: tuple[Any, ...] = (
                    ("missing",) if read_error is None else ("unreadable", read_error.errno)
                )
                if self._observed_path == path and observed == self._observed_signature:
                    return None
                if read_error is None:
                    message = "config.json is missing; keeping the last good configuration"
                    issue_type = "file_missing"
                else:
                    message = (
                        f"config.json could not be read ({read_error}); "
                        "keeping the last good configuration"
                    )
                    issue_type = "file_unreadable"
                issues = (ConfigIssue("", message, issue_type),)
                self._observed_path = path
                self._observed_signature = observed
                self._external_error = ExternalEditError(
                    issues=issues,
                    detected_at=self._clock(),
                    content_sha256="",
                )
                event = ConfigEvent(
                    kind="rejected",
                    source="external",
                    config=self._require_loaded(),
                    revision=self._revision,
                    issues=issues,
                    full_refresh_requested=False,
                )
            else:
                fingerprint = self._fingerprint_for_bytes(raw, self._stat_signature(path))
                if self._observed_path == path and fingerprint == self._observed_signature:
                    return None
                digest = hashlib.sha256(raw).hexdigest()
                try:
                    new_config = parse_config_json(raw)
                except ConfigValidationError as error:
                    # Invalid direct edit: keep working config, leave the file
                    # untouched, remember what we rejected so we do not spam.
                    self._observed_path = path
                    self._observed_signature = fingerprint
                    self._external_error = ExternalEditError(
                        issues=error.issues,
                        detected_at=self._clock(),
                        content_sha256=digest,
                    )
                    logger.warning("rejected invalid direct edit of %s: %s", path, error)
                    event = ConfigEvent(
                        kind="rejected",
                        source="external",
                        config=self._require_loaded(),
                        revision=self._revision,
                        issues=error.issues,
                        full_refresh_requested=False,
                    )
                else:
                    # Valid direct edit: rotate .bak from the previous good
                    # config, then adopt what is on disk without rewriting it.
                    previous_good = self._last_good_bytes
                    backup = self._backup_path
                    try:
                        if previous_good is not None and previous_good != raw:
                            if not backup.exists() or backup.read_bytes() != previous_good:
                                self._write_atomic(backup, previous_good, mode=CONFIG_FILE_MODE)
                    except Exception as error:  # noqa: BLE001 - backup failure must not lose a valid edit
                        logger.exception("could not update backup %s; applying valid edit anyway", backup)
                    self._observed_path = path
                    self._observed_signature = fingerprint
                    self._config = new_config
                    self._revision += 1
                    self._last_good_bytes = raw
                    self._last_good_source = "external"
                    self._last_applied_at = self._clock()
                    self._last_applied_source = "external"
                    self._external_error = None
                    event = ConfigEvent(
                        kind="applied",
                        source="external",
                        config=new_config,
                        revision=self._revision,
                        full_refresh_requested=True,
                    )
        if event is not None:
            self._emit(event)
        return event

    # -- watcher thread -----------------------------------------------------

    def start_watching(self) -> None:
        """Start the background polling thread (idempotent)."""

        with self._lock:
            self._require_loaded()
            if self._watcher_thread is not None and self._watcher_thread.is_alive():
                return
            self._watcher_stop.clear()
            thread = threading.Thread(
                target=self._watch_loop,
                name=f"helperdisplay-config-watch:{self._path.name}",
                daemon=True,
            )
            self._watcher_thread = thread
            thread.start()

    def stop_watching(self, *, timeout: float | None = 2.0) -> None:
        """Signal the polling thread to stop and wait briefly for it to exit."""

        with self._lock:
            thread = self._watcher_thread
            self._watcher_stop.set()
            self._watcher_thread = None
        if thread is not None and thread is not threading.current_thread():
            thread.join(timeout=timeout)

    def _watch_loop(self) -> None:
        while not self._watcher_stop.wait(self._watch_interval):
            try:
                self.poll()
            except Exception:  # pragma: no cover - defensive; keep watching
                logger.exception("config watcher poll failed; continuing")

    # -- helpers ------------------------------------------------------------

    def _require_loaded(self) -> Config:
        if not self._loaded or self._config is None:
            raise RuntimeError("ConfigStore.load() must be called before use")
        return self._config

    def _stat_signature(self, path: Path) -> tuple[Any, ...] | None:
        try:
            st = path.stat()
        except OSError:
            return None
        return ("file", st.st_mtime_ns, st.st_size)

    def _current_file_fingerprint(self) -> tuple[Any, ...]:
        try:
            raw = self._path.read_bytes()
        except FileNotFoundError:
            return ("missing",)
        except OSError as error:
            return ("unreadable", error.errno)
        return self._fingerprint_for_bytes(raw, self._stat_signature(self._path))

    @staticmethod
    def _fingerprint_for_bytes(raw: bytes, stat_signature: tuple[Any, ...] | None) -> tuple[Any, ...]:
        digest = hashlib.sha256(raw).hexdigest()
        if stat_signature is None:
            # We know the bytes (e.g. just wrote them) even if stat failed.
            return ("content", digest)
        kind, mtime_ns, size = stat_signature
        return (kind, mtime_ns, size, digest)

    def _write_atomic(self, target: Path, data: bytes, *, mode: int) -> None:
        """Write bytes to ``target`` via temp file + fsync + atomic replace."""

        parent = target.parent
        parent.mkdir(parents=True, exist_ok=True)
        fd, temp_name = tempfile.mkstemp(prefix=f".{target.name}.", suffix=".tmp", dir=parent)
        temp_path = Path(temp_name)
        try:
            with os.fdopen(fd, "wb") as handle:
                handle.write(data)
                handle.flush()
                os.fsync(handle.fileno())
            try:
                os.chmod(temp_path, mode)
            except OSError:  # pragma: no cover - e.g. unsupported filesystem
                logger.debug("could not chmod temp config file %s", temp_path, exc_info=True)
            os.replace(temp_path, target)
            self._fsync_directory(parent)
        except BaseException:
            try:
                temp_path.unlink(missing_ok=True)
            except OSError:
                pass
            raise

    @staticmethod
    def _fsync_directory(directory: Path) -> None:
        # POSIX only; best effort so durability failures do not break saves on
        # platforms/filesystems that do not support directory fsync.
        if os.name != "posix":  # pragma: no cover - platform dependent
            return
        try:
            dir_fd = os.open(directory, os.O_RDONLY)
        except OSError:  # pragma: no cover
            return
        try:
            os.fsync(dir_fd)
        except OSError:  # pragma: no cover
            pass
        finally:
            os.close(dir_fd)
