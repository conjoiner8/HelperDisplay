"""Tests for the complete Phase 4 web API, pages and security behaviour."""

from __future__ import annotations

import copy
import io
from datetime import datetime, timezone
from types import SimpleNamespace

import pytest
from PIL import Image

from helperdisplay.app import SimulatorApp
from helperdisplay.config import ConfigStore, config_to_dict, validate_config_data
from helperdisplay.display.simulator import SimulatorDisplay
from helperdisplay.providers.http import ProviderError
from helperdisplay.providers.postcodes import ResolvedPostcode
from helperdisplay.state import Coordinates, State, StateStore
from helperdisplay.web.server import create_app

FIXED_UTC = datetime(2026, 12, 28, 9, 15, tzinfo=timezone.utc)


class FakePostcodes:
    def __init__(self):
        self.calls = []
        self.fail = None

    def resolve(self, postcode, *, refresh=False):
        self.calls.append((postcode, refresh))
        if self.fail is not None:
            raise self.fail
        if "".join(postcode.upper().split()) == "W85SE":
            coords = Coordinates(51.501578, -0.191091)
            normalized = "W8 5SE"
        else:
            coords = Coordinates(51.362261, -0.154094)
            normalized = "SM6 0BB"
        return ResolvedPostcode(
            postcode=normalized,
            coordinates=coords,
            source="postcodes.io",
            resolved_at=FIXED_UTC,
            cached=False,
        )


class FakeDataService:
    def __init__(self, postcodes=None, configured=True):
        self.postcodes = postcodes or FakePostcodes()
        self.trains = SimpleNamespace(configured=configured)
        self.state_store = SimpleNamespace(state=State())

    def status(self, config):
        return {
            "schema_version": 1,
            "generated_at": "2026-12-28T09:15:00Z",
            "geocoding": {},
            "weather": {
                "home": {
                    "label": config.weather.locations.home.label,
                    "mode": config.weather.locations.home.mode,
                    "status": "pending",
                    "resolution": None,
                    "last_error": None,
                },
                "central_london": {
                    "label": config.weather.locations.central_london.label,
                    "mode": config.weather.locations.central_london.mode,
                    "status": "pending",
                    "resolution": None,
                    "last_error": None,
                },
            },
            "trains": {
                "configured": self.trains.configured,
                "source": "National Rail",
                "message": None,
                "stations": {},
            },
        }


def make_client(tmp_path, *, data_service=None):
    store = ConfigStore(tmp_path / "config.json")
    store.load()
    app = SimulatorApp(
        store,
        SimulatorDisplay(tmp_path / "sim"),
        wall_clock=lambda: FIXED_UTC,
        data_service=data_service,
    )
    client = create_app(store, app, data_service).test_client()
    return store, app, client


def test_all_pages_render_local_assets(tmp_path):
    _, _, client = make_client(tmp_path)
    for path in ("/", "/rota", "/stations", "/weather", "/settings", "/backup"):
        response = client.get(path)
        body = response.get_data(as_text=True)
        assert response.status_code == 200, path
        assert "HelperDisplay" in body
        assert "/static/style.css" in body
        assert "/static/app.js" in body
        assert "https://" not in body
        assert "cdn." not in body.lower()


def test_status_api_shape_and_no_secrets(tmp_path):
    data = FakeDataService()
    _, app, client = make_client(tmp_path, data_service=data)
    response = client.get("/api/status")
    assert response.status_code == 200
    payload = response.get_json()
    assert payload["schema_version"] == 1
    assert payload["trains_configured"] is True
    assert payload["train_api_key_configured"] is True
    assert payload["data_enabled"] is True
    assert payload["refresh_count"] == 0
    assert "web_url" in payload
    assert payload["config"]["revision"] == 0
    assert isinstance(payload["errors"], list)
    assert "secret" not in response.get_data(as_text=True).lower()


def test_config_get_put_validation_and_backup_restore(tmp_path, config_dict):
    store, app, client = make_client(tmp_path)
    assert client.get("/api/config").get_json() == config_dict

    draft = copy.deepcopy(config_dict)
    draft["children"][0]["name"] = "Alice"
    response = client.put("/api/config", json=draft)
    assert response.status_code == 200
    assert response.get_json()["config"]["children"][0]["name"] == "Alice"
    assert response.get_json()["children"][0]["name"] == "Alice"
    assert store.config.children[0].name == "Alice"

    invalid = copy.deepcopy(draft)
    invalid["children"][0]["name"] = ""
    response = client.put("/api/config", json=invalid)
    assert response.status_code == 400
    payload = response.get_json()
    assert payload["error"]["code"] == "validation_error"
    assert payload["issues"]
    assert store.config.children[0].name == "Alice"

    backup = client.get("/api/config/backup")
    assert backup.status_code == 200
    assert "attachment" in backup.headers["Content-Disposition"]
    restore_payload = backup.get_json()
    assert restore_payload["children"][0]["name"] == "Alice"

    restore_payload["children"][0]["name"] = "Bob"
    restored = client.post("/api/config/restore", json=restore_payload)
    assert restored.status_code == 200
    assert store.config.children[0].name == "Bob"
    assert store.last_applied_source == "restore"

    bad_restore = client.post("/api/config/restore", json={"schema_version": 1})
    assert bad_restore.status_code == 400
    assert store.config.children[0].name == "Bob"


def test_preview_returns_648x480_png_and_rejects_invalid(tmp_path, config_dict):
    _, _, client = make_client(tmp_path)
    response = client.post("/api/preview", json=config_dict)
    assert response.status_code == 200
    assert response.mimetype == "image/png"
    image = Image.open(io.BytesIO(response.data))
    assert image.size == (648, 480)
    assert image.mode == "1"

    current = client.get("/api/preview")
    assert current.status_code == 200
    assert Image.open(io.BytesIO(current.data)).size == (648, 480)

    invalid = copy.deepcopy(config_dict)
    invalid["display"]["full_refresh_minutes"] = 1
    response = client.post("/api/preview", json=invalid)
    assert response.status_code == 400
    assert response.get_json()["error"]["code"] == "validation_error"


def test_manual_coordinates_preview_and_save(tmp_path, config_dict):
    store, _, client = make_client(tmp_path)
    draft = copy.deepcopy(config_dict)
    draft["weather"]["locations"]["home"] = {
        "label": "Home",
        "latitude": 51.3623,
        "longitude": -0.1541,
    }
    assert client.post("/api/preview", json=draft).status_code == 200
    assert client.put("/api/config", json=draft).status_code == 200
    assert store.config.weather.locations.home.mode == "coordinates"

    bad = copy.deepcopy(draft)
    bad["weather"]["locations"]["home"]["postcode"] = "SM6 0BB"
    response = client.put("/api/config", json=bad)
    assert response.status_code == 400
    assert store.config.weather.locations.home.mode == "coordinates"


def test_postcode_lookup_success_failure_and_no_config_write(tmp_path, config_dict):
    postcodes = FakePostcodes()
    data = FakeDataService(postcodes)
    store, _, client = make_client(tmp_path, data_service=data)
    original = config_to_dict(store.config)

    response = client.post("/api/postcode/lookup", json={"postcode": "w8 5se"})
    assert response.status_code == 200
    payload = response.get_json()
    assert payload["postcode"] == "W8 5SE"
    assert payload["latitude"] == pytest.approx(51.501578)
    assert payload["longitude"] == pytest.approx(-0.191091)
    assert postcodes.calls == [("w8 5se", False)]
    assert config_to_dict(store.config) == original

    postcodes.fail = ProviderError("postcode_not_found", "postcode W8 5SE was not found")
    response = client.post("/api/postcode/lookup", json={"postcode": "W8 5SE"})
    assert response.status_code == 404
    assert response.get_json()["error"]["code"] == "postcode_not_found"
    assert config_to_dict(store.config) == original

    postcodes.fail = ProviderError("invalid_postcode", "not a valid UK postcode")
    response = client.post("/api/postcode/lookup", json={"postcode": "nope"})
    assert response.status_code == 400
    assert response.get_json()["error"]["code"] == "invalid_postcode"

    response = client.post("/api/postcode/lookup", json={"postcode": ""})
    assert response.status_code == 400


def test_refresh_endpoint_uses_coordinator(tmp_path):
    store, app, client = make_client(tmp_path)
    requests = []
    app.request_refresh = lambda *, full=False, reason="manual": requests.append((full, reason))
    response = client.post("/api/refresh", json={})
    assert response.status_code == 200
    assert response.get_json()["requested"] is True
    assert requests == [(False, "manual")]

    response = client.post("/api/refresh", json={"full": True})
    assert response.status_code == 200
    assert requests[-1] == (True, "manual")


def test_api_write_security_guards(tmp_path):
    _, _, client = make_client(tmp_path)
    assert client.post("/api/refresh", data="x=1", content_type="application/x-www-form-urlencoded").status_code == 415
    assert client.post("/api/refresh", json={}, headers={"Origin": "http://evil.example"}).status_code == 403
    assert client.delete("/api/config").status_code == 415
    assert client.get("/api/not-there").get_json()["error"]["code"] == "not_found"


def test_routes_alias_and_error_page(tmp_path):
    _, _, client = make_client(tmp_path)
    assert client.get("/status").status_code == 200
    assert client.get("/display").status_code == 200
    page = client.get("/does-not-exist")
    assert page.status_code == 404
    assert "Error 404" in page.get_data(as_text=True)
