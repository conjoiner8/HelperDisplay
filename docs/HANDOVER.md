# HelperDisplay — Handover Guide

**Status:** V1 handover documentation prepared · **Date:** 1 January 2027

This guide is the entry point for installing, operating, recovering and accepting the HelperDisplay kitchen dashboard. Product scope and acceptance criteria remain the approved documents in [PLAN.md](PLAN.md), [ARCHITECTURE.md](ARCHITECTURE.md) and [DECISIONS.md](DECISIONS.md).

## Document map

| Document | Use it for |
| --- | --- |
| [INSTALL.md](INSTALL.md) | Hardware wiring, Raspberry Pi OS preparation, first installation, first boot, panel smoke test and updates |
| [OPERATIONS.md](OPERATIONS.md) | Day-to-day operation, web UI tasks, service control, logs, backups, API-key rotation and power/shutdown |
| [TROUBLESHOOTING.md](TROUBLESHOOTING.md) | Diagnosing boot loops, GPIO/SPI problems, unavailable web UI, train/weather/NTP failures, display issues and button problems |
| [ACCEPTANCE.md](ACCEPTANCE.md) | Final V1 acceptance walkthrough, 72-hour soak evidence template and owner sign-off |

## Quick start

1. Confirm the hardware: Raspberry Pi Zero 2 W with a 40-pin header, Waveshare 5.83" monochrome e-Paper HAT **V2 (648 × 480)**, momentary shutdown button between GPIO 5 and GND, and a 5 V / 2.5 A wall USB supply.
2. Install Raspberry Pi OS Lite (64-bit), configure Wi-Fi and `Europe/London`, enable SPI, and reboot.
3. Copy this repository to the Pi and run `sudo bash deploy/install.sh`.
4. Open `http://<Pi-LAN-IP>:8080/` from a phone or computer on the home LAN.
5. Set the children/rota/uniform notes, set your real home postcode (the public repo ships the redacted placeholder `SM6 XXX`) and confirm the station, hub and weather settings.
6. Install the Rail Data Marketplace Consumer key in `/etc/helperdisplay/secrets.env`, then restart `helperdisplay.service` when the key is available.
7. Verify the services, panel smoke sequence, reboot/cold-plug start, safe shutdown button and LAN URL.

Detailed steps are in [INSTALL.md](INSTALL.md).

## System at a glance

- **Display:** 648 × 480 1-bit e-ink, landscape. Header/clock, home and central London weather, Wallington and Carshalton train departures, two-child rota with daily **Uniform / what to pack**, before/after-school activities, and a footer with the LAN URL and attribution.
- **Refresh:** minute-aligned partial updates; full refresh at boot, after config saves and periodically for ghosting control; trains are shown only while up to 3 minutes old; weather retains last-good data for up to 3 hours with an update time.
- **Configuration:** one validated local JSON file at `/var/lib/helperdisplay/config.json`, editable through the LAN web UI or directly on the device. Invalid edits never replace the last good config.
- **Web UI:** Flask/Waitress on port 8080 by default, LAN-only, no login by design. See [OPERATIONS.md](OPERATIONS.md#web-ui-tasks).
- **Data:** Open-Meteo weather, postcodes.io UK postcode lookup, National Rail Darwin Live Departure Board via Rail Data Marketplace, and the Pi's NTP-synced system clock.
- **Services:** `helperdisplay.service` (unprivileged display/web/data process) and `helperdisplay-shutdown.service` (separate root GPIO 5 button daemon).
- **No cloud dependency for setup or UI:** all HTML/CSS/JS/font assets are bundled; the UI works offline except for live weather/trains/postcode lookups.

## Files that matter

| Path | Purpose |
| --- | --- |
| `/opt/helperdisplay/` | Application code and virtual environment (`/opt/helperdisplay/.venv`) |
| `/var/lib/helperdisplay/config.json` | Active validated configuration |
| `/var/lib/helperdisplay/config.json.bak` | Previous valid configuration (rollback copy) |
| `/var/lib/helperdisplay/state.json` | Last-good weather/train snapshots and postcode → coordinates cache; no secrets |
| `/var/lib/helperdisplay/status.json` | Diagnostic data status emitted by the app |
| `/etc/helperdisplay/secrets.env` | Root-owned `HELPERDISPLAY_RDM_CONSUMER_KEY` environment file; never in config, backups or the repository |
| `/etc/systemd/system/helperdisplay.service` | Display/web/data service unit |
| `/etc/systemd/system/helperdisplay-shutdown.service` | Shutdown-button daemon unit |
| `/run/helperdisplay/` | Private runtime working directory (lgpio notification pipe); recreated at service start |
| `/run/helperdisplay-shutdown/` | Private runtime working directory for the root button daemon |

## Current open items

These do **not** prevent operation but must be completed before final acceptance:

- **Rail Data Marketplace Consumer key / live train sign-off.** The application starts and reports trains as `not configured` until the key is installed. Install it on the Pi only; never commit it or send it in chat.
- **72-hour wall-power soak** — in progress at the time of writing. Record evidence in [ACCEPTANCE.md](ACCEPTANCE.md).
- **Display readability updates** — font sizes/bold usage are planned; after layout changes, rerun the golden-image/layout tests and re-check the on-panel readability/preview acceptance items.
- **Final owner acceptance walkthrough** — complete the checklist in [ACCEPTANCE.md](ACCEPTANCE.md).
- Optional power-bank endurance test only when an always-on/low-current bank is available; no battery management is included in V1.

## V1 boundaries

V1 deliberately has no touch input, no mobile app, no Tube/bus/calendar/holiday rules, no Week A/Week B rota, no third station/child without a layout revision, no remote internet access, no user accounts/login, and no UPS/soft-latch/battery management. The accepted power model is a continuous 5 V wall USB supply; the shutdown button requests a clean halt and the user removes power after the safe-to-power-off screen.

## Handover checklist

- [ ] Install and first boot verified per [INSTALL.md](INSTALL.md).
- [ ] Web UI reachable from a phone and a computer on the LAN.
- [ ] Rota/uniform, weather location, station/hub and display settings edits apply to the display.
- [ ] Config backup downloaded and a validated restore tested.
- [ ] RDM key installed and live WLT/CSH boards verified (when available).
- [ ] `sudo bash deploy/install.sh` re-run/update path tested without losing config/state.
- [ ] 72-hour soak evidence recorded in [ACCEPTANCE.md](ACCEPTANCE.md).
- [ ] Short press and 3-second hold shutdown tests passed.
- [ ] Final acceptance checklist signed in [ACCEPTANCE.md](ACCEPTANCE.md).

For recovery, start with the symptom-based sections in [TROUBLESHOOTING.md](TROUBLESHOOTING.md) and collect `journalctl -u helperdisplay.service` output before changing files.
