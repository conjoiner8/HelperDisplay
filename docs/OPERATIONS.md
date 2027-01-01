# HelperDisplay — Operations Runbook

Day-to-day operation, configuration, backup and key rotation for the installed appliance. For installation see [INSTALL.md](INSTALL.md); for fault diagnosis see [TROUBLESHOOTING.md](TROUBLESHOOTING.md).

## Services

| Service | Runs as | Purpose |
| --- | --- | --- |
| `helperdisplay.service` | `helperdisplay` (supplementary `spi`, `gpio`) | Display renderer/coordinator, web UI/API, live data refresh, config watcher and LAN URL |
| `helperdisplay-shutdown.service` | root | Watches GPIO 5 and requests a clean systemd poweroff after a 3-second hold |

Common commands (run on the Pi):

```bash
sudo systemctl status helperdisplay.service helperdisplay-shutdown.service --no-pager
sudo systemctl restart helperdisplay.service
sudo systemctl restart helperdisplay-shutdown.service
sudo systemctl stop helperdisplay.service helperdisplay-shutdown.service
sudo systemctl start helperdisplay.service helperdisplay-shutdown.service
```

`helperdisplay.service` is `Restart=always` with `RestartSec=5`. A deliberate stop is respected; a crashed/failed process is restarted automatically. `TimeoutStopSec=25` leaves time for an in-flight panel refresh and the safe-to-power-off frame on SIGTERM.

### Logs

```bash
sudo journalctl -u helperdisplay.service -b -n 100 --no-pager
sudo journalctl -u helperdisplay-shutdown.service -b -n 50 --no-pager
sudo journalctl -u helperdisplay.service -f          # follow live
sudo journalctl -u helperdisplay.service --since "24 hours ago" --no-pager
```

Logs go to journald; there is no custom log rotation. Provider errors are sanitised and never include the RDM key, request headers or upstream response bodies.

## Web UI tasks

Open `http://<Pi-LAN-IP>:8080/` from a phone or computer on the same LAN. The footer and status page show the current LAN URL; a DHCP reservation keeps it stable. There is no login by design and the UI is LAN-only.

### Status & preview

- Live 648 × 480 preview from the exact e-ink renderer.
- Last/next refresh, panel refresh counts, last duration, clock/NTP state.
- Weather/train source health, postcode resolution, recent errors, config revision and whether the RDM key is configured.
- **Refresh now** requests a normal render cycle.

### Children & rota

- Two children maximum, seven weekdays.
- Per day: **Uniform / what to pack**, **Before school**, **After school**.
- Add/remove activities within the layout limits; add/remove children (maximum two). Empty fields render as a dash.
- Use **Preview draft** before **Save and apply**. Saves are validated atomically and trigger a full display refresh.
- The display shows today's weekday in `Europe/London`; it switches at midnight.

### Stations & hubs

- Edit labels, CRS, departure count (1–4 per station), enabled state and order.
- The enabled stations together may use at most **4 departure lines**. Defaults are Wallington (WLT) and Carshalton (CSH), 2 each. Disable one station to let the other show up to 4.
- Check the central London hubs used for filtering: VIC, LBG, BFR, CTK, ZFD, STP by default. Add other three-letter CRS hubs if needed.
- A valid change triggers a full refresh and the data runtime refetches boards for the new filter.

### Weather

- Per location: display label and either a UK postcode or manual latitude/longitude (never both).
- The public repository's bundled default config uses the redacted placeholder `SM6 XXX`; it will show `Location unresolved` until you set a real home postcode or manual coordinates on the device.
- **Look up** resolves a postcode via postcodes.io and caches coordinates in `state.json`; it does not save the config until you press **Save and apply**.
- Lookup failure is shown without discarding the saved config; use manual coordinates as the fallback.
- One-click alternatives are offered for central London: Kensington High Street (`W8 5SE`) and London Bridge (`SE1 9SP`).
- Weather refreshes by coordinates only. The last-good snapshot remains visible for up to 3 hours with an update time; after that the block says unavailable.

### Display settings

- **Full refresh interval:** 5–60 minutes (default 10). Lower values reduce ghosting but increase flicker.
- **Weather refresh interval:** 5–180 minutes (default 30).
- `web.port` is an install/config-file setting, not editable in the UI, so a port change cannot lock you out mid-session. Changing it requires a restart.

### Backup

- **Download config backup** returns the canonical `config.json` as JSON, including postcodes/coordinates and rota content. It never contains the RDM key.
- **Restore from backup** reads a downloaded JSON file, validates it before writing, asks for confirmation, and triggers a full display refresh on success. Invalid backups leave the last good config active.

## Files and configuration

| Path | Notes |
| --- | --- |
| `/var/lib/helperdisplay/config.json` | Active config; validated JSON, mode `0640`, owned by `helperdisplay` |
| `/var/lib/helperdisplay/config.json.bak` | Previous valid config; used for rollback/restore after a bad file |
| `/var/lib/helperdisplay/state.json` | Cached postcodes and last-good weather/train snapshots; no secrets |
| `/var/lib/helperdisplay/status.json` | Diagnostic data-provider status snapshot |
| `/etc/helperdisplay/secrets.env` | Root:`helperdisplay`, mode `0640`; only place for the RDM Consumer key |
| `/opt/helperdisplay/` | Application and venv; root-owned and read-only to the service in normal operation |
| `/run/helperdisplay/`, `/run/helperdisplay-shutdown/` | Private runtime working directories for lgpio notification pipes; recreated at service start |

### Editing config directly

The file is the single source of truth. The app polls it approximately every 2 seconds and:

- applies a **valid** edit, updates the `.bak` rollback copy and triggers a full refresh;
- rejects an **invalid** edit, keeps the edited file untouched for inspection, keeps the last good config active, reports the issue on the status page and in the log;
- ignores self-writes.

Prefer the web UI. If editing directly, use a text editor that writes atomically enough to avoid partial reads (the store hashes file contents and retries on the next poll), then check the web status for validation errors. Keep file mode `0640` and ownership `helperdisplay:helperdisplay`.

The schema is documented in [ARCHITECTURE.md](ARCHITECTURE.md#62-proposed-configjson-schema-version-1). Important current limits:

- two stations maximum; each 1–4 departures, with the sum across **enabled** stations at most 4;
- 1–20 unique three-letter central-hub CRS codes;
- two children maximum with unique names/ids and all seven weekdays;
- full refresh 5–60 minutes; weather refresh 5–180 minutes;
- exactly one weather-location mode: postcode **or** latitude/longitude.

## Backups and restore

### UI backup/restore

Download a backup from the web UI after initial setup and before large rota/station changes. Restore through the UI; validation and confirmation are built in.

### Command-line backup

```bash
# Config and state (state is optional but useful for diagnostics)
sudo cp /var/lib/helperdisplay/config.json /var/lib/helperdisplay/state.json ~/
# Or save to a mounted USB drive
sudo cp /var/lib/helperdisplay/config.json /media/usb/helperdisplay-config.json
```

Config backups never include secrets. Back up `/etc/helperdisplay/secrets.env` separately only if you have a secure destination; do not place it in a repository or share it.

### Manual rollback after a bad direct edit

If the current `config.json` is invalid, the app continues using the last good in-memory config and `.bak`. To restore the previous file on disk:

```bash
sudo systemctl stop helperdisplay.service
sudo cp /var/lib/helperdisplay/config.json.bak /var/lib/helperdisplay/config.json
sudo chown helperdisplay:helperdisplay /var/lib/helperdisplay/config.json
sudo chmod 0640 /var/lib/helperdisplay/config.json
sudo systemctl start helperdisplay.service
```

You can also use a downloaded JSON backup and the web UI restore flow.

## Rotate the Rail Data Marketplace key

The key is read only from `HELPERDISPLAY_RDM_CONSUMER_KEY` in `/etc/helperdisplay/secrets.env`, loaded by systemd via `EnvironmentFile=-/etc/helperdisplay/secrets.env`.

```bash
sudoedit /etc/helperdisplay/secrets.env
# Replace the line with the new key; keep the file root:helperdisplay 0640:
# HELPERDISPLAY_RDM_CONSUMER_KEY=<new-key>
sudo chown root:helperdisplay /etc/helperdisplay/secrets.env
sudo chmod 0640 /etc/helperdisplay/secrets.env
sudo systemctl restart helperdisplay.service
sudo journalctl -u helperdisplay.service -n 40 --no-pager
```

Then check the web status page: the key should show as **configured**, train stations should become live after a poll, and the key itself must never appear in the page, config, backups, status JSON or logs. If the key is absent or empty, the app still runs; trains show `not configured`/unavailable with an explanation.

## Updates and maintenance

### Update application code

The installer is the supported update path:

```bash
# On the Pi, from the new repository checkout:
sudo bash deploy/install.sh
```

It preserves config/state/secrets, replaces the application and venv package, installs the units, and restarts both services. Verify afterward:

```bash
sudo systemctl status helperdisplay.service helperdisplay-shutdown.service --no-pager
sudo journalctl -u helperdisplay.service -b -n 60 --no-pager
```

If a display/layout change was made, rerun the test suite and panel smoke test before relying on it; see [ACCEPTANCE.md](ACCEPTANCE.md).

### Restart after changing a non-UI setting

`web.port` is the main non-UI setting. Edit `/var/lib/helperdisplay/config.json` (or pass `--web-port` only for a manual run) and restart `helperdisplay.service`. The systemd unit normally passes explicit config/state/status paths and enables `--web`.

### Logs and housekeeping

- Keep the root filesystem healthy (normal Pi OS package updates are appropriate; reboot after kernel/firmware updates).
- Do not edit files inside `/opt/helperdisplay/.venv`; rerun the installer instead.
- Do not delete `config.json.bak` or `state.json` casually; they are the rollback/last-good data path.
- The app does not maintain a database or custom log rotation.

## Power and network behaviour

- The Pi runs continuously from the agreed 5 V / 2.5 A wall USB supply. No battery/UPS management is included.
- Boot is unattended: both units are enabled at boot, and the app waits up to about 20 seconds for NTP before painting the waiting-for-time frame.
- The web UI is reachable as soon as the server listens and Wi-Fi has an address. The footer URL is re-evaluated on render.
- Use a router DHCP reservation for the Pi MAC if the footer URL must stay stable. Do not enable port forwarding or expose the UI to the internet.
- If Wi-Fi is down, the footer shows `Wi-Fi not connected`; cached weather may remain visible within its freshness window; train data is hidden once older than 3 minutes.
- The optional mDNS alias (`helperdisplay.local`) is not required; the raw IP URL is the primary address.

## Expected freshness rules

| Content | Behaviour |
| --- | --- |
| Clock/date | Minute-aligned `Europe/London`; before NTP sync, `--:--` and `Waiting for network time` |
| Trains | Polled about every 60 seconds; shown only while up to 3 minutes old; otherwise `Live train data unavailable · last updated HH:MM` |
| Weather | Default 30-minute refresh; last-good data up to 3 hours with an update time; then unavailable |
| Postcode lookup | Cached in `state.json`; a failed lookup with no cache shows `Location unresolved` for that weather block only |
| Rota/uniform | Today's `Europe/London` weekday; changes apply after a save or next tick; midnight rollover repaints |
| Config | Watched every ~2 seconds; invalid edits are reported without replacing the working config |

## Daily checks

- Look at the display: correct time/date, weather for both locations, expected train rows, today's uniform/activities.
- Check the web status page occasionally for errors or a missing key.
- After a power cut or reboot, confirm the dashboard returned and the clock is synced.
- Keep a recent config backup before editing rota/station/weather settings.

For failures, use [TROUBLESHOOTING.md](TROUBLESHOOTING.md). For final acceptance evidence, use [ACCEPTANCE.md](ACCEPTANCE.md).
