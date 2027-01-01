# HelperDisplay — Technical Architecture

**Status:** Approved · **Version:** 1.0 · **Date:** 25 December 2026

Version 1.0 is the approved technical design. It incorporates the feedback and confirmations received on 25 December 2026: confirmed V2 panel and 40-pin header, push-button shutdown on wall power, Wallington (`WLT`)/Carshalton (`CSH`), postcode-based weather locations, uniform/kit fields, no web login, and Rail Data Marketplace registration by the owner.

This document explains how the system will be built. Product behaviour and scope are in [PLAN.md](PLAN.md); the decision log is in [DECISIONS.md](DECISIONS.md). Where this document names a specific pin, path, service or station code, it is the approved design to be verified during Phase 1/2/3 and at hardware bring-up.

**Phase 1 (foundation) and Phase 2 (data adapters) are implemented and awaiting owner review.** Phase 2 live train-board verification is pending the Rail Data Marketplace Consumer key; postcode and weather providers were smoke-tested live. **Phase 3A (renderer foundation), 3B (edge cases/fit rules), 3C (refresh policy and coordinator), 3D (Waveshare V2 adapter and bring-up smoke sequence), Phase 4 (LAN web UI and JSON API) and Phase 5 (systemd units, installer, boot start and shutdown-button daemon)** are implemented; on-device hardware verification and on-LAN phone/laptop verification are pending. **Phase 6 handover documentation is prepared** in [HANDOVER.md](HANDOVER.md), [INSTALL.md](INSTALL.md), [OPERATIONS.md](OPERATIONS.md), [TROUBLESHOOTING.md](TROUBLESHOOTING.md) and [ACCEPTANCE.md](ACCEPTANCE.md); the 72-hour soak, planned display readability updates and final acceptance remain. Implementation choices are recorded in [DECISIONS.md](DECISIONS.md#6-phase-3a3b3c3d-implementation-notes-for-review), [DECISIONS.md](DECISIONS.md#7-phase-4-implementation-notes-for-review), [DECISIONS.md](DECISIONS.md#8-phase-5-implementation-notes-for-review) and [DECISIONS.md](DECISIONS.md#10-phase-6-handover-documentation-notes).

## 1. Target platform and constraints

| Item | Decision / constraint |
| --- | --- |
| Computer | Raspberry Pi Zero 2 W, 512 MB RAM, quad-core ARM, 40-pin header fitted, no battery-backed RTC |
| Network | 2.4 GHz Wi-Fi only (802.11n); kitchen coverage confirmed as good |
| OS | Current stable Raspberry Pi OS Lite (64-bit) at build time, time zone `Europe/London`, SPI enabled |
| Display | Waveshare 5.83" e-Paper HAT, monochrome, **V2 (648 × 480)** — confirmed by owner; verify at bring-up |
| Panel interface | SPI; 1-bit black/white; partial refresh supported; Waveshare lists a 5 s full refresh and much faster partial updates, both to be measured on the real panel |
| Application runtime | Python 3 in a virtual environment |
| Process model | One unprivileged app service + one small root shutdown-button service; both managed by systemd |
| Configuration | Validated JSON on the Pi + separate secrets environment file |
| Web UI | Server-rendered pages with a small amount of vanilla JavaScript; all assets bundled locally, no CDN |
| Power | Wall 5 V / 2.5 A micro-USB supply for build and acceptance; no battery management, UPS integration or soft-latch circuit |
| Persistence | No database. Config, last-good data snapshots and postcode-coordinate cache are small files |

### Hardware pin proposal

The Waveshare 5.83" e-Paper HAT uses the 40-pin header. Per Waveshare documentation for this HAT, the panel uses these BCM GPIOs: SPI CE0/MOSI/SCLK, DC 25, RST 17, BUSY 24, and PWR 18. Confirm against the actual board revision.

| Function | Proposal | Notes |
| --- | --- | --- |
| Display | Mount HAT on the fitted 40-pin header | Use the vendor `epd5in83_V2` driver path |
| Shutdown button | Momentary normally-open push button between **GPIO 5** (physical pin 29) and GND | Active-low with internal pull-up; ~50–200 ms software debounce; hold 3 s to shut down. Verify GPIO 5 is free and accessible with the HAT fitted; use a stacking header or solder to a pad if needed |
| Power | Micro-USB 5 V / 2.5 A wall supply | The button does not carry power. No soft-latch module, UPS or battery monitoring |

The kernel `gpio-shutdown` overlay will **not** be enabled, because the project shutdown daemon owns the button and provides hold-to-confirm plus the on-screen safe-to-power-off message.

### Preferred stack

- **Imaging/rendering:** Pillow on a 648 × 480 mode `1` image, bundled open-licence fonts with tabular numerals.
- **Web:** Flask served by Waitress; Pydantic for schema validation; HTML templates + vanilla JS/CSS.
- **Upstream HTTP:** `httpx` or `requests` with explicit connect/read timeouts.
- **GPIO:** `gpiozero`/`lgpio` for the shutdown button; the Waveshare-supplied Python driver (vendored at a pinned revision, with its licence) for the panel.
- **Tests:** `pytest`, golden PNG images, recorded/sanitised API fixtures, and a simulator display adapter.
- **Not used:** Chromium or any browser on the Pi, Node build tooling, Docker, a database, or an external frontend framework.

## 2. System overview

```text
                    Phone / laptop on the home LAN
                                |
                         HTTP, port 8080
                                v
  +--------------------------------------------------------------+
  | helperdisplay.service  (unprivileged user: helperdisplay)    |
  |                                                              |
  |  Web UI + JSON API  <------->  Config store                  |
  |          |                          |                        |
  |          | draft preview            | validated config       |
  |          v                          v                        |
  |      Renderer  <-----------  Refresh coordinator             |
  |          ^                       |          ^                |
  |          |                       |          |                |
  |          |                  Display worker  Data providers   |
  |          |                       |          |  (postcodes,   |
  |          |                       |          |   weather,     |
  |          |                       |          |   trains)      |
  |          +------ shared in-memory state ----+                |
  |                                  |                           |
  +----------------------------------|---------------------------+
                                     | SPI + GPIO
                                     v
                              Waveshare e-paper

  external: postcodes.io   Open-Meteo   National Rail Darwin   NTP
            (HTTPS)        (HTTPS)      (HTTPS)

  GPIO 5 push button ---> helperdisplay-shutdown.service (root)
                                     |
                                     +--> systemctl poweroff
                                            |
                                            +--> SIGTERM to display app
                                                 -> paints "safe to power off"
```

### Component responsibilities

| Component | Responsibility |
| --- | --- |
| **Config store** | Load, validate, watch, lock, atomically save and back up `config.json`; supply an immutable current snapshot; reject invalid web saves or direct edits without disturbing the working config |
| **Web UI + API** | Serve the LAN pages and JSON endpoints; build draft configs, request previews, look up postcodes, save/restore/backup; expose health and status; never touches SPI |
| **Data providers** | Resolve postcodes to coordinates; fetch and normalise Open-Meteo and Darwin LDBWS responses; cache per source/station; enforce freshness, timeouts and single-flight requests; persist last-good snapshots and the postcode cache |
| **Refresh coordinator** | Own the minute clock and refresh triggers; call providers; call the renderer; decide full vs partial vs no-op; coalesce duplicate requests; pass frames to the display worker |
| **Renderer** | Pure function of `(config, data snapshot, clock, layout)` producing a 1-bit 648 × 480 image, zone map and layout warnings; used identically for e-ink frames and web previews |
| **Display worker** | Sole owner of the SPI device and panel state; serialises refreshes; waits for busy; tracks counts since the last full refresh; handles panel errors/reinitialisation |
| **Shutdown daemon** | Separate root service; watches GPIO 5; on a 3 s hold requests `systemctl poweroff` once; logs the event |

Keeping the renderer and config pure/side-effect-free is deliberate: it makes previews, layout tests, golden images and simulator development possible without any hardware.

## 3. Data and content design

### 3.1 Weather and postcode lookup

Weather uses Open-Meteo, queried separately for two configured locations. A location in config has a `label` and **either** a UK `postcode` **or** a manual `latitude`/`longitude` pair (not both):

- **Home** default: `SM6 XXX`, resolved with postcodes.io to `51.362261, -0.154094`.
- **Central London** default: **London Bridge**, postcode `SE1 9SP`, resolved to `51.504676, -0.085980`. The documented Kensington High Street alternative is `W8 5SE`, resolved to `51.501578, -0.191091`. Its label remains user-configurable (default `Central London`).

**Resolution flow for a postcode location:**

1. Normalise the postcode (trim, uppercase, standard spacing) and validate its UK format.
2. Look up coordinates with `https://api.postcodes.io/postcodes/<postcode>` (no key; HTTPS; only the postcode is sent). Short connect/read timeout.
3. Cache the result in `state.json` under `geocoding` keyed by normalised postcode, alongside the source and resolution time.
4. Weather refreshes use the cached coordinates. The geocoder is **not** called on every weather refresh.
5. On lookup failure with no cached coordinates, the location is marked `unresolved`; that weather block shows `Location unresolved` and the web UI explains the failure and offers manual coordinates. A retry happens on the next explicit save/reload, not in a tight loop.

Manual-coordinate mode bypasses postcodes.io entirely. A postcode is never sent to Open-Meteo; only coordinates are.

**Weather data per location:** current temperature, current weather code, today's max/min temperature, today's maximum precipitation probability. Units: °C and local time (`Europe/London`).

- Normalised snapshot: `{location_id, fetched_at, current_temp_c, weather_code, high_c, low_c, rain_probability_pct, resolved_label, coordinates}`.
- Weather codes are mapped locally to a short English description and a built-in monochrome icon. Unknown codes fall back to a generic icon/description rather than raw numbers.
- Refresh every 30 minutes by default (configurable within safe limits), fetched asynchronously. A successful response is applied at the next minute paint or immediately after a config save; it never interrupts an in-progress panel refresh.
- Failure: retain last-good weather for up to 3 hours with an `Updated HH:MM` marker; beyond that, show `Weather unavailable`. Retries use capped backoff and do not hammer the API every minute.

### 3.2 Trains

- Source: National Rail Darwin Live Departure Board (LDBWS) JSON product via Rail Data Marketplace, using the free subscription Consumer key that the owner will register for. Exact endpoint and header details will be confirmed in the Phase 2 API spike.
- Default stations: **Wallington (`WLT`)** and **Carshalton (`CSH`, confirmed; not Carshalton Beeches)**.
- Default central hub list: `VIC` (London Victoria), `LBG` (London Bridge), `BFR` (London Blackfriars), `CTK` (City Thameslink), `ZFD` (Farringdon), `STP` (London St Pancras International). The list is stored in config and editable via the web UI or direct config edit; entries are validated three-letter CRS codes.
- One station board request per enabled station per poll, requested with enough rows to find the configured number of matching services after filtering (2 by default).
- **Filtering rule:** a departure is included when it calls at any CRS in `trains.central_london_crs`. Matching considers the service's subsequent calling points **and** its final destination. This includes:
  - Southern services from Wallington to London Victoria and London Bridge.
  - Southern services from Carshalton to London Victoria.
  - Thameslink services from Carshalton calling at Blackfriars, City Thameslink, Farringdon and St Pancras, including those continuing to St Albans City, Luton, Bedford or other destinations beyond London.
  - Other operators/services that call at a configured hub, without operator-specific rules (e.g. a peak service to London Bridge if one runs).
- **Through-train label:** for a matched service whose final destination is not itself in the hub list, add the last matching hub in calling-point order: `Final destination (via <hub>)`, e.g. `St Albans City (via St Pancras)`. Exact abbreviation/wrapping is part of layout fit tests. If a train's final destination is a hub, no "via" is added.
- Normalised departure fields: `scheduled_departure`, `expected_departure_or_status`, `destination_name`, `destination_crs`, `platform` (or `TBC`), `is_cancelled`, `calling_points`, `matched_hubs`, `via_hub`, `operator` (kept for diagnostics).
- Display mapping:
  - On time or unknown estimate → `On time` (or `Expected HH:MM` when the estimate differs from schedule).
  - Delayed with a new time → `Expected HH:MM`.
  - Cancelled → `Cancelled`.
  - Missing platform → `Plat TBC`.
- Polling: every 60 seconds, one in-flight request per station (`single-flight`), hard total deadline per poll. A station error is isolated: other stations still render. The board's own generation time and our fetch time are preserved for diagnostics.
- Freshness: data up to 3 minutes old may be displayed as live. Older data is replaced by `Live train data unavailable · last updated HH:MM`, never by stale departure times. When an API response is late or missing after a previously good poll, the last-good data remains visible only until its freshness window expires.
- Attribution: `National Rail` is shown on the dashboard and in the data-source section of the web UI, subject to the current RDM/National Rail terms.
- Credentials: `HELPERDISPLAY_RDM_CONSUMER_KEY` lives only in `/etc/helperdisplay/secrets.env`; if absent, the app still starts and shows trains as not configured/unavailable with a status hint. The owner registers and supplies the key; it is never committed to the repository or returned by the API.

**API spike requirements (Phase 2):** real responses for `WLT` and `CSH` must show complete calling points for the relevant London services and the Thameslink through services; verify that the filter produces the expected departures and that the `via` hub can be derived. If the public board omits or truncates calling points, the adapter will use the service-details endpoint for candidate services (or another verified path) before the filter is frozen.

### 3.3 Children's rota and uniform notes

- Stored only in local config. V1 is designed for **two children**; each child has a stable `id`, a display `name`, and entries for `mon`–`sun`.
- Each weekday entry contains:
  - `uniform`: a free-text daily uniform/what-to-pack note (for example `PE kit + trainers`, `Mufti`, `Normal uniform`). An empty string means no note.
  - `before`: an array of before-school activity strings.
  - `after`: an array of after-school activity strings.
- The renderer shows today's weekday only, using the Pi's local date in `Europe/London`.
- The display gives **Uniform / Pack** its own column next to Before school and After school, so packing needs are not buried in activity text. If an activity needs extra kit, that can be written in the uniform note or the activity text.
- Empty arrays and empty uniform notes render as a dash.
- Layout limits (maximum characters for uniform notes, items per activity list, characters per activity) are configuration constants chosen from real content during Phase 3. The validator and web UI enforce them so the screen cannot silently overflow; the UI preview shows the exact result. V1 schema supports at most two children; adding a third would be a layout revision.

### 3.4 Time and network address

- Time comes from the Pi system clock, kept accurate by `systemd-timesyncd`; there is no RTC. The app checks NTP synchronisation at boot.
- Before the clock is trustworthy, the header shows a waiting state (`--:--`, "Waiting for network time"). Once synchronised, the next tick paints real time. If NTP does not arrive within ~20 seconds at boot, the screen still appears with cached data and a clear waiting state.
- Scheduler ticks are computed in UTC and converted to `Europe/London` for display so daylight-saving changes do not cause duplicate or missed ticks.
- LAN address: the app finds the primary IPv4 address each render/network change and composes `http://<ip>:<port>`. If no LAN address is available, the footer shows `Wi-Fi not connected`. mDNS (`helperdisplay.local`) is an optional convenience, not the primary address; a DHCP reservation is recommended.

## 4. Refresh engine

**Phase 3C/3D implementation:** `scheduler.py` (`RefreshCoordinator`) implements this refresh engine. It is the sole owner of display-adapter calls on one worker thread, evaluates `Frame.zones` pixel diffs to choose full/partial/no-op, coalesces queued requests, waits for NTP at boot, performs bounded panel reinitialisation on errors and paints `render_shutdown_frame()` full on clean shutdown. `app.py` wires it to the config store, optional `DataService` and either the simulator or the `Waveshare5in83V2Display` adapter (`--hardware`), with `--panel-smoke` for on-device bring-up; the policy is unchanged between adapters.

### 4.1 Triggers and cadence

| Trigger | What happens |
| --- | --- |
| Boot | Load config + last-good snapshots + postcode cache; wait for NTP or timeout; fetch fresh data; paint first frame as a **full refresh** |
| Every minute, aligned to wall clock | Train poll completes before the tick where possible; weather applied if due; URL re-checked; clock/date updated; render and refresh if pixels changed |
| Weather refresh (default every 30 min) | Async fetch; new snapshot is shown at the next paint |
| Web save via web UI | Validate, save atomically, request an immediate refresh; a content/layout/uniform change uses a **full refresh** so new text is clean |
| Valid direct edit of `config.json` | Config store detects the change, validates and applies it like a web save, then requests a **full refresh** |
| Invalid direct edit of `config.json` | Keep the working config and last painted frame; leave the user's file untouched; show the validation error in the web status and log |
| Postcode resolution completes | Update the cached coordinates for that location, request a fresh weather fetch, and repaint when data arrives |
| Midnight rollover | New weekday rota/uniform is selected on the next tick (full refresh if the rota section changed materially) |
| Periodic clean-up | **Full refresh** when `full_refresh_minutes` (default 10) have elapsed or the partial count since the last full refresh reaches the same threshold; counter resets |
| No pixel change | No panel operation |
| Shutdown | Scheduler stops; worker finishes any in-flight panel operation, paints the safe-to-power-off frame with a full refresh, then closes the panel |

Train polling starts a few seconds before the minute boundary so the minute tick can paint on time with fresh data. A request that misses its deadline is ignored for that frame and retried on the next cycle; the clock is never held hostage by a slow upstream API. Refreshes never overlap: a new desired frame replaces any queued-but-not-started frame.

### 4.2 Partial vs full refresh

- The vendor flow for this panel initialises partial mode and then sends frames through a partial update path. The V1 adapter will therefore issue **full-frame partial updates** for minute changes, which avoids relying on undocumented window behaviour.
- Logical zones (`header`, `weather`, `trains`, `kids`, `footer`) are still compared so the engine knows whether anything except the clock changed and can log/measure update causes. If hardware testing shows a clear benefit, narrow partial windows can be added later for zones such as the clock; window x coordinates and widths would be rounded to multiples of 8 px. This is an optimisation, not a V1 dependency.
- Full refresh clears ghosting and resets the partial counter. The default 10-minute cadence is deliberately conservative; it will be tuned within a 5–60 minute range after measuring ghosting on the actual panel over a multi-hour test.
- The driver's BUSY line is always awaited with a timeout. The worker owns all panel access, so concurrent HTTP/preview requests cannot interleave SPI commands.

### 4.3 Failure handling and recovery

- Provider HTTP calls use short connect/read timeouts and capped retries; no unbounded queue. Postcode lookup, weather and each station train request are independent.
- A provider failure never blanks the whole dashboard; only its section shows a stale marker or unavailable message according to the freshness rules. An unresolved weather location shows `Location unresolved` only in that weather block; the other location still renders.
- Panel errors (BUSY timeout, SPI failure) are logged; the worker attempts a bounded reinitialise (full refresh baseline) and, if the panel remains unusable, lets systemd restart the service with backoff. It does not enter a tight retry loop that could stress the panel.
- Last-good weather/train snapshots, the active config and the postcode cache are persisted. After a reboot without internet, the app can show clearly aged weather (up to 3 h), resolved postcodes and config; train data is hidden as soon as its 3-minute window expires.
- Unhandled exceptions are logged and the service restarts automatically. Logs go to journald; no custom log rotation.

## 5. Rendering and layout

- Canvas: 648 × 480, landscape, 1-bit. Drawing uses Pillow with bundled fonts and programmatic line icons; no emoji fonts or runtime downloads.
- The renderer receives an immutable view of config and normalised data plus the current time, and returns the image, named zone rectangles and any layout warnings/errors.
- **Primary V1 layout:** two station blocks (Wallington, Carshalton) sharing four total departure lines (default 2 each; one enabled station can use all 4 when the other is disabled), two children, each with a dedicated Uniform / Pack column, Before school column and After school column, plus header, two weather blocks and footer. It is sized and tested for this content, not for arbitrary lists. Additional layouts or extra stations/children are a future layout revision.
- Content validation uses the same limits as the layout. The normal path is to reject/flag content that does not fit; text is wrapped deterministically and truncated only at explicit, tested limits. Missing glyphs or overlapping text are test failures. Empty sections show tested placeholders (`Not configured`, `No departures`, `—`).
- Every zone rectangle is fixed and documented in code so refresh counters, pixel-diffing and tests are deterministic. Zone boundaries are multiples of 8 px to keep a later window-update optimisation possible.
- Weather codes map to simple vector icons; trains show platform/status text, not logos. Through trains use `Final destination (via <hub>)`; no "via" is added when the destination is itself a central hub.
- Preview path: the web UI posts a draft config to `/api/preview`; the server validates it, renders with the current data snapshot using the same renderer, and returns a 648 × 480 PNG. The e-ink buffer is generated from the same image object, so what you approve in the preview is what the panel draws.

## 6. Configuration, schema and state

### 6.1 File locations on the Pi

| Path | Contents | Owner / mode |
| --- | --- | --- |
| `/opt/helperdisplay/` | Application code and virtual environment | root-owned, readable by service |
| `/var/lib/helperdisplay/config.json` | Active config | `helperdisplay:helperdisplay`, 0640 |
| `/var/lib/helperdisplay/config.json.bak` | Previous valid config | same |
| `/var/lib/helperdisplay/state.json` | Last-good normalised weather/train snapshots and postcode → coordinates cache (no secrets) | same |
| `/etc/helperdisplay/secrets.env` | `HELPERDISPLAY_RDM_CONSUMER_KEY=...` | `root:helperdisplay`, 0640, loaded by systemd |
| `/etc/systemd/system/helperdisplay.service` | Main app unit | root |
| `/etc/systemd/system/helperdisplay-shutdown.service` | Button daemon unit | root |

Secrets are never placed in `config.json`, returned by an API, written to backups, or written to logs. Rotating the train key means editing the secrets file and restarting the service.

### 6.2 Proposed `config.json` (schema version 1)

The defaults below are real values for the home, central London location, stations and hubs. Child names, rota entries and uniform notes are illustrative and will be replaced through the web UI.

```json
{
  "schema_version": 1,
  "weather": {
    "refresh_minutes": 30,
    "locations": {
      "home": {
        "label": "Home",
        "postcode": "SM6 XXX"
      },
      "central_london": {
        "label": "Central London",
        "postcode": "SE1 9SP"
      }
    }
  },
  "trains": {
    "central_london_crs": ["VIC", "LBG", "BFR", "CTK", "ZFD", "STP"],
    "stations": [
      {
        "crs": "WLT",
        "label": "Wallington",
        "max_departures": 2,
        "enabled": true
      },
      {
        "crs": "CSH",
        "label": "Carshalton",
        "max_departures": 2,
        "enabled": true
      }
    ]
  },
  "children": [
    {
      "id": "child-1",
      "name": "Child 1",
      "rota": {
        "mon": {"uniform": "PE kit + trainers", "before": ["Breakfast club"], "after": ["Football"]},
        "tue": {"uniform": "Normal uniform", "before": ["Breakfast club"], "after": ["Drama club"]},
        "wed": {"uniform": "Normal uniform", "before": [], "after": ["Swimming"]},
        "thu": {"uniform": "Normal uniform", "before": ["Breakfast club"], "after": []},
        "fri": {"uniform": "Mufti", "before": [], "after": ["Football"]},
        "sat": {"uniform": "", "before": [], "after": []},
        "sun": {"uniform": "", "before": [], "after": []}
      }
    },
    {
      "id": "child-2",
      "name": "Child 2",
      "rota": {
        "mon": {"uniform": "Normal uniform", "before": [], "after": ["Drama club"]},
        "tue": {"uniform": "PE kit", "before": [], "after": ["Football"]},
        "wed": {"uniform": "Normal uniform", "before": [], "after": []},
        "thu": {"uniform": "Normal uniform", "before": [], "after": ["Art club"]},
        "fri": {"uniform": "Normal uniform", "before": [], "after": []},
        "sat": {"uniform": "", "before": [], "after": []},
        "sun": {"uniform": "", "before": [], "after": []}
      }
    }
  ],
  "display": {
    "full_refresh_minutes": 10
  },
  "web": {
    "port": 8080
  }
}
```

Notes and validation rules:

- **Language, units and time zone:** fixed V1 defaults — English, °C, mph and `Europe/London`. They are not user-configurable in V1; "all localisation editable" refers to the location/personal settings below.
- **Weather locations:** exactly one of a valid UK `postcode` or a manual `latitude` + `longitude` pair. Labels are required strings within the layout's character limit. Example alternatives:
  - Central London → Kensington High Street: `"label": "Central London", "postcode": "W8 5SE"` (or label it "Kensington High Street").
  - Manual mode: `"label": "Home", "latitude": 51.362261, "longitude": -0.154094` (replace `postcode`; do not include both).
  - Resolved coordinates are cached in `state.json`; they are not duplicated in config.
- **Stations:** CRS is three uppercase letters; `crs` values unique; V1 allows at most two stations and `max_departures` of 1–4 per station, with the sum across enabled stations limited to 4 total departure lines. Zero enabled stations is allowed and renders a `Not configured` placeholder. Station labels are editable display names.
- **Hubs:** `central_london_crs` is a non-empty list of unique three-letter CRS codes (bounded, e.g. 1–20). The defaults above cover the direct central London hubs relevant to WLT and CSH; the list can be extended in the UI/config.
- **Children:** V1 allows 0–2 children with unique `id`s and unique non-empty `name`s within limits. All seven weekdays are required. `uniform` is a bounded string (may be empty). `before` and `after` are bounded arrays of bounded strings (may be empty). Limits are finalised with the layout and enforced in the UI.
- **Display/settings:** `full_refresh_minutes` in 5–60; `weather.refresh_minutes` in 5–180; supported `schema_version`.
- **Editing paths and file watching:** `config.json` is the single source of truth. The web UI saves through the config store; the store also polls the file (mtime/size/hash every ~2 s) and, on an external change, runs the same validate → apply → full-refresh path. Self-writes are ignored for reloading. An invalid external edit leaves the working config active, does not overwrite the edited file, and reports the error in the web status and logs. A later valid edit (UI or file) replaces it.
- **Atomic saves:** validate → write temp file in the same directory → flush/fsync → back up current valid file → atomic `os.replace` → update in-memory config → request refresh. If any step fails, the previous config remains active. On boot, a corrupt `config.json` falls back to `.bak`; if both are unusable, the service starts with bundled safe defaults and shows a config-error banner in the web UI.
- `web.port` is an install/config-file setting, not editable in the web UI, so a port change cannot lock the user out mid-session. Changing it requires a service restart.

## 7. Web UI, LAN and security

### 7.1 Pages and behaviours

- **Status / Preview:** scaled live preview of the dashboard, next/last refresh, last successful train and weather updates, postcode-resolution status and errors, panel refresh count, current LAN IP/URL, whether the train API key is configured, and recent error summaries. A "Refresh now" action triggers a normal render cycle.
- **Rota:** weekly grid for the two children (children × weekdays) with explicit **Uniform / what to pack**, **Before school** and **After school** fields; add/remove activities; unsaved-change indicator; preview draft; save and apply. Empty fields are allowed.
- **Stations:** Wallington (WLT) and Carshalton (CSH) with editable labels and departure counts, enable/disable, plus a central-hub checklist showing the default six codes with their station names. Additional CRS codes can be added if you want other hubs; the CRS filter remains the single source of truth.
- **Weather:** for each location: display label, mode (postcode or coordinates), UK postcode field with "Look up" via postcodes.io, resolved-coordinate display, or manual latitude/longitude fields in coordinate mode. Includes a one-click way to switch central London to Kensington High Street (W8 5SE) as an alternative to the London Bridge default. A lookup failure is shown clearly without discarding the saved config.
- **Display settings:** full-refresh interval within 5–60 minutes; weather refresh interval within safe limits.
- **Backup:** download `config.json`; restore a validated backup with confirmation. Backups include postcodes/coordinates but never secrets. Restoring requires an immediate full refresh.

Editing flow: changes are composed client-side into a draft JSON payload → `POST /api/preview` renders it with current data → user saves → `PUT /api/config` validates and persists → UI shows the new preview and status. Invalid drafts return field-level errors and never reach disk. A locally saved `/api/preview` PNG can be compared against the panel during acceptance.

### 7.2 API outline

| Endpoint | Purpose |
| --- | --- |
| `GET /api/status` | Health, URLs, timestamps, refresh state, postcode-resolution status, key-configured flag |
| `GET /api/config` | Current non-secret config |
| `PUT /api/config` | Validate, save, apply and request refresh |
| `POST /api/preview` | Render a draft config to PNG; no side effects |
| `POST /api/postcode/lookup` | Resolve a draft postcode to coordinates via postcodes.io; no config write |
| `POST /api/refresh` | Request an immediate refresh cycle |
| `GET /api/config/backup` | Download config JSON |
| `POST /api/config/restore` | Validate and restore a backup |

All other web routes serve HTML pages and local static assets.

### 7.3 Network and security posture

- Listen on `0.0.0.0:8080` (configurable at install) so phones/laptops on the LAN can connect; never expose the port to the internet or enable UPnP port forwarding.
- Recommended router setup: a DHCP reservation for the Pi's Wi-Fi MAC so the URL in the footer stays stable. Optional Avahi/mDNS alias for convenience.
- **No login by decision:** the home LAN is trusted, the Pi will do nothing else, and the content is not considered sensitive. Anyone on the LAN can view and edit the config. There are no user accounts, sessions or PINs in V1; the UI must still escape output, validate all input and avoid introducing a pivot to anything else on the device/network.
- Same-origin JSON requests only; no CORS; CSRF-resistant state-changing methods; strict schema validation; HTML escaping in templates; no arbitrary URLs or shell commands accepted from the browser.
- The UI works without internet access: all CSS/JS/font assets are local.
- The app runs as the unprivileged `helperdisplay` user with access only to SPI/GPIO groups, config/state directories, and the secrets file. The root shutdown daemon is tiny and only handles the button and poweroff.

## 8. systemd services, boot and shutdown

### 8.1 Units

| Unit | User | Start behaviour | Restart |
| --- | --- | --- | --- |
| `helperdisplay.service` | `helperdisplay` (groups: `spi`, `gpio`) | After `network.target` and time-sync; not blocked on `network-online.target`; loads the optional secrets env file; runs the Waitress app | `Restart=always`, `RestartSec=5`; `TimeoutStopSec=25` so the shutdown frame can finish |
| `helperdisplay-shutdown.service` | `root` | Starts at boot; watches GPIO 5 only | `Restart=always`; separate from the display app so a web/UI failure cannot disable shutdown |

Both units are enabled at boot. No user login is required. If the secrets file is absent the app still starts; trains show `not configured`/unavailable and the status page explains why until the Consumer key is installed.

### 8.2 Boot sequence

1. USB wall power applied → Pi boots Raspberry Pi OS → systemd starts enabled units.
2. `helperdisplay.service` loads and validates config, then last-good snapshots and the postcode cache; starts the web server, postcode resolver and scheduler.
3. If NTP is not yet synchronised, the app waits up to ~20 s; it then paints a first frame with a time-waiting indicator and any cached content still within its freshness window.
4. When NTP syncs, a postcode resolves, or fresh data arrives, the coordinator requests another frame; the first paint is always a full refresh. Subsequent changes use the normal refresh rules.
5. The web UI becomes reachable as soon as the server is listening and Wi-Fi has an address; the footer URL is re-evaluated as the address changes.

### 8.3 Shutdown sequence

1. User holds the momentary button for 3 seconds. Shorter presses are ignored; a repeat event is ignored after acceptance.
2. `helperdisplay-shutdown.service` logs the event and calls `systemctl poweroff`.
3. systemd stops `helperdisplay.service` and sends SIGTERM.
4. The app's signal handler pauses the scheduler, waits for any in-flight panel operation to finish (bounded), paints `Shutting down — safe to power off` with a full refresh, closes the panel and exits 0.
5. systemd completes shutdown; the Pi halts. The e-ink image remains on screen without power. The user removes USB power once the message is visible and board activity has stopped.
6. On next power-up, the boot sequence paints fresh content over the shutdown frame after the first full refresh.

If painting the shutdown frame fails, the app still exits within its timeout so shutdown is never blocked. If the shutdown daemon cannot reach systemd, it logs the failure and does not retry in a loop; a long-press can be tried again after the fault is cleared.

### 8.4 Power scope

No soft-latch switch, UPS, battery monitor or automatic power cut is included. The push button only requests a clean shutdown; removing power after the safe-to-power-off screen is a manual step. The software assumes a continuous 5 V USB supply; a power bank, if used later, is treated as an ordinary USB power source and will be soak-tested when a model is available.

## 9. Planned repository layout and deployment

```text
README.md
docs/
  PLAN.md
  ARCHITECTURE.md
  DECISIONS.md
src/helperdisplay/
  app.py                 # process entry point, threads, signal handling
  config.py              # schema, validation, atomic store, file watching
  scheduler.py           # minute clock, refresh coordination
  state.py               # snapshots, postcode cache, status, freshness
  providers/
    postcodes.py         # postcodes.io lookup + cache
    weather_openmeteo.py
    trains_darwin.py
  render/
    canvas.py            # zones, fonts, drawing helpers
    layout.py            # layout and fit rules (two stations, two children, uniform column)
    weather_icons.py
  display/
    base.py              # display adapter interface
    waveshare_5in83_v2.py
    simulator.py
  web/
    server.py
    api.py
    templates/
    static/
  shutdown_button.py
tests/
  unit/ integration/ golden/
  fixtures/
deploy/
  systemd/helperdisplay.service
  systemd/helperdisplay-shutdown.service
  install.sh
scripts/
  dev_simulator.py
```

- **Dev mode:** the same app runs on a development machine using the simulator display adapter and fake upstream providers; it serves the web UI and writes frame/zone artifacts as PNGs. Hardware-only imports live solely in the Waveshare adapter.
- **Install script (Phase 5):** run on the Pi; checks OS/SPI, installs OS packages, creates the service user and directories, installs the app into `/opt/helperdisplay` with a venv, installs systemd units, and enables services. Wi-Fi credentials and the RDM key are entered on the device, not stored in the repo.
- **Updates:** deploy code to `/opt/helperdisplay` and restart services; data/config in `/var/lib/helperdisplay` is left untouched. No containers or orchestration.

## 10. Test and verification strategy

| Level | What is checked |
| --- | --- |
| Unit | Config schema and bounds (including postcode vs coordinates exclusivity), atomic-save/last-good fallback, direct file-edit accept/reject behaviour; postcode normalisation and cache; train calling-point filter including through trains, via-hub selection, delay/cancel/platform mapping and per-station isolation; weather code mapping; freshness rules; minute tick alignment and DST handling; URL detection fallback |
| Golden images | 648 × 480 1-bit PNGs for normal days, uniform/pack column in use, empty uniform/activity slots, multiple activities, through-train labels (`via St Pancras`), two stations × two departures, no enabled stations or children, stale/offline states, unresolved location, unsynced clock and shutdown frame; no overflow |
| Integration | Web API (preview, postcode lookup, save, reject, backup/restore) against fake providers; direct config edits while running; end-to-end app in simulator mode; failure/timeout paths with recorded fixtures |
| API and geocoder spike (Phase 2) | Real `WLT` and `CSH` boards: calling points present, filter yields expected Southern and Thameslink services, `via` hub derivation works, platform/status fields usable, request volume and terms confirmed; postcodes `SM6 XXX`, `SE1 9SP` and `W8 5SE` resolve and cache; lookup-failure and manual-coordinate paths tested |
| Hardware bring-up (Phase 3D/5) | `python -m helperdisplay --hardware --panel-smoke` logs boot/full and minute/partial durations and paints the shutdown frame; also check panel label/resolution; full and partial refresh timings; readability at kitchen distance; ghosting over multiple cadences; BUSY timeout; boot/cold-plug; NTP sync state; button short/long press; URL from phone and computer |
| Power and network | Wall supply stability through 72 h soak; Wi-Fi RSSI at mounting position; power-bank run is optional/deferred until a suitable bank is available |
| Soak | 72 h continuous run at real cadence on wall power: no manual restart, stable memory, no unhandled errors, acceptable ghosting and no missed minute updates |

Acceptance criteria are listed in [PLAN.md](PLAN.md#9-acceptance-criteria-for-v1).

## 11. Approval and next step

All decisions and confirmations are recorded in [DECISIONS.md](DECISIONS.md); the plan and this architecture were approved as v1.0 on 25 December 2026. Phase 1 (foundation), Phase 2 (data adapters), Phase 3A/3B/3C/3D (renderer, edge cases/fit rules, refresh policy/coordinator, Waveshare V2 adapter and smoke sequence), Phase 4 (LAN web UI and JSON API) and Phase 5 (systemd units, installer, boot start and shutdown-button daemon) have been implemented and await owner review; Phase 2 live train-board sign-off is pending the Rail Data Marketplace Consumer key and Phase 3D on-device hardware verification is pending the Pi bring-up. Phase 6 handover documentation is prepared; the 72-hour soak, planned display readability updates and final owner acceptance remain.

The remaining external action is the owner's registration for Rail Data Marketplace so the Consumer key can be installed on the Pi during setup; it must not be committed to the repository or sent in chat.
