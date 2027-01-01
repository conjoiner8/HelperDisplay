# HelperDisplay — Project Plan

**Status:** Approved · **Version:** 1.0 · **Date:** 25 December 2026

Version 1.0 is the approved plan. It incorporates the feedback and confirmations received on 25 December 2026; the full decision record is in [DECISIONS.md](DECISIONS.md). It supersedes v0.1 and v0.2.

This document describes what will be built. The technical design is in [ARCHITECTURE.md](ARCHITECTURE.md).

**Phase 0 (approval) is complete. Phase 1 (foundation) is implemented and awaiting owner review;** Phase 2 (data adapters), Phase 3A/3B/3C/3D (renderer, edge cases, refresh policy/coordinator, Waveshare V2 adapter and smoke sequence), Phase 4 (LAN web UI and JSON API) and Phase 5 (systemd units, installer, boot start and shutdown-button daemon) are implemented and awaiting owner review. Phase 6 handover documentation is prepared; the 72-hour soak is in progress, display readability updates are planned, and final acceptance is pending.

## 1. Goal

Build a reliable, low-maintenance kitchen display that answers the household's morning and afternoon questions at a glance:

1. What time and day is it?
2. What is the weather like at home and in central London?
3. When are the next trains from Wallington and Carshalton towards central London?
4. For each of the two children, what are they doing before and after school today, and what uniform or kit do they need to pack?

The display must survive everyday household use: power cuts, Wi-Fi outages, train API outages, and someone pressing the shutdown button.

## 2. V1 scope

### In scope

- **Hardware integration** for a Raspberry Pi Zero 2 W (40-pin header fitted) and a confirmed Waveshare 5.83" monochrome e-Paper HAT **V2, 648 × 480**, with partial refresh.
- **A single landscape dashboard** showing time/date, two weather summaries, trains from Wallington and Carshalton, today's children's rota with a dedicated uniform/kit column, and the web UI address.
- **Minute-by-minute updates** for the clock and train departures, with partial e-ink refresh and periodic full refresh to control ghosting.
- **Periodic weather updates** (default every 30 minutes) for home (SM6 XXX by postcode) and central London (default London Bridge), with all location settings editable in config.
- **Two children, weekly rota**: before-school and after-school activities plus a per-day uniform/what-to-pack note, designed so the display answers "what do we need for school today?".
- **Local configuration** in one validated JSON file on the Pi, editable through a LAN-only web UI or directly on the device.
- **A web UI** with live preview, rota/uniform editor, stations and central-hub selection, weather location lookup, display settings, status, and config backup/restore.
- **Automatic start at boot** via systemd, with no login required.
- **A clean-shutdown button**: hold for three seconds, the screen confirms it is safe to remove power, then the Pi halts.
- **Graceful degradation**: if the network, postcode lookup or an upstream API is unavailable, the display says so clearly rather than showing misleading data.

### Out of scope for V1

- Touch input, buttons for navigating pages, or a mobile app.
- Tube/underground, bus, traffic, or journey planning.
- Calendar sync, school timetable sync, or multi-week (Week A/Week B) rotas, and holiday/school-closure rules.
- More than two children or more than two enabled stations without a layout revision.
- Remote access from outside the home LAN, user accounts, cloud backup, or syncing config between devices.
- Battery management, UPS integration or soft-latch power control. V1 is built and accepted on a wall USB supply; a power bank can later supply 5 V like any USB source, with no software battery handling.

## 3. Proposed display

The panel is natively **648 × 480 pixels, landscape, 1-bit black/white**. The layout is now sized around the confirmed content: two stations, two children, and a dedicated uniform/kit column.

Approximate layout (not to scale; names and times are illustrative):

```text
+------------------------------------------------------------------+
| Friday 25 December                                   14:32       |
| Today                                                (large)     |
+------------------------------------------------------------------+
| HOME                          | CENTRAL LONDON                   |
| 8°  Overcast                  | 10°  Light rain                  |
| H 11°  L 4°  Rain 40%         | H 12°  L 7°  Rain 60%            |
+------------------------------------------------------------------+
| TRAINS                                         updated 14:31     |
| WALLINGTON                                                       |
|   14:36  London Victoria      Plat 2    On time                  |
|   14:44  London Bridge        Plat 1    On time                  |
| CARSHALTON                                                       |
|   14:39  London Victoria      Plat 1    On time                  |
|   14:49  St Albans City (via St Pancras)  Plat 1  On time        |
+------------------------------------------------------------------+
| KIDS TODAY                                                       |
|              UNIFORM / PACK      BEFORE SCHOOL    AFTER SCHOOL  |
| Child 1      PE kit + trainers   Breakfast club   Football      |
| Child 2      Normal uniform      —                Drama club    |
+------------------------------------------------------------------+
| http://192.168.1.42:8080    Weather Open-Meteo · Rail National Rail |
+------------------------------------------------------------------+
```

### Content rules

- **Time and date:** 24-hour clock, weekday and date, `Europe/London` time zone (so GMT/BST changes are automatic). Seconds are not shown.
- **Weather:** for home and central London: current temperature and condition, today's high/low, and maximum chance of rain. Conditions are text plus a simple built-in monochrome icon; no colour emoji.
  - **Home** defaults to the postcode **SM6 XXX**, resolved to coordinates (51.3623, −0.1541).
  - **Central London** defaults to **London Bridge** (postcode SE1 9SP, resolved to 51.5047, −0.0860). **Kensington High Street** (postcode W8 5SE, resolved to 51.5016, −0.1911) is the documented alternative.
  - Both locations' display labels, postcodes/coordinates and selection are stored in config and editable via the web UI or directly in the config file. Changing to Kensington High Street is a config/UI edit, not a code change.
- **Trains:** departures from **Wallington (WLT)** and **Carshalton (CSH)**, two per station by default. Each row shows scheduled departure time, destination, platform (or `Plat TBC`), and live status (`On time`, `Expected HH:MM`, `Cancelled`, etc.).
  - **Central London filter:** a departure is included when the train calls at any configured central London hub/terminal. The default hub list for these stations is: London Victoria (`VIC`), London Bridge (`LBG`), London Blackfriars (`BFR`), City Thameslink (`CTK`), Farringdon (`ZFD`) and London St Pancras International (`STP`). The list is editable in config and the web UI.
  - **Through trains:** services such as the Thameslink trains from Carshalton to St Albans City, Luton or Bedford are included because they call at Blackfriars, City Thameslink, Farringdon and St Pancras before continuing north. For a train whose final destination is not itself a central hub, the row adds a "via" hub: `St Albans City (via St Pancras)`, using the last matching central hub. The exact wording will be tuned to fit the layout.
  - **Operators:** Wallington is served by Southern (London Victoria and London Bridge); Carshalton is served by Southern (London Victoria) and Thameslink (the central London through services). The filter handles both without per-operator rules.
  - Carshalton means **Carshalton station (CSH)**, not Carshalton Beeches (CSB). Confirmed by the owner.
- **Children's rota:** today only, with one row per child. Columns are **Uniform / Pack**, **Before school** and **After school**.
  - Each child has, for every weekday, a `uniform` text note (e.g. "PE kit + trainers", "Mufti", "Normal uniform") and before/after activity lists.
  - The uniform/pack note is a first-class field on the display, not buried inside activity text. If an after-school club needs extra kit, that can be written in this note or in the activity text.
  - Empty slots and empty uniform notes show a dash.
  - The V1 layout is designed for **two children**. A third child would need a layout revision.
- **Footer:** the LAN web address for the config UI, plus required data-source attribution. If no LAN address is available, the footer says so.
- **Freshness:** stale or unavailable data is never presented as live. Trains older than three minutes are hidden and replaced with an "unavailable" message and last-success time; weather may be shown for up to three hours with its update time.

### Layout capacity

The 648 × 480 canvas is sized for the confirmed content:

- 2 stations (Wallington and Carshalton) sharing 4 departure lines in total; the default is 2 departures each, and disabling one station allows the other to show up to 4.
- 2 children, each with a uniform/pack note and before/after activity lists.

The final character/line limits will be set by layout tests and validated against typical content such as "PE kit + trainers" and multi-item activity notes. The web UI will preview the exact result and block content that cannot fit legibly rather than shrinking text indefinitely. If a real note needs more room, the layout will be adjusted before the renderer is finalised. Adding a third station/child or more departures later would be a layout revision.

## 4. Refresh, boot and failure behaviour

### Content refresh cadence

| Content | Source | Refresh | If the source is unavailable |
| --- | --- | --- | --- |
| Time and date | Pi system clock, kept in sync by NTP | Every minute, aligned to the wall clock | Before NTP sync, show a "waiting for time" state instead of a possibly wrong time |
| Trains | National Rail Darwin, via a cached train adapter | Polled every 60 seconds; painted at the minute tick | Keep data for up to 3 minutes; after that replace with `Live train data unavailable · last updated HH:MM` |
| Weather | Open-Meteo, cached | Every 30 minutes (configurable) | Keep last good data for up to 3 hours with an `Updated HH:MM` label; after that show unavailable |
| Weather location | Postcode resolved via postcodes.io at save/reload, cached | On config save, direct config edit, or first boot after a change | Show `Location unresolved` for that weather block and a status/UI error; manual coordinate mode is the fallback |
| Children's rota and uniform notes | Local config file | At midnight rollover, and immediately after a web save or valid direct config edit | Keep the last good config |
| Web address | Detected LAN IP + port | Re-evaluated on every render/network change | Show `Wi-Fi not connected` |

### E-ink refresh policy

- **First frame after boot:** full refresh, to establish a clean baseline.
- **Normal minute updates:** partial refresh, with no full-screen flash.
- **Periodic clean-up:** a full refresh (brief multi-second flicker) every 10 minutes by default, and immediately after a rota/layout/uniform save or valid direct config edit. The interval will be tuned on the real panel between 5 and 60 minutes to balance ghosting against flicker.
- **No overlaps:** the app never starts a new refresh while the panel is busy, and never lets a slow weather or train request hold up the minute tick for more than a few seconds.
- **Unchanged content:** if a zone's rendered pixels have not changed, it is not redrawn; the clock guarantees at least a time update each minute.

### Boot behaviour

- Power is applied by plugging in the USB wall supply. The Pi boots unattended; systemd starts the display app without waiting for a login.
- The service does not wait indefinitely for the internet. It starts, loads config and cached data, and shows the dashboard as soon as the clock is trustworthy. Data sections fill in as network requests succeed.
- The previous e-ink image remains visible while the Pi boots, then is replaced by the first full refresh.
- If the system clock has not synchronised with NTP yet (the Pi Zero 2 W has no battery-backed clock), the screen clearly shows that it is waiting for the time rather than displaying an incorrect time.

## 5. Data sources

| Data | Source | Access and constraints |
| --- | --- | --- |
| Weather | [Open-Meteo](https://open-meteo.com/) forecast API | Free, no API key. Needs resolved latitude/longitude for each location. Attribution shown in the footer/about. |
| Postcode lookup | [postcodes.io](https://postcodes.io/) | Free UK postcode lookup, no API key. Used only when saving/reloading a postcode location; only the postcode is sent over HTTPS. The resolved coordinates are cached so weather refreshes do not depend on it. Manual coordinates are supported. |
| Trains | National Rail Darwin **Live Departure Board** JSON API (LDBWS), via Rail Data Marketplace | Free subscription and a Consumer key registered under your account (confirmed: you will register and supply it). The key is stored only on the device and never committed or exposed by the web UI. National Rail attribution is required. |
| Time | Raspberry Pi OS NTP sync (`systemd-timesyncd`) | Requires network access; time zone set to `Europe/London`. |
| Children's rota and uniform notes | Local config | No third party involved. |

The train, weather and postcode providers sit behind small adapters, so the rest of the app does not depend on a particular vendor. A different provider can be substituted later if access terms or coverage change, but V1 will implement only the chosen provider(s).

**Rail Data Marketplace action (yours):** register a free account, subscribe to the *Live Departure Board* product, and provide the Consumer key for installation on the Pi. Registration can run in parallel with Phase 1; the key is needed before Phase 2's live train verification. Do not paste the key into this repository.

## 6. Configuration and web UI

All day-to-day content lives in a single local file on the Pi, `/var/lib/helperdisplay/config.json`:

- weather locations: labels, postcode or manual coordinates (default home SM6 XXX; default central London London Bridge);
- train stations (Wallington, Carshalton), enabled state, departures per station, and the list of central London hub CRS codes;
- both children and their weekly rota: uniform/pack note, before-school activities, after-school activities;
- display settings such as the full-refresh interval.

**Editable content and fixed defaults:** the editable location/personal settings are weather labels and postcodes/coordinates, the central hub list, station labels and both children's names, rota and uniform notes. Language, units and time zone are fixed V1 defaults: English, °C, mph and `Europe/London`.

**Editing paths:** the web UI is the normal way to edit. The config file is also directly editable on the device ("all localisation editable in config files"): valid direct edits are detected and applied automatically, and invalid direct edits are rejected without replacing the working config. Web-UI saves are validated, written atomically, and never overwrite the last good config with invalid data.

A lightweight web UI, served only on the home LAN, provides:

- **Status / preview:** a live preview generated from the exact same renderer used on the e-ink panel, plus last/next refresh times, data-source health, postcode-resolution status, current LAN address and URL.
- **Children & rota:** two-child weekly grid with explicit **Uniform / what to pack**, **Before school** and **After school** fields per weekday. Changes show on the display immediately after saving.
- **Stations:** Wallington and Carshalton enabled/ordered, departures per station, and the central London hub checklist (default VIC, LBG, BFR, CTK, ZFD, STP).
- **Weather:** labels, postcode lookup and manual coordinates for home and central London. Changing from London Bridge to Kensington High Street (or any other point) is a label + postcode/coordinate edit.
- **Display settings:** full-refresh interval and other safe, bounded settings.
- **Backup:** download and restore the config as JSON. API keys are never included in backups.

**Weather postcode lookup:** entering a UK postcode and pressing "Look up" resolves it via postcodes.io to latitude/longitude. The config stores either a postcode or manual coordinates (not both). Postcode lookups are cached in the state file; weather refreshes use the resolved coordinates, so an outage of the lookup service does not stop weather updates once a postcode is resolved. If a lookup fails, the location is marked unresolved and coordinates can be entered manually.

**Web address:** by default the app listens on port 8080 and the footer shows `http://<current-LAN-IP>:8080`. A DHCP reservation on your router is recommended so this address stays stable. An optional `http://helperdisplay.local:8080` alias can be provided via mDNS, but the raw IP URL is the primary address because it works on more phones and browsers.

**Secrets:** the train API Consumer key lives in a separate root-owned environment file, is loaded by systemd, and is never sent to the browser by the config API. The web UI only shows whether it is configured.

**Security:** LAN-only; no port forwarding. By your decision, V1 has **no login** and no user accounts: this is a trusted-home LAN, the Pi does only this job, and the data is not sensitive. Anyone on the LAN can view and edit the config, which is accepted.

## 7. Power, boot and clean shutdown

### Power

- **Assumed for build and acceptance:** a good-quality 5 V / 2.5 A micro-USB wall supply. The Pi boots whenever USB power is applied and runs continuously.
- **Power bank:** not required for V1 acceptance and no battery management is included. A power bank, when available later, simply supplies 5 V over USB; it should have an "always-on"/low-current mode, and will be soak-tested at that point. The chosen model is unknown for now.

### Shutdown control

The confirmed control is a **momentary push button**; no latching switch, soft-latch module or UPS is included. The button does not switch the 5 V supply directly; it signals shutdown:

1. Hold the button for three seconds (short presses are ignored to prevent accidental shutdowns).
2. A small root-run shutdown service asks systemd to power off.
3. The display app receives the normal systemd stop signal, paints a "Shutting down — safe to power off" screen, and exits cleanly.
4. The Pi halts. When the screen says it is safe and the board is no longer active, unplug the USB power. Power remains connected only until you unplug it; no automatic power cut is added.

## 8. Build phases

Phase 0 is complete (v1.0 approved on 25 December 2026). Phases 1 (foundation) and 2 (data adapters), plus Phase 3A/3B/3C/3D (renderer foundation, edge cases/fit rules, refresh policy/coordinator, Waveshare V2 adapter and bring-up smoke sequence), Phase 4 (LAN web UI and JSON API) and Phase 5 (systemd units, install script, boot start, shutdown button and production paths) have been implemented and await owner review. Phase 6 handover documentation is prepared; the 72-hour soak is in progress, planned display readability/font updates remain, and final acceptance is pending. Phase 2's live train-board sign-off is pending the owner installing the Rail Data Marketplace Consumer key; postcode and weather providers have been smoke-tested live. Each phase ends with a reviewable result; hardware/API unknowns are tested early rather than after most of the code is written.

| Phase | Outcome | Done when |
| --- | --- | --- |
| **0. Approval and inputs** | Plan v1.0 approved; all confirmations recorded | **Complete.** Rail Data Marketplace registration remains an owner action in parallel with Phase 1 |
| **1. Foundation** | Repository skeleton, config schema and store (including direct file-edit detection), simulator mode, test harness | **Built — awaiting owner review.** Config validates and saves atomically; direct valid/invalid edits behave as specified; last-good config survives a bad save; `pytest` suite passes |
| **2. Data adapters** | Postcode lookup, weather and train adapters with caching, timeouts and freshness rules | **Built (fixtures) — awaiting owner review; live train-board sign-off pending RDM key.** Postcode and weather adapters live-smoke-tested (SM6 XXX and SE1 9SP resolve and cache); fixtures cover WLT/CSH boards, Thameslink through trains, delays, cancellations, missing platforms and failures. Not signed off until live WLT/CSH boards are verified with the key on the device |
| **3. Rendering and display** | Dashboard renderer with uniform/kit column, 648 × 480 preview PNGs, Waveshare display adapter and refresh policy | **3A/3B/3C/3D built — awaiting owner review; on-device smoke test pending.** Golden-image/layout tests pass for two stations, two children and edge cases; refresh coordinator implements §4; Waveshare V2 adapter and `--hardware --panel-smoke` bring-up sequence are tested against the real vendored driver with a fake `epdconfig`; hardware run on the Pi will confirm timings and readable output |
| **4. Web UI** | LAN web app for preview, rota/uniform, stations/hubs, weather postcode lookup, settings, status and backup | **Built — awaiting owner review.** Flask/Waitress server with local assets, same-origin JSON write guards, status/preview, rota/uniform editor, stations/hubs, weather locations with postcode lookup/manual coordinates, display settings, backup/restore and the full JSON API; `--simulator --live-data --web` serves the UI while the coordinator paints. Edits save atomically, request a full display refresh and reject invalid input with field-level errors without losing the last good config; on-LAN phone/laptop verification and on-device check remain owner actions |
| **5. Appliance behaviour** | systemd units, install/setup script, boot start, shutdown button, footer URL | **Built — awaiting owner review; on-Pi verification pending.** `deploy/install.sh` checks OS/SPI, installs packages, creates the `helperdisplay` user/groups and `/opt/helperdisplay` venv with hardware extras, installs the default config and an empty `secrets.env` template, copies/enables/starts both systemd units; `helperdisplay.service` runs hardware/live-data/web with early boot and `TimeoutStopSec=25`; `helperdisplay-shutdown.service` runs the root GPIO 5 daemon (3 s hold, debounce, single `systemctl poweroff`, no retry loop); production state/status paths default to `/var/lib/helperdisplay`; footer/status use the bound LAN URL. Reboot/cold-plug, button short/long-press safe-screen/halt and phone/laptop LAN URL checks remain on-Pi owner actions |
| **6. Hardening and handover** | Ghosting tuning, 72-hour soak on wall power, docs, final acceptance walkthrough | **Docs prepared — soak and final acceptance in progress.** Handover guides cover install, operations, backup/restore, API-key rotation, troubleshooting and the acceptance/soak record (`docs/HANDOVER.md`, `INSTALL.md`, `OPERATIONS.md`, `TROUBLESHOOTING.md`, `ACCEPTANCE.md`). 72-hour wall-power soak is running; display readability/font updates are planned; final acceptance criteria below and sign-off remain once soak, readability changes and live train-board checks are complete; power-bank test only if a suitable bank is available |

## 9. Acceptance criteria for V1

- **Unattended start:** after a cold power-up on the wall supply, the dashboard appears without any login or manual action, even if the internet is initially unavailable.
- **Correct clock:** time and date match `Europe/London`, minute updates stay aligned, DST is handled, and no unverified time is presented as current.
- **Weather:** home (SM6 XXX by postcode by default) and central London (London Bridge default, or the configured alternative such as Kensington High Street) show the agreed fields, update every 30 minutes by default, and carry a clear age/unavailable indicator when stale. Changing location labels, postcodes or coordinates in config or the web UI changes the weather without code changes; manual coordinate mode works if postcode lookup fails.
- **Trains:** Wallington (WLT) and Carshalton (CSH) each show the agreed number of future departures (default 2) that call at the configured central hubs. Thameslink through services from Carshalton (e.g. towards St Albans City/Luton/Bedford) are included and clearly labelled with their central hub. Delays, cancellations and missing platforms are handled. A failed station request does not erase other stations; data older than 3 minutes is not shown as live.
- **Children's rota and uniform:** the display shows today's uniform/pack note and before/after activities for both children, with dashes for empty fields, and switches correctly at midnight. Edits from the web UI or direct valid config changes appear on the next refresh.
- **Web UI:** reachable at the footer address from at least one phone and one computer on the LAN; postcode lookup, rota/uniform editing, station/hub settings and previews work; config backup/restore works; no API key is exposed; no login is required by design.
- **E-ink quality:** minute updates are partial; periodic full refresh clears ghosting to an acceptable level over a 72-hour soak; refresh operations never overlap.
- **Clean shutdown:** holding the button for three seconds produces the safe-to-power-off screen and halts the Pi; a short press does nothing; a power interruption after the safe screen boots cleanly. No soft-latch or battery management is present.
- **Power:** works continuously from the agreed wall USB supply for the soak period. Power-bank endurance is not a V1 acceptance criterion while no model is available.
- **Reliability:** 72 hours of continuous operation with no manual restarts, no unhandled exceptions, and stable memory use.
- **Documentation:** someone else can set up the device, find the web UI, change the rota/uniform notes, change weather locations, back up the config, rotate the API key and recover from common failure states using the project docs.

## 10. Main risks and mitigations

| Risk | Impact | Mitigation |
| --- | --- | --- |
| Rail Data Marketplace approval/key delay | Live train verification delayed | Register in parallel with Phase 1; build and test with fixtures; the rest of the app does not wait on the key |
| Calling-point data in LDBWS is incomplete for through trains | Thameslink services could be missed or mislabelled | Phase 2 API spike checks real boards for WLT and CSH; use service-detail calls or a different filtering path if needed; fixtures cover through services |
| Postcode lookup service unavailable or changes | New postcode edits cannot resolve | Cache resolved coordinates; manual latitude/longitude mode; retry and clear status. Weather refreshes never call the geocoder |
| Layout too tight with the uniform/pack column and real text | Truncated or cramped display | Layout is specifically two stations × two departures and two children; fit limits enforced; preview and warnings before freezing; revise layout with real content if needed |
| Partial refresh ghosting | Smudged text, poor readability | Full refresh at boot, after content/config changes and on a conservative periodic cadence; tune interval on the actual panel |
| Wrong station interpreted (Carshalton vs Carshalton Beeches) | Wrong departures shown | Assumed CSH; confirm in `docs/DECISIONS.md`; CRS is a one-line config change |
| No RTC on the Pi Zero 2 W | Wrong time for a short period after a cold boot without internet | Wait for NTP with a clear waiting state; test offline cold boot |
| Upstream API changes or outages | Stale/missing sections | Caching, timeouts, freshness labels, health status in the web UI, sanitised fixtures in tests, provider adapters |
| 2.4 GHz Wi-Fi signal at the mounting spot | Slow updates or dropouts | Kitchen coverage confirmed; check RSSI at installation and show it in the status page |
| Untrusted devices on the LAN | Anyone on the LAN could edit content | Accepted by decision: trusted LAN only, no port forwarding; the Pi does nothing else; no secrets in config backups |
| Power bank auto-shutoff when later used | Display stops unexpectedly | Not part of V1 acceptance; test the chosen bank for 24+ hours when available and use an always-on/low-current mode bank |

## 11. Approval record

Approved by the owner on 25 December 2026, including all confirmations in [DECISIONS.md](DECISIONS.md). Phase 0 is complete.

Phase 1 (foundation) was implemented after the owner instructed it to begin and awaits review. Phase 2 (data adapters) was implemented after the owner instructed it to begin and awaits review; postcode and weather were smoke-tested live, while live WLT/CSH train-board verification is pending the Rail Data Marketplace Consumer key. Phase 3 was split into 3A/3B/3C/3D at the owner's request; 3A (renderer foundation), 3B (edge cases and fit rules), 3C (refresh policy and coordinator) and 3D (real-panel adapter and bring-up smoke sequence) are implemented and awaiting review, with on-device hardware verification still to come. Registration remains an owner action; the Consumer key is installed on the Pi during setup and is not committed or sent in chat.
