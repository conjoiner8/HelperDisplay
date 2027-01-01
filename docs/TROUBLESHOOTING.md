# HelperDisplay — Troubleshooting

Start with the service logs; they normally name the failing component:

```bash
sudo systemctl status helperdisplay.service helperdisplay-shutdown.service --no-pager
sudo journalctl -u helperdisplay.service -b -n 120 --no-pager
sudo journalctl -u helperdisplay-shutdown.service -b -n 60 --no-pager
```

Also use the web status page at `http://<Pi-LAN-IP>:8080/` for recent errors, config validation issues, postcode resolution and data freshness.

## Service fails or restarts constantly

`systemctl status` showing `activating (auto-restart)` or repeated `Scheduled restart job` means the process exits before staying up. The journal traceback is the source of truth. Common cases are covered below.

Useful checks:

```bash
systemctl cat helperdisplay.service
systemctl show -p User -p Group -p WorkingDirectory -p ExecStart helperdisplay.service
sudo -u helperdisplay /opt/helperdisplay/.venv/bin/python -c "import helperdisplay; print(helperdisplay.__file__)"
```

If the service was copied from an older checkout, rerun the installer so the current unit files are installed and loaded:

```bash
sudo bash deploy/install.sh
sudo systemctl status helperdisplay.service --no-pager
```

## lgpio build or startup failures

### Build failure: `swig` missing

Symptom during installation: `error: command 'swig' failed: No such file or directory`.

```bash
sudo apt-get update
sudo apt-get install -y swig
sudo bash deploy/install.sh
```

### Build failure: `cannot find -llgpio`

Symptom during `pip install`: `ld: cannot find -llgpio`. The Python package links against the lgpio C library and needs the unversioned `liblgpio.so` linker name. Some Raspberry Pi OS Trixie images ship only `liblgpio.so.1`.

The current installer installs `liblgpio1`/`liblgpio-dev` when available and otherwise creates the linker symlink. To apply it manually:

```bash
sudo apt-get update
sudo apt-get install -y swig liblgpio-dev || true

# If ldconfig knows only the versioned library:
lib=$(ldconfig -p | awk '/liblgpio\.so\.1/ {print $NF; exit}')
if [ -n "$lib" ] && [ ! -e "$(dirname "$lib")/liblgpio.so" ]; then
  sudo ln -sf "$lib" "$(dirname "$lib")/liblgpio.so"
  sudo ldconfig
fi

sudo bash deploy/install.sh
```

### Startup failure: `.lgd-nfy` / read-only filesystem / pin factory fallback

Symptoms in the journal may include:

```text
xCreatePipe: Can't set permissions ... for /opt/helperdisplay/.lgd-nfy..., Read-only file system
PinFactoryFallback: Falling back from lgpio: ... '.lgd-nfy-3'
PinFactoryFallback: Falling back from rpigpio: No module named 'RPi'
OSError: [Errno 22] Invalid argument ... /sys/class/gpio/export
```

`lgpio` creates a notification pipe in its **current working directory**. The service must not use the read-only `/opt/helperdisplay` for that. The current units use:

```ini
RuntimeDirectory=helperdisplay
RuntimeDirectoryMode=0750
WorkingDirectory=/run/helperdisplay
Environment=GPIOZERO_PIN_FACTORY=lgpio
ReadWritePaths=/var/lib/helperdisplay /run/helperdisplay
```

The shutdown daemon similarly uses `/run/helperdisplay-shutdown`. Update to the current repository/unit files and restart:

```bash
sudo bash deploy/install.sh
sudo systemctl status helperdisplay.service helperdisplay-shutdown.service --no-pager
```

If you maintain the units manually, ensure the runtime directory exists, is writable by the service user, and that stale `.lgd-nfy*` files under `/opt/helperdisplay` are removed. `GPIOZERO_PIN_FACTORY=lgpio` prevents silent fallback to unavailable factories and makes failures clearer.

## SPI or GPIO permission errors

Check the devices and the service user's groups:

```bash
ls -l /dev/spidev0.0 /dev/gpiochip* 2>&1
groups helperdisplay
```

The `helperdisplay` user must be in `spi` and `gpio`. Group changes require a fresh service start or, reliably, a reboot. Max SPI:

- `/dev/spidev0.0` should exist and be group `spi` (mode typically 660).
- `/dev/gpiochip*` should be group `gpio`.
- Enable SPI with `sudo raspi-config` → Interface Options → SPI, then reboot.
- Do not run the panel smoke test while `helperdisplay.service` owns SPI; stop the service first.
- Check that no other process is using the panel/SPI bus.

## Web UI unreachable

On the Pi:

```bash
sudo systemctl status helperdisplay.service --no-pager
sudo ss -ltnp | grep ':8080' || true
curl -I http://127.0.0.1:8080/
hostname -I
```

Checks:

- Service active? If not, see the service/log sections here.
- Is the unit running with `--web`? `systemctl cat helperdisplay.service` shows `ExecStart`; the production unit includes `--web`.
- Port configured in `/var/lib/helperdisplay/config.json` (`web.port`, default 8080) or the unit. If another service uses 8080, stop it or change the port and restart.
- From another device, use the exact URL in the display footer/status page (`http://<LAN-IP>:8080/`). Ensure both devices are on the same network/VLAN and the router is not using client isolation.
- A DHCP reservation is recommended so the IP URL is stable.
- Check the Pi has a Wi-Fi address (`hostname -I`); if empty, reconnect Wi-Fi.
- The UI is LAN-only by design; do not port-forward it.

If `curl` works locally but not remotely, focus on Wi-Fi/VLAN/router/firewall configuration rather than the app.

## Trains show “not configured” or are unavailable

### Key not configured

The app deliberately starts without the key. Install it only on the device:

```bash
sudoedit /etc/helperdisplay/secrets.env
# HELPERDISPLAY_RDM_CONSUMER_KEY=<key from RDM administrator>
sudo chown root:helperdisplay /etc/helperdisplay/secrets.env
sudo chmod 0640 /etc/helperdisplay/secrets.env
sudo systemctl restart helperdisplay.service
```

Then check the status page: key configured, and station status becomes live after the next poll. Confirm the line is not commented out and has no surrounding quotes unless the key itself requires them. Never commit or paste the key into chat, config backups or logs.

### Live data unavailable or stale

- Trains are shown only while up to 3 minutes old. A longer outage intentionally replaces rows with `Live train data unavailable · last updated HH:MM`.
- Check network/DNS and the RDM subscription status; a 401/403 in the log means credentials/subscription, not a display problem.
- One station failing does not erase the other; check per-station status/errors on the web page.
- The data thread retries on its schedule; no manual restart is normally required. Restarting `helperdisplay.service` forces a boot refresh.
- `board_is_truncated`/calling-point warnings may require the service-details fallback noted in [ARCHITECTURE.md](ARCHITECTURE.md); capture the relevant log/status details if live boards look wrong.

## Weather shows “Location unresolved”, stale, or unavailable

- **Unresolved:** postcodes.io could not resolve the saved postcode and no cached coordinates exist. Check network/DNS, correct the postcode, or switch that location to manual latitude/longitude.
- **Lookup failure while editing:** the saved config is unchanged until you save; a failed lookup is shown in the weather editor. Manual coordinates are the fallback.
- **Stale weather:** weather may remain visible for up to 3 hours with an `Updated HH:MM` marker. After that the block says unavailable. Check Open-Meteo reachability and the status page error.
- **Changing location:** changing label/postcode/coordinates in the UI changes the weather without code changes; save and allow the next fetch/repaint. Changing from London Bridge to Kensington High Street is just a postcode/target edit.
- Postcodes are cached in `state.json`; weather refreshes never call the geocoder. Deleting state is not required for normal operation.

## Clock shows waiting for network time

This is expected before NTP synchronises, especially after a cold boot (the Pi Zero 2 W has no RTC). Check:

```bash
timedatectl status
systemctl status systemd-timesyncd --no-pager
ping -c 1 1.1.1.1
```

Ensure the Pi has internet/DNS and the time zone is `Europe/London`. If the clock never syncs, fix network/NTP; the display intentionally shows `--:--` rather than a possibly wrong time. Do not set the time manually as a permanent fix.

## Display blank, smudged, or showing old content

- Confirm the HAT is fully seated and the panel model is the V2 648 × 480 unit.
- Check the service is running and the panel is not busy; a BUSY timeout is logged and the coordinator performs a bounded reinitialise.
- Run the panel smoke sequence with the service stopped to measure full/partial refreshes and verify the safe shutdown frame (see [INSTALL.md](INSTALL.md#7-panel-smoke-test)).
- Ghosting is controlled by the full-refresh interval in Display settings (5–60 minutes). Lowering it reduces ghosting at the cost of more flicker; tune on the real panel.
- If the image is unreadable, note the affected zones/content and check the live preview in the web UI. Preview/renderer changes must keep the golden-image/layout tests passing; planned readability changes (larger/bolder text) need this re-check.
- A blank/partial image after power interruption is normally replaced by the next boot full refresh.

## Shutdown button does nothing or does not halt

Hardware/wiring:

- Momentary normally-open button between **GPIO 5** (physical pin 29) and **GND**; active-low with internal pull-up. No 3.3 V/5 V connection.
- Hold for the full **3 seconds**; a short press is intentionally ignored.
- The button is owned by `helperdisplay-shutdown.service`, not the kernel `gpio-shutdown` overlay. Do not enable a competing overlay/service.

Software checks:

```bash
sudo systemctl status helperdisplay-shutdown.service --no-pager
sudo journalctl -u helperdisplay-shutdown.service -b -n 80 --no-pager
```

You can test the detector without actually powering off by stopping the button service and running the daemon in dry-run mode:

```bash
sudo systemctl stop helperdisplay-shutdown.service
sudo /opt/helperdisplay/.venv/bin/python -m helperdisplay.shutdown_button \
  --pin 5 --hold 3 --debounce 0.05 --dry-run --log-level DEBUG
# Press/hold the button; Ctrl+C when done, then:
sudo systemctl start helperdisplay-shutdown.service
```

If `systemctl poweroff` fails, the daemon logs the failure once and does not retry in a loop; fix the systemd fault and long-press again. If the display app fails to paint the safe screen, it still exits within the timeout so shutdown is not blocked.

## Configuration rejected or display content not changing

- The web UI shows field-level validation errors and keeps the last good config. Correct the highlighted fields and save again.
- Direct edits: invalid JSON/schema is left untouched on disk but not applied. Check the web status page and `journalctl`; fix the file or restore `.bak`/a backup.
- Departure counts: each station supports 1–4, but **enabled stations together may request at most 4 departure lines**. Reduce a count or disable a station.
- Weather locations must use exactly one mode: postcode **or** latitude/longitude, not both.
- A save triggers a full refresh. Give the display a moment; check the status page's config revision and last refresh. If the service is not running, edits cannot be applied.
- If the web preview looks correct but the panel does not, suspect panel/SPI rather than config; see the display section.

## Useful recovery commands

```bash
# Service and boot state
systemctl is-enabled helperdisplay.service helperdisplay-shutdown.service
systemctl is-active helperdisplay.service helperdisplay-shutdown.service
uptime
free -h

# Config sanity
sudo python3 -m json.tool /var/lib/helperdisplay/config.json >/dev/null && echo "config JSON ok"

# Data/state presence (no secrets should be printed)
ls -l /var/lib/helperdisplay/
systemctl show -p MemoryCurrent -p ActiveEnterTimestamp helperdisplay.service

# Recent errors
journalctl -u helperdisplay.service --since "24 hours ago" -p warning --no-pager
```

When asking for help, provide the journal output around the traceback, `systemctl status` for both units, and the web status/error summary. Do not include `/etc/helperdisplay/secrets.env` or the key value.
