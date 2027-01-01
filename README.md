# HelperDisplay

A kitchen e-ink information display built around a Raspberry Pi Zero 2 W and a Waveshare 5.83" monochrome e-Paper HAT.

It will show the time and date, weather for home (postcode SM6 XXX) and central London (London Bridge by default), live train departures from Wallington and Carshalton towards central London hubs, and what the two children need for school today, including before/after-school activities and uniform or kit requirements. Content is configured locally through a small web UI on the home network, and the display runs automatically whenever the Pi is powered.

## Status

**Privacy note:** this public repository uses the redacted placeholder `SM6 XXX` for the owner's home postcode. On a real installation, set your own home postcode in the Weather page (or use manual coordinates); `SM6 XXX` is accepted by the config schema but will remain unresolved at postcodes.io.

**Phase 1 (foundation) and Phase 2 (data adapters) are implemented and awaiting owner review.** Phase 0 (plan approval, v1.0) is complete. **Phases 3A (renderer foundation), 3B (edge cases and fit/legibility rules), 3C (refresh policy and coordinator) and 3D (Waveshare V2 hardware adapter and bring-up smoke sequence)** are implemented; hardware verification on the Pi is pending. **Phase 4 (web UI/API)** and **Phase 5 (systemd units, installer, boot start, GPIO 5 shutdown-button daemon, production paths)** are implemented and awaiting owner review. **Phase 6 handover documentation is prepared.** The 72-hour soak is in progress, display readability/font updates are planned, and final owner acceptance is pending.

Phase 1 delivered:

- Python package skeleton under `src/helperdisplay/` with bundled safe defaults.
- Strict, versioned config schema (Pydantic) matching the approved `config.json` shape.
- Atomic config store with a one-generation `.bak` rollback copy, boot fallback, direct file-edit detection and invalid-edit rejection.
- Simulator display adapter and simulator mode. Simulator mode currently paints a clearly marked **Phase 1 placeholder frame** (not the final dashboard) so the config → render → frame-artifact path can be exercised without hardware.
- `pytest` harness covering the schema, config store, placeholder renderer, simulator adapter and simulator app.

Phase 2 delivered:

- **Postcode lookup** via postcodes.io with UK postcode normalisation/validation, persistent caching in `state.json`, manual-coordinate bypass, and unresolved-location handling that retries only on the next explicit save/reload.
- **Weather** from Open-Meteo using coordinates only: current temperature/condition, today's high/low and maximum rain chance, WMO code descriptions/icons, 30-minute default refresh, last-good data up to 3 hours, capped retry backoff and per-location single-flight.
- **Trains** from the National Rail Darwin Live Departure Board (Rail Data Marketplace): one request per enabled station, filtering to services calling at the configured central London hubs, through-train `Destination (via <hub>)` labels, status/platform mapping, 3-minute freshness, per-station isolation/single-flight and a hard poll deadline.
- **Shared HTTP client** with explicit timeouts, bounded retries with backoff, transient-vs-permanent error classification and sanitised errors (no secrets or upstream bodies).
- **Persistent runtime state and status**: atomic `state.json` (geocode cache, last-good weather/train snapshots, no secrets) and a JSON status payload for diagnostics/Phase 4. The optional `DataService` runs in the simulator via `--live-data`; the default simulator stays offline.
- **Tests and sanitised fixtures** for providers, caching, freshness, failures, timeouts, backoff and simulator live-data wiring.

**Phase 2 live sign-off caveat:** postcode lookup (SM6 XXX, SE1 9SP) and Open-Meteo weather were smoke-tested live. Real authenticated WLT/CSH train boards could not be verified because `HELPERDISPLAY_RDM_CONSUMER_KEY` is not yet installed; train parsing/filtering is covered by sanitised fixtures and must be checked against live boards with the key before Phase 2 is signed off. When calling points from the public board are incomplete, the service-details fallback noted in the architecture may still be needed.

**Phase 3A + 3B delivered:** a pure 648 × 480 1-bit dashboard renderer with fixed 8 px-aligned zones, bundled DejaVu open-licence fonts, vector weather icons and deterministic golden PNGs for normal, stale/offline, unresolved-location/unsynced-clock, empty-section and shutdown states. Finalised character limits plus shared pixel-measured fit checks in `render/fit.py` ensure any config accepted by the schema renders without truncation or overlap. Simulator mode paints the dashboard (including live weather and trains when `--live-data` is used); the Phase 1 placeholder remains only as a test/diagnostic helper.

**Phase 3C delivered:** `scheduler.py` owns the minute clock and every panel operation, with exact zone-level pixel diffing, full/partial/no-op decisions, refresh coalescing, NTP waiting state, bounded panel-error recovery and the clean-shutdown frame. Simulator mode now exercises the full refresh policy.

**Phase 3D delivered:** `display/waveshare_5in83_v2.py` implements the `DisplayAdapter` contract for the confirmed 5.83" V2 panel (648 × 480), with the upstream Waveshare driver vendored at a pinned commit and its MIT notice. Hardware imports are deferred to `initialize()`, the vendor's unbounded BUSY loop is replaced with a monotonic bounded wait (`--busy-timeout`, default 15 s), and full/full-frame partial paths switch driver modes as needed. `--hardware --panel-smoke` runs a bounded real-panel bring-up sequence through the production renderer and coordinator; on-device timing/readability/ghosting verification on the Pi remains an owner action. The web UI and deployment units are still to come.

## Quick start (development)

Requires Python 3.11 or newer.

Windows (PowerShell):

```powershell
python -m venv .venv
.\.venv\Scripts\python.exe -m pip install -e ".[dev]"
.\.venv\Scripts\python.exe -m helperdisplay --simulator --once
```

Linux / Raspberry Pi OS:

```bash
python3 -m venv .venv
. .venv/bin/activate
pip install -e ".[dev]"
python -m helperdisplay --simulator --once
```

The first run creates `.helperdisplay-dev/config.json` from the bundled defaults and writes simulator artifacts to `.helperdisplay-dev/simulator/`:

| Artifact | Purpose |
| --- | --- |
| `latest.png` | Most recent 648 × 480, 1-bit frame |
| `frames/NNNNNN-full.png`, `frames/NNNNNN-partial.png` | Every refresh, numbered |
| `zones.json` | Named zone rectangles for the latest frame |
| `manifest.jsonl` | One record per refresh (time, full/partial, label, SHA-256, duration) |

Run continuously (full refresh on start and on every applied config change; minute-aligned partial updates with periodic full refreshes; Ctrl+C to stop):

```powershell
.\.venv\Scripts\python.exe -m helperdisplay --simulator
```

## Phase 3C: refresh policy and coordinator

`src/helperdisplay/scheduler.py` implements the approved e-ink policy. All panel access happens on one worker thread, so refreshes never overlap; requests arriving while the panel is busy are coalesced into a single pending frame (highest priority wins), and a new desired frame replaces any queued-but-not-started frame.

| Trigger | Panel action |
| --- | --- |
| Boot (first frame) | **Full** refresh to establish a clean baseline; waits up to `--ntp-wait` (20 s default) for NTP and otherwise paints the "Waiting for network time" state until sync arrives |
| Every minute, aligned to the wall clock (UTC ticks, displayed in `Europe/London`) | **Partial** refresh when any zone's pixels changed, otherwise **no panel operation** |
| Periodic clean-up | **Full** refresh when `display.full_refresh_minutes` (5–60, default 10) have elapsed or that many partials have accumulated; both counters reset |
| Applied config change (web save or valid direct edit), midnight rota rollover | **Full** refresh |
| Invalid direct config edit | No repaint; working config and last painted frame stay active |
| Weather refresh, postcode resolution or train poll produces new data | Repaint under the normal policy (partial unless periodic/rollover due) |
| Shutdown (SIGTERM or Ctrl+C) | Finish any in-flight refresh, paint `render_shutdown_frame()` with a **full** refresh, then close the panel |

Zone-level pixel diffing uses `Frame.zones` (`header`, `weather`, `trains`, `kids`, `footer`), so unchanged zones are never redrawn. The V1 adapter path sends full-frame partial updates (no narrow windows yet). Panel errors are logged and trigger a bounded reinitialise plus a full-refresh baseline; if the panel remains unusable, the coordinator exits so systemd restarts the service with backoff instead of retrying in a tight loop. Refresh metrics (`refresh_count`, full/partial/no-op counts, `partial_since_full`, last action/reason/changed zones, NTP sync state, error and shutdown state) are exposed through `app.status()` for the Phase 4 status page.

With `--live-data`, train polls are scheduled to finish just before the minute boundary (3 s lead) under the existing 8 s hard poll deadline, and new weather/train/postcode data triggers a repaint without holding up the minute tick.

## Phase 3D: Waveshare V2 hardware adapter and panel smoke test

`src/helperdisplay/display/waveshare_5in83_v2.py` is the only module that touches SPI/GPIO. It uses the upstream Waveshare `epd5in83_V2` driver vendored verbatim at commit `6781b6af588ba5c8b82e3861220b699b6f1dafcf` (with its MIT notice in `display/waveshare_epd/LICENSE.txt`), but imports it lazily on `initialize()` so dev/test machines never load `spidev` or `gpiozero`.

- **Full refresh:** `init()` + `display()` (0x10/0x13 + full waveform). **Partial refresh:** `init_Part()` + `display_Partial()` (full-frame partial window; zone boundaries are 8 px-aligned for a later narrow-window optimisation). Driver mode switches only when full ↔ partial changes.
- **BUSY safety:** the vendor's unbounded `ReadBusy()` loop is replaced on the adapter's EPD instance with a monotonic bounded wait; a timeout raises `PanelBusyTimeout` and releases SPI/GPIO so the 3C coordinator can perform bounded reinitialisation instead of hanging.
- **Measurements:** every refresh's mode and duration is recorded (`display.timings`, `display.last_duration_ms`) for bring-up timing comparison.

On the Raspberry Pi (SPI enabled, HAT on the 40-pin header), install the hardware extras and run the smoke sequence:

```bash
pip install -e ".[hardware]"
# Optional: override config path (default /var/lib/helperdisplay/config.json)
python -m helperdisplay --hardware --panel-smoke --log-level INFO
```

`--panel-smoke` drives the real coordinator through boot full → two minute-aligned partials → config full → `render_shutdown_frame()` full → panel deep sleep, logging each measured refresh duration and exiting non-zero if the panel becomes unhealthy or the shutdown frame fails. Normal continuous hardware mode is `python -m helperdisplay --hardware --live-data` (with `HELPERDISPLAY_RDM_CONSUMER_KEY` in the environment for live trains). Verify panel label/resolution, full vs partial timings, readability at kitchen distance, ghosting over multiple cadences, BUSY timeout behaviour, cold-plug boot and the safe-to-power-off frame before signing off hardware.

`python scripts/dev_simulator.py --once` is an equivalent simulator wrapper that works from a source checkout even before installing the package.

## Phase 4: LAN web UI and JSON API

`src/helperdisplay/web/server.py` and `web/api.py` add the LAN-only Flask/Waitress server on a daemon thread, sharing the config store, refresh coordinator and optional `DataService` with the display. Enable it with `--web` (off by default); `--web-port` overrides `config.web.port` (default 8080) without editing the config file. Add `--live-data` for weather, trains and live postcode lookups; the preview, status and config editors still work offline:

```powershell
.\.venv\Scripts\python.exe -m helperdisplay --simulator --live-data --web --web-port 8080
```

Open `http://<LAN-IP>:8080/` from a phone or computer on the same network. Pages:

- **Status & preview:** scaled live preview generated from the exact e-ink renderer and current data snapshot, last/next refresh and panel counts, web URL, train-key-configured flag, weather/train health, postcode-resolution status and recent error summaries, plus **Refresh now**.
- **Children & rota:** two-child weekly grid with per-day **Uniform / what to pack**, **Before school** and **After school** fields; add/remove activities (up to the layout limits), add/remove children (maximum two), unsaved-change indicator, draft preview, save and apply.
- **Stations & hubs:** edit station labels/CRS, departure counts (1–4 per station, with at most 4 total lines across enabled stations), enabled state and order; checklist for the six default central London hubs plus adding other three-letter CRS hubs.
- **Weather:** label and postcode/manual-coordinate mode per location, **Look up** via postcodes.io, resolved-coordinate display, and one-click switches to Kensington High Street (`W8 5SE`) or London Bridge (`SE1 9SP`). Lookup failures are shown without changing the saved config.
- **Display settings:** full e-ink refresh interval (5–60 min) and weather refresh interval (5–180 min); `web.port` remains a config/CLI setting.
- **Backup:** download the active config as JSON (never secrets) and restore a validated backup with confirmation; a restore triggers an immediate full refresh.

JSON API (all writes are same-origin JSON only; no CORS): `GET /api/status`, `GET /api/config`, `PUT /api/config`, `GET|POST /api/preview`, `POST /api/postcode/lookup`, `POST /api/refresh`, `GET /api/config/backup`, `POST /api/config/restore`. Invalid writes return `400` with field-level `issues` (`error.code = validation_error`) and leave the last good config untouched; previews and lookups never modify the config. A web save or valid direct config edit triggers an immediate full display refresh through the existing config-store listener. All CSS/JS assets are local, responses set hardening headers (CSP, no-store, nosniff, DENY framing), and the server stops before the coordinator on shutdown. Bind failures clean up the rest of the app.

While the simulator runs, editing `.helperdisplay-dev/config.json` directly has the same effect as a web save:

- a **valid** edit is applied and triggers a full refresh;
- an **invalid** edit is left untouched on disk, reported in the log and in the store's status, and does **not** replace the working config or repaint the last good frame;
- a later valid edit recovers automatically.

Useful simulator options: `--config PATH`, `--output DIR`, `--watch-interval SECONDS`, `--ntp-wait SECONDS`, `--once`, `--max-frames N`, `--log-level DEBUG`, plus the Phase 2 live-data options below. Hardware mode (`--hardware`) adds `--busy-timeout SECONDS` and `--panel-smoke`, and defaults `--config` to `/var/lib/helperdisplay/config.json` and, with `--live-data`, `--state`/`--status` to `/var/lib/helperdisplay/state.json` and `/var/lib/helperdisplay/status.json`.

## Phase 5: appliance install, boot and shutdown

Phase 5 adds the Raspberry Pi appliance pieces under `deploy/` and `src/helperdisplay/shutdown_button.py`.

### Install on the Pi

Clone/copy the repository onto Raspberry Pi OS Lite, enable SPI (`dtparam=spi=on`, then reboot), and run as root:

```bash
sudo bash deploy/install.sh
# Optional: preview actions without changing the system
bash deploy/install.sh --dry-run
```

The installer is idempotent and:

- checks Raspberry Pi OS/Debian and that SPI is enabled (`/dev/spidev0.0` or `dtparam=spi=on`);
- installs OS packages (`python3-venv`, `python3-pip`, `python3-dev`, `build-essential`, `swig`, plus `liblgpio1`/`liblgpio-dev` when available) needed to build `lgpio`; on images such as Trixie that ship only `liblgpio.so.1`, the installer creates the missing unversioned `liblgpio.so` linker symlink before building;
- creates the unprivileged `helperdisplay` system user in the `spi` and `gpio` groups;
- deploys the application to `/opt/helperdisplay` and installs it into `/opt/helperdisplay/.venv` with the `[hardware]` extras (`spidev`, `gpiozero`, `lgpio`);
- creates `/var/lib/helperdisplay` and installs the bundled default `config.json` only if none exists (mode `0640`, owned by `helperdisplay`);
- creates an empty root-owned `/etc/helperdisplay/secrets.env` template (mode `0640`, root:`helperdisplay`) for `HELPERDISPLAY_RDM_CONSUMER_KEY` - never a key in the repo;
- installs `deploy/systemd/helperdisplay.service` and `deploy/systemd/helperdisplay-shutdown.service` into `/etc/systemd/system`, reloads systemd, enables both at boot, and starts/restarts them (unless `--no-start`).

Existing `/var/lib/helperdisplay/config.json`, `state.json`, and `/etc/helperdisplay/secrets.env` are preserved on re-runs. To install the RDM key later, edit `/etc/helperdisplay/secrets.env` on the Pi and run `sudo systemctl restart helperdisplay.service`; until then trains show `not configured` and the web status explains why.

### Services and boot

- **`helperdisplay.service`** runs as `helperdisplay` (`spi`/`gpio` supplementary groups), starts after `network.target`/`time-sync.target` without waiting on full network availability, loads the optional secrets env file, and runs:
  `python -m helperdisplay --hardware --live-data --web --config /var/lib/helperdisplay/config.json --state /var/lib/helperdisplay/state.json --status /var/lib/helperdisplay/status.json`.
  It uses `Restart=always`, `RestartSec=5`, `TimeoutStopSec=25` (enough for an in-flight panel refresh and the safe-to-power-off frame on SIGTERM), and bounded hardening (`ProtectSystem=strict`, `ReadWritePaths=/var/lib/helperdisplay /run/helperdisplay`, `NoNewPrivileges`, `PrivateTmp`). Its working directory is the writable `RuntimeDirectory=helperdisplay` (`/run/helperdisplay`) because `lgpio` creates a `.lgd-nfy*` notification pipe in the current directory; `GPIOZERO_PIN_FACTORY=lgpio` prevents silent fallback to unusable pin factories.
- **`helperdisplay-shutdown.service`** runs separately as root, uses its own writable `RuntimeDirectory=helperdisplay-shutdown` (`/run/helperdisplay-shutdown`) for the same lgpio notification pipe, and watches only GPIO 5 via `python -m helperdisplay.shutdown_button`. It restarts independently, so a display/web failure cannot disable the shutdown button.
- No login is required at boot; config/state persist in `/var/lib/helperdisplay`. The web UI is served on the LAN and the footer/status page show the detected `http://<LAN-IP>:<port>` URL.

### Shutdown button hardware and behaviour

Wire a momentary normally-open push button between **GPIO 5 (BCM; physical pin 29)** and **GND**; the daemon uses the internal pull-up (active-low). Boot-time behavior:

1. Press and hold the button for **3 seconds** (contact bounce below ~50 ms is ignored; short presses are ignored and logged).
2. The root daemon logs the event and calls `systemctl poweroff` once; a continued hold does not repeat the request. If systemd cannot be reached, the failure is logged with no retry loop - release and long-press again after fixing the fault.
3. systemd sends SIGTERM to `helperdisplay.service`; the app finishes any in-flight refresh, paints the **Shutting down / safe to unplug shortly** frame with a full refresh, closes the panel and exits 0.
4. Once the safe screen is visible and board activity has stopped, unplug the USB power. Power is never cut automatically.

Bring-up options: `python -m helperdisplay.shutdown_button --help`, `--dry-run` (logs without calling `systemctl`), `--pin`, `--hold`, `--debounce`, `--poll-interval`, `--log-level`. Hardware libraries are imported lazily so the module is testable without GPIO.

Verify on the Pi: `sudo systemctl status helperdisplay.service helperdisplay-shutdown.service`, reboot and cold-plug for unattended start, open the LAN URL from a phone/computer, and test short press (nothing) versus 3 s hold (safe screen then halt). On-panel `--hardware --panel-smoke` verification remains an owner action.

## Phase 2: live data, state and status

Live data is **opt-in** and off by default, so plain simulator runs remain offline and deterministic.

```powershell
# One-shot: paint a frame, resolve postcodes, fetch weather and trains, write state/status, exit
.\.venv\Scripts\python.exe -m helperdisplay --simulator --live-data --once

# Long-running: background weather refresh, 60 s train polls, refresh after config saves
.\.venv\Scripts\python.exe -m helperdisplay --simulator --live-data
```

Options: `--live-data` (enable providers), `--state PATH` (`state.json`, default `.helperdisplay-dev/state.json` in simulator, `/var/lib/helperdisplay/state.json` in hardware mode), `--status PATH` (status JSON, default `.helperdisplay-dev/status.json` in simulator, `/var/lib/helperdisplay/status.json` in hardware mode). `--state`/`--status` require `--live-data`. In one-shot mode providers are refreshed synchronously before exit; long-running mode uses a background data thread so display painting is never blocked.

| Artifact | Contents |
| --- | --- |
| `state.json` | Postcode → coordinates cache and last-good normalised weather/train snapshots. Atomic writes. Never contains secrets. |
| `status.json` | Diagnostic JSON: per-location/station status, freshness, age, last success/attempt, sanitised error, next retry time and the snapshot (only while fresh). |

Provider behaviour:

- **Postcode lookup:** on boot and explicit saves, a postcode location with no cache entry is resolved via `https://api.postcodes.io/postcodes/<postcode>` and cached under its normalised postcode. Cached coordinates are reused on every later weather refresh and no geocoder call is made. Manual `latitude`/`longitude` locations never call the geocoder. A failed lookup with no cache marks that location `unresolved`; it is retried on the next explicit save/reload, not on weather ticks. A failed forced refresh keeps any existing cache entry.
- **Weather:** `https://api.open-meteo.com/v1/forecast` is queried by coordinates only (never by postcode), in `Europe/London`, for current temperature/weather code and today's high/low/max rain probability. Refreshes run every `weather.refresh_minutes` (30 default). Failed refreshes keep the last-good snapshot (usable for up to 3 hours) and retry with capped backoff: 60 s doubling to 900 s. Weather tick scheduling never retries unresolved locations.
- **Trains:** the RDM product base URL defaults to `https://api1.raildata.org.uk/1010-live-departure-board-dep1_2/LDBWS/api/20220120` (override with `HELPERDISPLAY_LDBWS_BASE_URL`) and `GetDepBoardWithDetails/{crs}` is requested once per enabled station per poll (every 60 s) with up to 10 rows. Only services whose subsequent calling points or final destination include a configured hub are kept, limited to each station's `max_departures` (1–4 per station; default 2 each with both stations enabled, and the enabled stations together may request at most 4 departure lines total so a single enabled station can show up to 4). A through train whose destination is not a hub gets `Destination (via <last matching hub>)`; a destination that is itself a hub gets no `via`. Default short hub names: Victoria, London Bridge, Blackfriars, City Thameslink, Farringdon, St Pancras; unknown hubs use the Darwin calling-point name. Status mapping: on-time/unknown → `On time`, a differing estimate → `Expected HH:MM`, delayed without a time → `Delayed`, cancelled → `Cancelled`; missing/TBC platform → `Plat TBC`. Boards are usable for up to 3 minutes; older data is marked unavailable (its snapshot is hidden). One station failing never affects the other, each station has single-flight, and the whole poll has an 8 s hard deadline.
- **Consumer key:** read only from `HELPERDISPLAY_RDM_CONSUMER_KEY` (`/etc/helperdisplay/secrets.env` on the Pi) and sent only as the `x-apikey` request header. If absent, the app still starts; trains are reported `not configured`/unavailable with no network request. The key is never written to `config.json`, `state.json`, `status.json`, backups, fixtures, logs or error messages.
- **HTTP safety:** short connect/read timeouts, bounded retries (2 attempts by default) for timeouts/network errors/408/425/429/5xx only, no redirect following, and sanitised error messages that exclude headers, secrets and upstream response bodies.
- **Runtime triggers:** boot refresh; any applied config change (web save or valid direct edit) refreshes weather and trains and resolves only uncached postcodes; invalid direct edits trigger nothing. Test/development environments can inject a `DataService` with fake transports.

For live train data in development, set `HELPERDISPLAY_RDM_CONSUMER_KEY` in the process environment (never commit it). The key remains an owner-supplied action; the app works without it.

## Tests

```powershell
.\.venv\Scripts\python.exe -m pytest
```

The suite covers:

- **Schema:** approved defaults, strict types, postcode normalisation and exclusivity with manual coordinates, label/text limits, weekday completeness, unique CRS/hub/child rules, bounded refresh and port settings, JSON/UTF-8 error reporting.
- **Config store:** first-run bootstrap, boot fallback order (`config.json` → `.bak` → bundled defaults), atomic saves and backup rotation, failed-write safety, invalid-save rejection, valid/invalid/missing direct edits, same-size content-hash detection, background watcher, listener isolation, restore.
- **Simulator:** 1-bit frame contract, fixed 8 px-aligned zones, locale-aware weekday selection, simulator artifacts, minute-tick and config-change repaint behaviour, one-shot CLI, optional live-data one-shot/background wiring with injected fake providers.
- **Dashboard renderer (3A/3B):** golden 648 × 480 1-bit PNGs (normal, stale/offline, unresolved location + unsynced clock, empty sections, shutdown), zone bounds, zero-warning fit validation across all weekdays and WMO codes, finalised schema limits and defensive ellipsis warnings.
- **Refresh policy and coordinator (3C):** UTC/DST-safe minute alignment, exact zone pixel diffing, full/partial/no-op policy matrix, periodic cleanup by time or partial count, midnight rota rollover, NTP wait/timeout/sync repaint, request coalescing and non-overlap, bounded panel reinitialise on persistent failure, data-change repaint, boundary-aligned train polls and clean shutdown frame.
- **Waveshare V2 adapter and smoke sequence (3D):** real vendored upstream EPD driven against an in-memory `epdconfig` fake (exact getbuffer bit-layout equivalence, full/partial command flows, BUSY timeout, SPI failure recovery, deep sleep/close idempotence), plus the hardware CLI flags and smoke sequence.
- **Provider transport:** timeouts, bounded retry/backoff and deadline enforcement, retryable vs permanent status codes, invalid JSON, sanitised errors without secret headers or upstream bodies.
- **Postcodes:** normalisation/validation, response parsing, cache reuse and persistence, forced refresh, failure retention, not-found/transient/malformed/timeout handling, single-flight.
- **Weather:** WMO code mapping (including unknown codes), response validation, coordinate-only requests, per-location caching, freshness at 3 hours, refresh interval boundaries, backoff/cap and recovery, unresolved locations, manual coordinates, single-flight, persistence.
- **Trains:** WLT/CSH fixtures (delays, cancellations, missing/TBC platforms, through-train `via` labels, hub filtering and ordering, hidden platforms, truncation flags, malformed/SOAP/fault shapes), request shape/headers, env key handling and non-leakage, missing-key behaviour, disabled stations, per-station isolation, cache/freshness at 3 minutes, single-flight and the hard poll deadline.
- **Data service and state:** resolution/cache/manual/unresolved paths, boot and config-save refresh triggers, status payload/file freshness gating, runtime scheduling, atomic corrupted-entry-tolerant state loading, and simulator integration with all upstreams faked.
- **Web UI and API (Phase 4):** all pages render with local assets only; same-origin JSON write guards and security headers; status payload shape without secrets; config GET/PUT validation with last-good preservation; 648 × 480 preview PNG for valid drafts and field errors for invalid ones; manual coordinates and postcode lookup success/failure without config writes; refresh/backup/restore; running Waitress server with the coordinator painting; bind-failure cleanup.
- **Appliance behaviour (Phase 5):** shutdown-button debounce/hold state machine (short presses, glitches, three-second hold, single poweroff request per hold, failure logging/no retry loop, re-arm after release, exception containment), `systemctl poweroff` invocation and errors, lazy GPIO import, CLI validation, systemd unit contents (user/groups/restart/stop timeout/optional secrets file/early boot/no network-online wait), production state/status/config paths, and installer completeness/syntax.

## Configuration

Production path on the Pi (Phase 5): `/var/lib/helperdisplay/config.json`. In development the simulator uses `.helperdisplay-dev/config.json`.

- The schema is documented in [docs/ARCHITECTURE.md](docs/ARCHITECTURE.md#62-proposed-configjson-schema-version-1). Bundled defaults live in `src/helperdisplay/defaults/config.json`.
- Language (English), units (°C, mph), 24-hour time and `Europe/London` are fixed V1 defaults and are not part of the config.
- A weather location has a `label` and **either** a UK `postcode` **or** manual `latitude`/`longitude`, never both. Postcodes are normalised to upper case with one space (`sm6xxx` → `SM6 XXX`).
- Content fit limits are finalised against the 648 × 480 layout in `src/helperdisplay/limits.py` and enforced by the schema together with pixel-measured wrapping checks in `src/helperdisplay/render/fit.py`; invalid drafts are rejected with field-level errors rather than silently truncated.
- Optional fields set to `null` are omitted when the config is written.
- Saves are validated, written to a temp file in the same directory, flushed/fsynced, backed up to `config.json.bak`, then atomically replaced. If any step fails, the previous config stays active.
- Direct edits are polled every 2 seconds by default using mtime, size and SHA-256 of the file. Self-writes are ignored.
- No secrets belong in `config.json` or `state.json`; the Rail Data Marketplace key is read only from `HELPERDISPLAY_RDM_CONSUMER_KEY` and remains an owner action for live train verification.

## Repository layout (through Phase 3D)

```text
pyproject.toml
README.md
docs/                         approved plan, architecture, decisions and handover guides
                              (HANDOVER, INSTALL, OPERATIONS, TROUBLESHOOTING, ACCEPTANCE)
scripts/dev_simulator.py      run simulator mode from a source checkout
src/helperdisplay/
  __main__.py                 python -m helperdisplay
  app.py                      simulator/hardware runner, live data, CLI, panel smoke
  config.py                   schema, validation, atomic file-watching store
  scheduler.py                minute clock, refresh policy and display coordinator
  state.py                    snapshots, geocode cache, freshness, atomic StateStore
  limits.py                   finalised shared content-fit limits
  defaults/config.json        bundled safe defaults
  display/
    base.py                   adapter interface, Frame, Zone (648 x 480, 1-bit)
    simulator.py              writes PNG/zone/manifest artifacts
    waveshare_5in83_v2.py     Waveshare V2 SPI adapter (lazy hardware imports)
    waveshare_epd/            pinned upstream driver, MIT notice
  render/
    canvas.py                 1-bit canvas with warning collection
    fit.py                    shared font/wrapping/pixel-measured fit rules
    layout.py                 fixed 648 x 480 zones and geometry
    dashboard.py              pure dashboard + shutdown frame renderers
    weather_icons.py          built-in monochrome vector icons
    fonts/                    DejaVu Sans / Sans Mono TTFs + licence
    placeholder.py            clearly marked Phase 1 diagnostic frame
  providers/
    http.py                   shared JSON HTTP client (timeouts, retries, sanitised errors)
    postcodes.py              postcodes.io lookup + persistent cache
    weather_codes.py          WMO code -> description/icon
    weather_openmeteo.py      Open-Meteo fetch/cache/backoff/single-flight
    trains_darwin.py          Darwin LDBWS board fetch/filter/cache/isolation
    service.py                DataService: resolution, refresh, runtime, status
  web/                        LAN Flask/Waitress UI (Phase 4 complete)
    server.py                 Flask app factory, page routes, request guards, WebServer lifecycle
    api.py                    JSON API endpoints, status payload, validation/error envelopes
    templates/                base, status, rota, stations, weather, settings, backup, error, actions
    static/                   local CSS/JS (preview, editors, lookup, backup/restore)
  shutdown_button.py          root GPIO 5 hold-to-shutdown daemon (lazy gpiozero import)
deploy/
  systemd/helperdisplay.service           unprivileged display/web service
  systemd/helperdisplay-shutdown.service  root shutdown-button service
  install.sh                  Pi installer (OS/SPI check, user, venv, config, secrets template, units)
tests/
  conftest.py
  fixtures/                   sanitised postcode/weather/train JSON fixtures
  golden/                     deterministic 648 x 480 dashboard PNG and layout tests
  unit/                       schema, store, state, providers, service, scheduler, Waveshare adapter, shutdown button, deploy
  integration/                simulator app loop/CLI, live-data wiring and web UI refresh integration
```

`state.py` and `providers/service.py` provide the data/status layer; `scheduler.py` owns the refresh policy and panel lifecycle; `web/` contains the complete Phase 4 UI/API; `deploy/` and `shutdown_button.py` contain the Phase 5 appliance pieces. Phase 6 handover documentation is in `docs/HANDOVER.md`, `docs/INSTALL.md`, `docs/OPERATIONS.md`, `docs/TROUBLESHOOTING.md` and `docs/ACCEPTANCE.md`; the 72-hour soak and final acceptance remain.

## Handover documentation

Start with [docs/HANDOVER.md](docs/HANDOVER.md), the index and quick-start guide for the installed appliance.

| Document | Purpose |
| --- | --- |
| [docs/HANDOVER.md](docs/HANDOVER.md) | Handover index, quick start, file map, known open items and handover checklist |
| [docs/INSTALL.md](docs/INSTALL.md) | Hardware/wiring, Pi OS preparation, installation, first boot, panel smoke test and updates |
| [docs/OPERATIONS.md](docs/OPERATIONS.md) | Web UI tasks, service/log commands, config/state files, backups/restore, RDM key rotation and power/network behaviour |
| [docs/TROUBLESHOOTING.md](docs/TROUBLESHOOTING.md) | Boot loops, lgpio/SPI/GPIO, web UI, trains/weather/NTP, display and shutdown-button fault diagnosis |
| [docs/ACCEPTANCE.md](docs/ACCEPTANCE.md) | V1 acceptance walkthrough, 72-hour soak record template and owner sign-off |

## Planning documents

| Document | Purpose |
| --- | --- |
| [docs/PLAN.md](docs/PLAN.md) | Approved scope, display, behaviour, refresh policy, phases, acceptance criteria and risks |
| [docs/ARCHITECTURE.md](docs/ARCHITECTURE.md) | Approved technical design: hardware, services, data sources, config, web UI and testing |
| [docs/DECISIONS.md](docs/DECISIONS.md) | Approved decision log: confirmed choices, approved assumptions, implementation notes and next steps |

## Next step

Phase 6 documentation is prepared in the handover guides above. While the 72-hour soak runs, complete the owner verification items: confirm cold-plug/reboot start, test the GPIO 5 shutdown button, run `--hardware --panel-smoke` with the service stopped, check the LAN URL from a phone/laptop, and complete the live WLT/CSH board check once the Rail Data Marketplace Consumer key is installed in `/etc/helperdisplay/secrets.env`. After the soak and the planned display readability/font updates, complete [docs/ACCEPTANCE.md](docs/ACCEPTANCE.md) and record sign-off. The key must not be committed or sent in chat.
