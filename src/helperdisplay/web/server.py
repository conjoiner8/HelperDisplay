"""LAN-only Flask/Waitress web UI and JSON API (Phase 4).

The server is started inside the application process on a daemon thread and
shares the same config store, refresh coordinator and optional data service as
the display. It never touches the SPI device directly. State-changing requests
must be same-origin JSON; all pages and assets are bundled locally.
"""

from __future__ import annotations

import logging
import threading
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Any, Callable
from urllib.parse import urlsplit

from flask import Flask, jsonify, render_template, request
from werkzeug.exceptions import HTTPException
from waitress import create_server

from .. import limits
from ..app import detect_lan_url
from ..config import config_to_dict
from ..providers.postcodes import PostcodeService
from ..state import StateStore
from .api import build_status_payload, create_api_blueprint

if TYPE_CHECKING:
    from ..config import ConfigStore
    from ..providers.service import DataService
    from ..app import SimulatorApp

logger = logging.getLogger(__name__)

DEFAULT_WEB_HOST = "0.0.0.0"
DEFAULT_WEB_PORT = 8080
MAX_REQUEST_BYTES = 64 * 1024
UNSAFE_METHODS = frozenset({"POST", "PUT", "PATCH", "DELETE"})

WEB_DIR = Path(__file__).resolve().parent
TEMPLATE_DIR = WEB_DIR / "templates"
STATIC_DIR = WEB_DIR / "static"

DAY_LABELS = {
    "mon": "Monday",
    "tue": "Tuesday",
    "wed": "Wednesday",
    "thu": "Thursday",
    "fri": "Friday",
    "sat": "Saturday",
    "sun": "Sunday",
}

DEFAULT_HUBS = (
    ("VIC", "London Victoria"),
    ("LBG", "London Bridge"),
    ("BFR", "London Blackfriars"),
    ("CTK", "City Thameslink"),
    ("ZFD", "Farringdon"),
    ("STP", "London St Pancras International"),
)
HUB_NAMES = dict(DEFAULT_HUBS)


@dataclass(frozen=True)
class WebRuntime:
    """Shared, non-secret application state available to Flask handlers."""

    store: ConfigStore
    app: SimulatorApp
    data_service: DataService | None = None
    postcode_service: PostcodeService | None = None


def _same_origin(value: str) -> bool:
    parsed = urlsplit(value)
    return (
        parsed.scheme in ("http", "https")
        and parsed.netloc.lower() == request.host.lower()
    )


def _validate_write_request() -> tuple[Any, int] | None:
    """Reject cross-origin or non-JSON state-changing requests.

    Requiring ``application/json`` prevents simple HTML forms from submitting
    state changes, and checking Origin/Referer plus omitting CORS headers blocks
    cross-origin fetch/XHR without any session or CSRF token.
    """

    origin = request.headers.get("Origin")
    referer = request.headers.get("Referer")
    if origin is not None and not _same_origin(origin):
        return jsonify(error={"code": "forbidden_origin", "message": "Cross-origin requests are not allowed"}), 403
    if origin is None and referer is not None and not _same_origin(referer):
        return jsonify(error={"code": "forbidden_origin", "message": "Cross-origin requests are not allowed"}), 403
    if not request.is_json:
        return jsonify(error={"code": "unsupported_media_type", "message": "JSON request body required"}), 415
    return None


def _fallback_postcode_service(store: Any) -> PostcodeService | None:
    """Allow Look up in offline simulator runs that have no DataService.

    Uses the sibling ``state.json`` (the same cache location as live-data mode)
    so successful lookups are persisted and reused. Config is never touched.
    """

    try:
        state_store = StateStore(store.path.with_name("state.json"))
        state_store.load()
        return PostcodeService(state_store)
    except Exception:  # noqa: BLE001 - lookup is optional when data is disabled
        logger.exception("could not create fallback postcode service")
        return None


def create_app(
    store: ConfigStore,
    app: SimulatorApp,
    data_service: DataService | None = None,
) -> Flask:
    """Build the Flask app for the LAN UI and JSON API."""

    flask_app = Flask(
        __name__,
        template_folder=str(TEMPLATE_DIR),
        static_folder=str(STATIC_DIR),
    )
    flask_app.config["MAX_CONTENT_LENGTH"] = MAX_REQUEST_BYTES
    flask_app.config["JSON_SORT_KEYS"] = False

    postcode_service = (
        data_service.postcodes
        if data_service is not None
        else _fallback_postcode_service(store)
    )
    runtime = WebRuntime(
        store=store,
        app=app,
        data_service=data_service,
        postcode_service=postcode_service,
    )
    flask_app.extensions["helperdisplay"] = runtime
    flask_app.register_blueprint(create_api_blueprint())

    @flask_app.before_request
    def guard_write_requests():
        if request.method in UNSAFE_METHODS:
            return _validate_write_request()
        return None

    @flask_app.after_request
    def set_security_headers(response):
        response.headers["X-Content-Type-Options"] = "nosniff"
        response.headers["X-Frame-Options"] = "DENY"
        response.headers["Referrer-Policy"] = "same-origin"
        response.headers["Cache-Control"] = "no-store"
        response.headers["Content-Security-Policy"] = (
            "default-src 'self'; img-src 'self' data: blob:; style-src 'self'; "
            "script-src 'self'; base-uri 'self'; frame-ancestors 'none'"
        )
        return response

    def _wants_json() -> bool:
        return request.path.startswith("/api/") or "application/json" in request.headers.get("Accept", "")

    @flask_app.errorhandler(HTTPException)
    def handle_http_error(error: HTTPException):
        if _wants_json():
            return jsonify(error={"code": error.name.lower().replace(" ", "_"), "message": error.description}), error.code or 500
        return render_template("error.html", code=error.code, message=error.description, limits=limits), error.code or 500

    @flask_app.errorhandler(Exception)
    def handle_unexpected_error(error: Exception):
        logger.exception("unhandled web request error")
        if _wants_json():
            return jsonify(error={"code": "internal_error", "message": "Internal server error"}), 500
        return render_template("error.html", code=500, message="Internal server error", limits=limits), 500

    def _page_context(**extra: Any) -> dict[str, Any]:
        config = store.config
        payload = build_status_payload(runtime)
        configured_hubs = list(config.trains.central_london_crs)
        hub_options = [
            {"code": code, "name": name, "checked": code in configured_hubs}
            for code, name in DEFAULT_HUBS
        ]
        for code in configured_hubs:
            if code not in HUB_NAMES:
                hub_options.append(
                    {"code": code, "name": "Custom hub", "checked": True}
                )
        context: dict[str, Any] = {
            "config": config_to_dict(config),
            "limits": limits,
            "weekdays": limits.WEEKDAYS,
            "day_labels": DAY_LABELS,
            "hub_options": hub_options,
            "known_hub_names": HUB_NAMES,
            "status": payload,
            "lan_url": payload.get("web_url"),
        }
        context.update(extra)
        return context

    @flask_app.get("/")
    @flask_app.get("/status")
    def status_page():
        return render_template("status.html", **_page_context())

    @flask_app.get("/rota")
    def rota_page():
        return render_template("rota.html", **_page_context())

    @flask_app.get("/stations")
    def stations_page():
        return render_template("stations.html", **_page_context())

    @flask_app.get("/weather")
    def weather_page():
        return render_template("weather.html", **_page_context())

    @flask_app.get("/settings")
    @flask_app.get("/display")
    def settings_page():
        return render_template("settings.html", **_page_context())

    @flask_app.get("/backup")
    def backup_page():
        return render_template("backup.html", **_page_context())

    return flask_app


class WebServer:
    """Own the Waitress serve loop on one daemon thread."""

    def __init__(
        self,
        wsgi_app: Any,
        *,
        host: str = DEFAULT_WEB_HOST,
        port: int = DEFAULT_WEB_PORT,
        threads: int = 4,
        server_factory: Callable[..., Any] = create_server,
    ) -> None:
        self._server = server_factory(
            wsgi_app,
            host=host,
            port=port,
            threads=threads,
            clear_untrusted_proxy_headers=True,
            expose_tracebacks=False,
            ident="HelperDisplay",
        )
        self.host = host
        self.port = int(self._server.effective_port)
        self._thread = threading.Thread(target=self._run, name="helperdisplay-web", daemon=True)
        self._lock = threading.Lock()
        self._started = False

    def _run(self) -> None:
        try:
            self._server.run()
        except Exception:  # noqa: BLE001 - keep the process alive; logged for diagnosis
            logger.exception("web server loop failed")

    def start(self) -> None:
        with self._lock:
            if self._started:
                raise RuntimeError("WebServer is already running")
            self._thread.start()
            self._started = True

    def stop(self, *, timeout: float = 5.0) -> None:
        with self._lock:
            if not self._started:
                return
            self._started = False
        self._server.close()
        self._thread.join(timeout=timeout)
        if self._thread.is_alive():
            logger.warning("web server did not stop within %.1fs", timeout)

    @property
    def running(self) -> bool:
        return self._started and self._thread.is_alive()
