# HelperDisplay

A kitchen e-ink information display built around a Raspberry Pi Zero 2 W and a Waveshare 5.83" monochrome e-Paper HAT.

It will show the time and date, weather for home (postcode SM6 0BB) and central London (London Bridge by default), live train departures from Wallington and Carshalton towards central London hubs, and what the two children need for school today, including before/after-school activities and uniform or kit requirements. Content is configured locally through a small web UI on the home network, and the display runs automatically whenever the Pi is powered.

## Status

**Phase 1 (foundation) is implemented and awaiting owner review.** Phase 0 (plan approval, v1.0) is complete. Phases 2–6 have not started.

Phase 1 delivered:

- Python package skeleton under `src/helperdisplay/` with bundled safe defaults.
- Strict, versioned config schema (Pydantic) matching the approved `config.json` shape.
- Atomic config store with a one-generation `.bak` rollback copy, boot fallback, direct file-edit detection and invalid-edit rejection.
- Simulator display adapter and simulator mode. Simulator mode currently paints a clearly marked **Phase 1 placeholder frame** (not the final dashboard) so the config → render → frame-artifact path can be exercised without hardware.
- `pytest` harness covering the schema, config store, placeholder renderer, simulator adapter and simulator app.

No hardware drivers, live data providers, final dashboard renderer, web UI or systemd units exist yet.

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

Run continuously (full refresh on start and on every applied config change; partial refresh on each minute tick; Ctrl+C to stop):

```powershell
.\.venv\Scripts\python.exe -m helperdisplay --simulator
```

`python scripts/dev_simulator.py --once` is an equivalent wrapper that works from a source checkout even before installing the package.

While the simulator runs, editing `.helperdisplay-dev/config.json` directly has the same effect as a web save:

- a **valid** edit is applied and triggers a full refresh;
- an **invalid** edit is left untouched on disk, reported in the log and in the store's status, and does **not** replace the working config or repaint the last good frame;
- a later valid edit recovers automatically.

Useful simulator options: `--config PATH`, `--output DIR`, `--watch-interval SECONDS`, `--once`, `--max-frames N`, `--log-level DEBUG`.

## Tests

```powershell
.\.venv\Scripts\python.exe -m pytest
```

The suite covers:

- **Schema:** approved defaults, strict types, postcode normalisation and exclusivity with manual coordinates, label/text limits, weekday completeness, unique CRS/hub/child rules, bounded refresh and port settings, JSON/UTF-8 error reporting.
- **Config store:** first-run bootstrap, boot fallback order (`config.json` → `.bak` → bundled defaults), atomic saves and backup rotation, failed-write safety, invalid-save rejection, valid/invalid/missing direct edits, same-size content-hash detection, background watcher, listener isolation, restore.
- **Simulator:** 1-bit frame contract, fixed 8 px-aligned placeholder zones, locale-aware weekday selection, simulator artifacts, minute-tick and config-change repaint behaviour, one-shot CLI.

## Configuration

Production path on the Pi (Phase 5): `/var/lib/helperdisplay/config.json`. In development the simulator uses `.helperdisplay-dev/config.json`.

- The schema is documented in [docs/ARCHITECTURE.md](docs/ARCHITECTURE.md#62-proposed-configjson-schema-version-1). Bundled defaults live in `src/helperdisplay/defaults/config.json`.
- Language (English), units (°C, mph), 24-hour time and `Europe/London` are fixed V1 defaults and are not part of the config.
- A weather location has a `label` and **either** a UK `postcode` **or** manual `latitude`/`longitude`, never both. Postcodes are normalised to upper case with one space (`sm60bb` → `SM6 0BB`).
- Content fit limits enforced by the schema are centralised in `src/helperdisplay/limits.py`. They are provisional until the Phase 3 layout tests finalise them.
- Optional fields set to `null` are omitted when the config is written.
- Saves are validated, written to a temp file in the same directory, flushed/fsynced, backed up to `config.json.bak`, then atomically replaced. If any step fails, the previous config stays active.
- Direct edits are polled every 2 seconds by default using mtime, size and SHA-256 of the file. Self-writes are ignored.
- No secrets belong in `config.json`; the Rail Data Marketplace key remains an owner action for Phase 2/5.

## Repository layout (Phase 1)

```text
pyproject.toml
README.md
docs/                         approved plan, architecture, decisions
scripts/dev_simulator.py      run simulator mode from a source checkout
src/helperdisplay/
  __main__.py                 python -m helperdisplay
  app.py                      simulator runner and CLI
  config.py                   schema, validation, atomic file-watching store
  limits.py                   provisional shared content-fit limits
  defaults/config.json        bundled safe defaults
  display/
    base.py                   adapter interface, Frame, Zone (648 x 480, 1-bit)
    simulator.py              writes PNG/zone/manifest artifacts
  render/
    placeholder.py            clearly marked Phase 1 diagnostic frame
  providers/                  placeholder package (Phase 2)
  web/                        placeholder package (Phase 4)
tests/
  conftest.py
  unit/                       schema, store, placeholder/simulator adapter
  integration/                simulator app loop and CLI
```

`display/waveshare_5in83_v2.py`, the real renderer, providers, web UI and deployment units are intentionally absent until their phases.

## Planning documents

| Document | Purpose |
| --- | --- |
| [docs/PLAN.md](docs/PLAN.md) | Approved scope, display, behaviour, refresh policy, phases, acceptance criteria and risks |
| [docs/ARCHITECTURE.md](docs/ARCHITECTURE.md) | Approved technical design: hardware, services, data sources, config, web UI and testing |
| [docs/DECISIONS.md](docs/DECISIONS.md) | Approved decision log: confirmed choices, approved assumptions and next steps |

## Next step

Review Phase 1, then instruct Phase 2 (postcode lookup, weather and train adapters with caching, timeouts and freshness rules). In parallel, the owner can register for Rail Data Marketplace and subscribe to the *Live Departure Board* product; the Consumer key will be installed on the Pi during setup and must not be committed or sent in chat.
