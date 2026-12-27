# HelperDisplay — Decision Log (Approved)

**Status:** Approved · **Version:** 1.0 · **Date:** 25 December 2026

The owner approved the plan and technical architecture as v1.0 on 25 December 2026, including all confirmations below. Phase 0 is complete. **Phase 1 (foundation) and Phase 2 (data adapters) are implemented and awaiting owner review;** Phase 2 live train-board sign-off is pending the Rail Data Marketplace Consumer key. Phases 3–6 begin only when the owner gives the instruction.

## 1. Confirmed decisions

| Ref | Decision | What the approved plan does |
| --- | --- | --- |
| **B1 Hardware** | Pi Zero 2 W with 40-pin header fitted; monochrome Waveshare 5.83" e-Paper HAT V2 (648 × 480). | Targets the V2 panel and fitted header. The physical panel label is still checked at bring-up before choosing the driver. |
| **B2 Shutdown** | Momentary push button; it only triggers a clean shutdown. No battery/UPS management. | Hold button 3 s → systemd poweroff → app paints "Shutting down — safe to power off" → Pi halts. No soft-latch, UPS or battery monitoring; power is removed manually after the safe screen. |
| **B3 Stations** | Wallington and Carshalton; show trains calling at central London hubs/terminals, including Thameslink through trains. | Defaults: Wallington (`WLT`) and Carshalton (`CSH`), 2 departures each. Hub filter defaults: Victoria (`VIC`), London Bridge (`LBG`), Blackfriars (`BFR`), City Thameslink (`CTK`), Farringdon (`ZFD`), St Pancras International (`STP`). Through trains are included and labelled with a "via" hub (e.g. `St Albans City (via St Pancras)`). The hub list, station labels and departure counts are config/UI editable. |
| **B4 Weather locations** | Home postcode **SM6 0BB**; central London can be Kensington High Street or London Bridge; all location settings editable in config files. | Home is resolved from postcode `SM6 0BB` via postcodes.io to 51.3623, −0.1541. Central London defaults to London Bridge, postcode `SE1 9SP` (51.5047, −0.0860); Kensington High Street (`W8 5SE`, 51.5016, −0.1911) is the documented alternative. Labels, postcode/coordinates and lookup mode are stored in `config.json`, editable in the web UI or directly in the file; manual coordinates work if lookup fails. |
| **B5 Children** | Two children; before/after-school activity text plus a uniform requirement, focused on what to pack; weekly rota only, no A/B rotation. | The dashboard has a dedicated **UNIFORM / PACK** column alongside **BEFORE SCHOOL** and **AFTER SCHOOL**, one row per child. Each child has a weekly rota with `uniform`, `before` and `after` fields for every weekday. Empty fields show a dash. V1 layout is sized for two children. |
| **B6 Train data** | Owner will register for the Rail Data Marketplace API. | Registration is an owner action in parallel with Phase 1; the Consumer key is needed before Phase 2 live verification. It is stored only in `/etc/helperdisplay/secrets.env` on the device, never in the repository, config backup or web responses. The key is installed directly on the Pi and should not be sent in chat. |
| **B7 Web UI access** | No login; trusted guests; the Pi does nothing else. | LAN-only web UI with no accounts, login or PIN. No port forwarding; upstream secrets stay server-side. Anyone on the LAN can view and edit the config; this is accepted. |
| **B8 Power and Wi-Fi** | Wall supply assumed; power bank not to hand; good 2.4 GHz Wi-Fi in the kitchen. | V1 is built and accepted on a 5 V / 2.5 A wall USB supply. No battery management is included. The 2.4 GHz Wi-Fi requirement is met; signal strength is checked at install. Power-bank endurance is an optional later test once a model is available. |

## 2. Confirmations (all confirmed by the owner, 25 December 2026)

1. **Carshalton station:** Carshalton (`CSH`), not Carshalton Beeches (`CSB`). Confirmed.
2. **Central London weather default:** London Bridge (`SE1 9SP`); Kensington High Street (`W8 5SE`) remains a label/postcode/coordinate edit in the UI or config. Confirmed.
3. **Uniform/pack note:** one free-text note per child per weekday, shown in the dedicated **UNIFORM / PACK** column. Extra kit for a club can go in that note or the activity text. No separate uniform field per before/after slot. Confirmed.
4. **Through-train label:** `Final destination (via <last central hub>)`, e.g. `St Albans City (via St Pancras)`. No "via" is added when the destination is itself a hub. Confirmed.
5. **Departures per station:** 2 each initially (1–2 supported by the layout). Approved as part of the v1.0 plan.
6. **Home postcode handling:** `SM6 0BB` is sent over HTTPS to postcodes.io only when resolving the location (on save/reload); the resolved coordinates are cached, so normal weather refreshes send only coordinates to Open-Meteo. The postcode is stored in the local config and LAN-only config backups. Approved as part of the v1.0 plan.
7. **"All localisation editable in config":** confirmed to mean personal/location information — home and central London labels and postcode/coordinate choice, central hub list, station labels, children's names, rota and uniform notes. Language, units and time zone are fixed V1 defaults: **English, °C, mph and `Europe/London`**. No language/unit/time-format switching in V1.

## 3. Approved V1 defaults

| Topic | Default |
| --- | --- |
| Layout | Landscape 648 × 480, 1-bit; header, two weather blocks, Wallington and Carshalton train blocks (2 departures each), two-child grid with UNIFORM / PACK, BEFORE SCHOOL and AFTER SCHOOL columns, footer URL + attribution |
| Time, language and units | 24-hour clock, `Europe/London`, English, °C, mph, precipitation chance in % (fixed defaults) |
| Weather fields | Current temperature and condition, today's high/low, maximum rain chance |
| Weather refresh | Every 30 minutes; last-good data kept up to 3 hours with update time, then unavailable |
| Weather location modes | UK postcode via postcodes.io (cached) or manual latitude/longitude; exactly one mode per location |
| Train polling | Every 60 seconds per enabled station; hide departures once data is more than 3 minutes old |
| Train rows | Scheduled time, destination (`Final destination (via hub)` for through trains), platform (or `Plat TBC`), live status (`On time`, `Expected HH:MM`, `Cancelled`) |
| Station and hub defaults | `WLT` Wallington, `CSH` Carshalton; hubs `VIC`, `LBG`, `BFR`, `CTK`, `ZFD`, `STP`; all editable |
| Rota | Monday–Sunday, two children; per day: `uniform` note, before activity list, after activity list; no A/B rotation |
| E-ink refresh | Partial refresh on changed minute ticks; full refresh on boot, after rota/uniform/layout changes and every 10 minutes (configurable 5–60; tuned on the real panel) |
| Web UI | Port 8080; footer shows `http://<LAN-IP>:8080`; DHCP reservation recommended; optional `helperdisplay.local` mDNS alias; no login |
| Web UI pages | Status/preview, rota/uniform, stations/hubs, weather, display settings, config backup/restore |
| Config storage | `/var/lib/helperdisplay/config.json`, atomic validated writes, one `.bak` rollback copy; direct file edits watched and validated; postcode/coordinate cache in `state.json`; API key separately in `/etc/helperdisplay/secrets.env` |
| Platform | Raspberry Pi OS Lite 64-bit, Python, Flask + Waitress, Pillow, systemd |
| Attribution | `Weather Open-Meteo · Rail National Rail` in the footer; details in the web UI |
| Power | 5 V / 2.5 A wall USB supply; power bank optional later, no battery software |

## 4. Phase 2 implementation notes (for review)

These are implementation choices made within the approved architecture; they do not change the v1.0 decisions above.

- **Code layout:** `state.py` holds immutable normalised snapshots, freshness helpers and the atomic `StateStore`; `providers/http.py` is a shared synchronous `httpx` JSON client; `providers/postcodes.py`, `providers/weather_openmeteo.py`, `providers/weather_codes.py`, `providers/trains_darwin.py` implement the adapters; `providers/service.py` (`DataService`) wires them to config/state, runs the background schedule and writes the status payload.
- **HTTP policy:** explicit connect/read timeouts (postcodes.io 3 s/4 s; Open-Meteo and LDBWS 3 s/6 s), two attempts by default, bounded exponential backoff for timeouts/network errors/HTTP 408/425/429/5xx only, no redirect following, and sanitised errors that never include headers, secrets or upstream response bodies.
- **State format:** `state.json` is versioned (`schema_version: 1`) with top-level `geocoding`, `weather` and `trains` objects, written atomically (mode 0640 on POSIX). Malformed entries are skipped individually on load with warnings; a corrupt file is left untouched until the next successful update. Snapshots retain `generated_at`/`fetched_at`, raw service count, filter inputs (`central_london_crs`, `max_departures`), the truncation flag, calling points, matched hubs, via hub, operator and service ID for diagnostics.
- **Postcode lookup:** explicit boot/save only; cache key is the normalised postcode; a lookup failure never deletes an existing cache entry; manual-coordinate locations never call postcodes.io; per-postcode single-flight. Weather refreshes never call the geocoder.
- **Weather:** Open-Meteo request sends coordinates only, `timezone=Europe/London`, `forecast_days=1`, `temperature_unit=celsius`, current `temperature_2m,weather_code` and daily `temperature_2m_max,temperature_2m_min,precipitation_probability_max`. Retry backoff is 60 s doubling to a 900 s cap. Freshness is inclusive up to 3 hours; refresh is due at exactly `weather.refresh_minutes`; per-location single-flight.
- **Trains:** default base URL `https://api1.raildata.org.uk/1010-live-departure-board-dep1_2/LDBWS/api/20220120` with `GetDepBoardWithDetails/{crs}` (`numRows=10`, `timeOffset=0`, `timeWindow=120`), header `x-apikey` and a project User-Agent. `HELPERDISPLAY_LDBWS_BASE_URL` overrides the base URL for development/proxies. Hub display names for via labels: VIC→Victoria, LBG→London Bridge, BFR→Blackfriars, CTK→City Thameslink, ZFD→Farringdon, STP→St Pancras; unknown hubs use the Darwin calling-point name. `Delayed` with no replacement time stays `Delayed`; any other unrecognised estimate maps to unknown (`On time`) rather than exposing raw upstream text. Poll deadline is 8 s; freshness is inclusive up to 3 minutes; stale boards are hidden (`snapshot: null`) with last-success/last-error metadata retained.
- **Status payload:** each weather location/station reports status, freshness, age, resolution, last success/attempt, sanitised error, consecutive failures and (weather) next retry time; the snapshot is included only when fresh and matching the current coordinates/filter and (for trains) only when the key is configured and the station is enabled. Not-configured trains expose a fixed message naming the environment variable, never a key.
- **Simulator integration:** a `DataService` is optional in `SimulatorApp`; plain simulator runs remain offline. CLI opt-in is `--live-data` with `--state`/`--status` paths (dev defaults `.helperdisplay-dev/state.json` and `.helperdisplay-dev/status.json`). One-shot mode refreshes synchronously; long-running mode uses the background runtime, which refreshes on boot, on applied config changes, polls trains every 60 s and checks weather on its interval/backoff. The placeholder frame is unchanged; live data is not yet drawn.
- **Pending live verification:** with `HELPERDISPLAY_RDM_CONSUMER_KEY` installed, check real WLT/CSH boards for calling-point completeness (the adapter records `board_is_truncated`/`raw_service_count`; if calling points are incomplete, add the architecture's `GetServiceDetails` fallback), Thameslink through-train inclusion, via-hub correctness, platform/status fields, subscription/auth behaviour and request volume/terms. Postcode lookup (SM6 0BB, SE1 9SP) and Open-Meteo weather were smoke-tested live; SM6 0BB and SE1 9SP resolve and cache as documented.

## 5. Approval record and next steps

- **Approved:** Plan v1.0, Architecture v1.0 and this Decision Log v1.0, by the owner on 25 December 2026.
- **Phase 0:** complete. There are no open design questions.
- **Phase 1 status:** implemented after the owner's instruction; awaiting owner review. See [README.md](../README.md) for what was delivered and how to run the simulator and tests.
- **Phase 1 scope:** repository skeleton, config schema and store (including direct file-edit detection), simulator mode and test harness.
- **Phase 2 status:** implemented after the owner's instruction; awaiting owner review. Postcode and weather adapters were smoke-tested live; live train-board verification is pending the RDM Consumer key, so Phase 2 is not yet signed off.
- **Phase 2 scope:** postcode lookup, Open-Meteo weather and Darwin train adapters with caching, timeouts, retries/backoff, single-flight, freshness rules, persistent state/status and sanitised fixtures/tests; optional live-data wiring in simulator mode.
- **Next step:** owner review of Phase 2 (with live WLT/CSH board verification once the key is installed) and Phase 3A/3B, then instruction to continue with Phase 3C–3D (refresh policy and coordinator, real-panel adapter).

## 6. Phase 3A/3B implementation notes (for review)

Phase 3 was split at the owner's request into shorter sessions: 3A renderer foundation / happy path, 3B edge cases and fit/legibility rules, 3C refresh policy and coordinator, 3D Waveshare V2 adapter and real-panel smoke test. These are implementation choices within the approved architecture; they do not change the v1.0 decisions.

- **Pure renderer:** `render/dashboard.py` renders `(config, state, status, now, web_address, flags)` into a 648 × 480 mode `1` `Frame` with zones and fit warnings; no network, filesystem or hardware access. The same function is intended for the e-ink panel and the Phase 4 web preview.
- **Layout and fonts:** `render/layout.py` defines fixed 8 px-aligned zones (header 72 px, weather 88 px, trains 160 px, kids 120 px, footer 40 px). Bundled DejaVu Sans / DejaVu Sans Mono (Bitstream Vera / DejaVu open licence, `render/fonts/DejaVu-LICENSE.txt`) provide bold labels and tabular clock/departure times; weather conditions use built-in vector icons, never colour emoji. Fonts are included via `[tool.setuptools.package-data]`.
- **Fit reporting:** `render/canvas.py` ellipsis-truncates overflowing text and collects structured warnings on `Frame.warnings`, surfaced in `zones.json` and `manifest.jsonl`. Warnings let golden tests prove that normal content fits legibly while 3B can enforce stricter rules for real notes.
- **Simulator wiring:** `app.py` now paints the dashboard instead of the Phase 1 placeholder, using `DataService.status(config)` for freshness and update-time labels and `detect_lan_url(port)` for the footer address. Offline simulator runs stay offline and show explicit unavailability messages; the `placeholder.py` frame is retained only as a diagnostic/test helper.
- **Test coverage (3A):** `tests/golden/test_dashboard_golden.py` checks the deterministic 648 × 480 PNG from the approved fixtures, zone bounds, zero warnings, rota weekday selection and overflow warnings. Full suite at 3A: 391 passed.
- **Finalised fit rules (3B):** character limits in `limits.py` are tightened against the real columns (`MAX_CHILD_NAME_CHARS=16`, `MAX_UNIFORM_CHARS=28`, `MAX_ACTIVITY_CHARS=22`, `MAX_ACTIVITIES_PER_SLOT=3`, up to `KIDS_MAX_LINES=2` wrapped lines at 16 px line height). `render/fit.py` holds the single pixel-measurement/wrapping implementation: `config.py` rejects labels, names, uniform notes and joined before/after lists that would overflow, while the renderer wraps deterministically and emits a warning if given unsanitised content. All accepted configs therefore render with zero fit warnings; the Phase 4 preview uses the same validator and renderer.
- **Edge-case states (3B):** weather retains last-good data for up to 3 hours with `Updated HH:MM`, then shows `Weather unavailable · last updated HH:MM`; unresolved locations show `Location unresolved` only in that block; stale trains show `Live train data unavailable · last updated HH:MM`; zero enabled stations/children show `Not configured` / `No children configured`; empty rota slots show `-`; unsynced clock shows `--:--` / `Waiting for network time`; no LAN address shows `Wi-Fi not connected`. `render_shutdown_frame()` provides the safe-to-power-off frame for Phase 3C/5.
- **Test coverage (3B):** five deterministic golden PNGs (normal, stale/offline, unresolved location + unsynced clock, empty sections, shutdown) plus fit/warning checks across all 7 weekdays and all 100 WMO codes, all 10 built-in icons, maximal valid content and schema rejection of overflowing content. Full suite: 398 passed. A live offline-key `--live-data` smoke run rendered with zero layout warnings; WLT/CSH live boards remain pending the RDM Consumer key.
- **Owner action in parallel:** register for Rail Data Marketplace (free account; subscribe to the *Live Departure Board* product). The Consumer key will be installed on the Pi during setup; do not commit it to this repository or send it in chat.
