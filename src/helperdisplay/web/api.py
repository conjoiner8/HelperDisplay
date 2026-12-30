"""JSON API for the LAN web UI (Phase 4B–4H).

All endpoints follow the contract in ``docs/ARCHITECTURE.md`` §7.2. State
changes go through :class:`ConfigStore` (atomic, validated, last-good
preserved); previews and postcode lookups never write the config. Secrets are
never present in config, status or backup payloads.
"""

from __future__ import annotations

import io
import json
import logging
from datetime import datetime, timezone
from typing import Any

from flask import Blueprint, current_app, jsonify, request, send_file

from ..app import detect_lan_url
from ..config import (
    ConfigValidationError,
    config_to_dict,
    parse_config_json,
    validate_config_data,
)
from ..providers.http import ProviderError

logger = logging.getLogger(__name__)


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _runtime() -> Any:
    return current_app.extensions["helperdisplay"]


def _iso_dt(value: datetime | None) -> str | None:
    if value is None:
        return None
    if value.tzinfo is None or value.utcoffset() is None:
        value = value.replace(tzinfo=timezone.utc)
    return value.astimezone(timezone.utc).isoformat().replace("+00:00", "Z")


def error_response(
    code: str,
    message: str,
    status: int,
    *,
    issues: list[dict[str, Any]] | None = None,
):
    """Consistent JSON error envelope, optionally with field-level issues."""

    error: dict[str, Any] = {"code": code, "message": message}
    body: dict[str, Any] = {"error": error}
    if issues is not None:
        error["issues"] = issues
        body["issues"] = issues
    return jsonify(body), status


def _issue_dicts(error: ConfigValidationError) -> list[dict[str, Any]]:
    return [issue.as_dict() for issue in error.issues]


def _json_payload():
    payload = request.get_json(silent=True)
    if payload is None:
        return None, error_response("invalid_json", "A JSON request body is required", 400)
    return payload, None


def _unwrap_config(payload: Any) -> Any:
    """Accept either a raw config object or ``{"config": {...}}``."""

    if (
        isinstance(payload, dict)
        and "config" in payload
        and "schema_version" not in payload
        and isinstance(payload["config"], dict)
    ):
        return payload["config"]
    return payload


def _validated_config(data: Any) -> Any:
    if isinstance(data, (str, bytes)):
        return parse_config_json(data)
    return validate_config_data(data)


def _saved_config_payload(store: Any, saved: Any) -> dict[str, Any]:
    config_dict = config_to_dict(saved)
    # Include the canonical config under "config" (and mirror top-level fields
    # for clients that expect the saved document directly).
    payload: dict[str, Any] = {
        "ok": True,
        "config": config_dict,
        "revision": store.revision,
        "last_applied_source": store.last_applied_source,
        "full_refresh_requested": True,
    }
    for key, value in config_dict.items():
        payload.setdefault(key, value)
    return payload


def _web_port(runtime: Any) -> int:
    server = getattr(runtime.app, "web_server", None)
    if server is not None and getattr(server, "running", False):
        return int(server.port)
    return int(runtime.store.config.web.port)


def build_status_payload(runtime: Any) -> dict[str, Any]:
    """Combine refresh, config, web and data health into a JSON-safe payload."""

    store = runtime.store
    app = runtime.app
    config = store.config
    refresh = app.status()
    data_service = runtime.data_service
    data_status = data_service.status(config) if data_service is not None else None
    port = _web_port(runtime)
    lan_url = detect_lan_url(port)
    trains_configured = bool(
        data_service is not None and data_service.trains.configured
    )

    errors: list[dict[str, Any]] = []
    for issue in store.boot_issues:
        errors.append(
            {
                "source": "config_boot",
                "path": issue.path,
                "message": issue.message,
                "type": issue.type,
            }
        )
    external_error = store.external_error
    if external_error is not None:
        for issue in external_error.issues:
            errors.append(
                {
                    "source": "config_external_edit",
                    "path": issue.path,
                    "message": issue.message,
                    "type": issue.type,
                    "detected_at": _iso_dt(external_error.detected_at),
                }
            )
    if refresh.get("last_error"):
        errors.append({"source": "display", "message": refresh["last_error"]})
    if data_status is not None:
        for location_id, section in (data_status.get("weather") or {}).items():
            if section.get("last_error") and section.get("status") in ("unavailable", "unresolved"):
                errors.append(
                    {
                        "source": f"weather.{location_id}",
                        "message": section["last_error"],
                    }
                )
        for crs, section in ((data_status.get("trains") or {}).get("stations") or {}).items():
            if (
                section.get("last_error")
                and section.get("status")
                in ("unavailable", "not_configured", "pending")
            ):
                errors.append(
                    {
                        "source": f"trains.{crs}",
                        "message": section["last_error"],
                    }
                )

    generated_at = (
        data_status.get("generated_at")
        if data_status is not None
        else _iso_dt(datetime.now(timezone.utc))
    )
    payload: dict[str, Any] = {
        **refresh,
        "schema_version": 1,
        "generated_at": generated_at,
        "web": {
            "url": lan_url,
            "port": port,
            "host": getattr(getattr(app, "web_server", None), "host", None),
        },
        "web_url": lan_url,
        "config": {
            "revision": store.revision,
            "last_applied_at": _iso_dt(store.last_applied_at),
            "last_applied_source": store.last_applied_source,
            "boot_used_backup": store.boot_used_backup,
            "boot_issues": [issue.as_dict() for issue in store.boot_issues],
            "external_error": (
                {
                    "issues": [issue.as_dict() for issue in external_error.issues],
                    "detected_at": _iso_dt(external_error.detected_at),
                    "content_sha256": external_error.content_sha256,
                }
                if external_error is not None
                else None
            ),
        },
        "data_enabled": data_service is not None,
        "trains_configured": trains_configured,
        "train_api_key_configured": trains_configured,
        "data": data_status,
        "weather": (data_status.get("weather") if data_status is not None else {}) or {},
        "trains": (
            data_status.get("trains")
            if data_status is not None
            else {
                "configured": False,
                "source": "National Rail",
                "message": "Live data is not enabled (start with --live-data)",
                "stations": {},
            }
        ),
        "geocoding": (data_status.get("geocoding") if data_status is not None else {}) or {},
        "errors": errors,
    }
    return payload


def _render_preview_png(runtime: Any, config: Any):
    frame = runtime.app.render_draft(config)
    buffer = io.BytesIO()
    frame.image.save(buffer, format="PNG", optimize=False)
    buffer.seek(0)
    response = send_file(
        buffer,
        mimetype="image/png",
        download_name="helperdisplay-preview.png",
        max_age=0,
    )
    if frame.warnings:
        response.headers["X-Layout-Warnings"] = json.dumps(
            list(frame.warnings), ensure_ascii=True
        )
    return response


# ---------------------------------------------------------------------------
# Blueprint
# ---------------------------------------------------------------------------


def create_api_blueprint() -> Blueprint:
    api = Blueprint("api", __name__, url_prefix="/api")

    @api.get("/status")
    def get_status():
        return jsonify(build_status_payload(_runtime()))

    @api.get("/config")
    def get_config():
        runtime = _runtime()
        return jsonify(config_to_dict(runtime.store.config))

    @api.put("/config")
    def put_config():
        runtime = _runtime()
        payload, error = _json_payload()
        if error is not None:
            return error
        data = _unwrap_config(payload)
        try:
            draft = _validated_config(data)
            saved = runtime.store.save(draft)
        except ConfigValidationError as validation_error:
            return error_response(
                "validation_error",
                str(validation_error),
                400,
                issues=_issue_dicts(validation_error),
            )
        return jsonify(_saved_config_payload(runtime.store, saved))

    @api.get("/preview")
    def get_preview():
        runtime = _runtime()
        return _render_preview_png(runtime, runtime.store.config)

    @api.post("/preview")
    def post_preview():
        runtime = _runtime()
        payload, error = _json_payload()
        if error is not None:
            return error
        data = _unwrap_config(payload)
        try:
            draft = _validated_config(data)
        except ConfigValidationError as validation_error:
            return error_response(
                "validation_error",
                str(validation_error),
                400,
                issues=_issue_dicts(validation_error),
            )
        try:
            return _render_preview_png(runtime, draft)
        except Exception:  # noqa: BLE001 - report a JSON error for API clients
            logger.exception("preview render failed")
            return error_response("render_error", "Could not render the draft preview", 500)

    @api.post("/postcode/lookup")
    def lookup_postcode():
        runtime = _runtime()
        payload, error = _json_payload()
        if error is not None:
            return error
        if not isinstance(payload, dict):
            return error_response("invalid_request", "Expected a JSON object", 400)
        postcode = payload.get("postcode")
        if not isinstance(postcode, str) or not postcode.strip():
            return error_response(
                "invalid_postcode",
                "Enter a UK postcode to look up",
                400,
                issues=[{"path": "postcode", "message": "postcode is required", "type": "missing"}],
            )
        refresh = payload.get("refresh", False)
        if not isinstance(refresh, bool):
            return error_response("invalid_request", "refresh must be a boolean", 400)
        service = runtime.postcode_service
        if service is None:
            return error_response(
                "postcode_service_unavailable",
                "Postcode lookup is not available",
                503,
            )
        try:
            resolved = service.resolve(postcode, refresh=refresh)
        except ProviderError as provider_error:
            if provider_error.code in ("invalid_postcode",):
                status = 400
            elif provider_error.code == "postcode_not_found":
                status = 404
            elif provider_error.code == "in_flight":
                status = 409
            elif provider_error.code == "state_error":
                status = 503
            else:
                status = 502
            return error_response(provider_error.code, provider_error.message, status)
        return jsonify(
            {
                "ok": True,
                "resolved": True,
                "postcode": resolved.postcode,
                "latitude": resolved.coordinates.latitude,
                "longitude": resolved.coordinates.longitude,
                "coordinates": resolved.coordinates.as_dict(),
                "source": resolved.source,
                "resolved_at": _iso_dt(resolved.resolved_at),
                "cached": resolved.cached,
            }
        )

    @api.post("/refresh")
    def request_refresh():
        runtime = _runtime()
        payload = request.get_json(silent=True)
        if payload is None:
            payload = {}
        if not isinstance(payload, dict):
            return error_response("invalid_request", "Expected a JSON object", 400)
        full = payload.get("full", False)
        if not isinstance(full, bool):
            return error_response("invalid_request", "full must be a boolean", 400)
        runtime.app.request_refresh(full=full, reason="manual")
        return jsonify({"ok": True, "requested": True, "full": full, "reason": "manual"})

    @api.get("/config/backup")
    def download_backup():
        runtime = _runtime()
        raw = runtime.store.last_good_bytes
        if raw is None:
            raw = runtime.store.config.model_dump_json(indent=2).encode("utf-8") + b"\n"
        response = current_app.response_class(raw, mimetype="application/json")
        response.headers["Content-Disposition"] = (
            'attachment; filename="helperdisplay-config.json"'
        )
        return response

    @api.post("/config/restore")
    def restore_config():
        runtime = _runtime()
        payload, error = _json_payload()
        if error is not None:
            return error
        data = _unwrap_config(payload)
        try:
            restored = runtime.store.restore(data)
        except ConfigValidationError as validation_error:
            return error_response(
                "validation_error",
                str(validation_error),
                400,
                issues=_issue_dicts(validation_error),
            )
        return jsonify(_saved_config_payload(runtime.store, restored))

    return api
