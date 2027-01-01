# HelperDisplay — Installation and First Boot

This is the on-device setup guide for the V1 appliance. For service operations see [OPERATIONS.md](OPERATIONS.md); for failures see [TROUBLESHOOTING.md](TROUBLESHOOTING.md).

## 1. Hardware

| Item | Requirement |
| --- | --- |
| Computer | Raspberry Pi Zero 2 W with the 40-pin header fitted |
| Display | Waveshare 5.83" monochrome e-Paper HAT **V2, 648 × 480** with partial-refresh support |
| Storage/OS | Current stable Raspberry Pi OS Lite **64-bit** on a suitable microSD card |
| Power | Good-quality 5 V / 2.5 A micro-USB wall supply (continuous power for V1 acceptance) |
| Shutdown button | Momentary, normally-open push button |
| Network | 2.4 GHz Wi-Fi with good kitchen coverage; a router DHCP reservation is recommended |
| Optional | Case/stand and a stacking header or soldering point for the GPIO 5 button wiring |

### Button wiring

Wire the momentary button between **GPIO 5** (BCM numbering; physical pin **29**) and **GND** (for example physical pin 30, 34 or 39).

- The button is active-low: the daemon enables the Pi's internal pull-up.
- Do **not** connect the button to 3.3 V or 5 V.
- Do not enable the kernel `gpio-shutdown` overlay or any other service that claims GPIO 5; `helperdisplay-shutdown.service` owns the button.
- Verify GPIO 5 is physically accessible with the HAT fitted. Use a stacking header or solder to the appropriate pad if necessary.

The display HAT mounts on the 40-pin header. Confirm the physical board label/model before powering up; the software targets the V2 648 × 480 panel.

## 2. Prepare Raspberry Pi OS

1. Flash Raspberry Pi OS Lite (64-bit) and complete the standard first-boot setup (user, Wi-Fi, locale). Use `sudo raspi-config` or the Imager settings to set:
   - time zone: **Europe/London**
   - Wi-Fi country and network
   - a stable hostname (optional; the raw LAN IP URL is primary)
2. Enable SPI:
   - `sudo raspi-config` → **Interface Options** → **SPI** → enable, **or**
   - add `dtparam=spi=on` to `/boot/firmware/config.txt` (older images: `/boot/config.txt`).
3. Reboot so `/dev/spidev0.0` appears:
   ```bash
   sudo reboot
   ls -l /dev/spidev0.0
   ```
4. Optional but recommended: add a DHCP reservation for the Pi's Wi-Fi MAC so the footer URL stays stable.
5. Copy or clone this repository onto the Pi. The installer needs the repository directory containing `deploy/install.sh`.

## 3. Install

Run as root from the repository directory:

```bash
sudo bash deploy/install.sh
```

Useful installer options:

| Option | Effect |
| --- | --- |
| `--dry-run` | Print actions without changing the system (useful for a pre-flight check) |
| `--no-start` | Install and enable units but do not start/restart them |
| `--skip-apt` | Skip OS package installation if you manage packages yourself |
| `--skip-hardware-checks` | Skip the Raspberry Pi OS/SPI checks (only when you know the environment is correct) |

The installer is idempotent and performs these steps:

1. Checks Raspberry Pi OS/Debian and SPI (`/dev/spidev0.0` or `dtparam=spi=on`).
2. Installs `python3`, `python3-venv`, `python3-pip`, `python3-dev`, `build-essential`, `swig`, and `liblgpio1`/`liblgpio-dev` when available. If the image provides only the versioned lgpio runtime library, it creates the unversioned `liblgpio.so` linker symlink needed by `pip`.
3. Creates the `spi`/`gpio` groups if missing and an unprivileged system user `helperdisplay` in those groups.
4. Copies the application to `/opt/helperdisplay` and installs it into `/opt/helperdisplay/.venv` with the `[hardware]` extras (`spidev`, `gpiozero`, `lgpio`).
5. Creates `/var/lib/helperdisplay` and installs the bundled default `config.json` only if one does not already exist. Existing config/state are preserved.
6. Creates an empty root-owned `/etc/helperdisplay/secrets.env` template (mode `0640`, root:`helperdisplay`) for the Rail Data Marketplace key.
7. Installs both systemd units, reloads systemd, enables them at boot, and starts/restarts them unless `--no-start` was used.

The installer prints the paths and next steps when it finishes.

### If the installer stops during the Python dependency build

The current installer includes the lgpio build prerequisites (`swig` and the lgpio development/runtime library handling). If an older/partial run fails, fix the build dependency, then rerun the installer; it reuses the existing venv and data directories:

```bash
sudo apt-get update
sudo apt-get install -y swig liblgpio-dev || true
# If only liblgpio.so.1 exists (some Trixie images):
lib=$(ldconfig -p | awk '/liblgpio\.so\.1/ {print $NF; exit}')
[ -n "$lib" ] && sudo ln -sf "$lib" "$(dirname "$lib")/liblgpio.so" && sudo ldconfig
sudo bash deploy/install.sh
```

See [TROUBLESHOOTING.md](TROUBLESHOOTING.md#lgpio-build-or-startup-failures) for details.

## 4. First boot and services

Check both units:

```bash
sudo systemctl status helperdisplay.service helperdisplay-shutdown.service --no-pager
sudo journalctl -u helperdisplay.service -b -n 80 --no-pager
sudo journalctl -u helperdisplay-shutdown.service -b -n 40 --no-pager
```

Expected state: both services are `active (running)`. The display paints a full-refresh boot frame; if NTP has not synchronised yet, it shows `--:--` / `Waiting for network time` and updates after sync. If the train key is not installed, trains show `not configured` and the web status page explains why.

Open the web UI from a phone or computer on the same LAN:

```text
http://<Pi-LAN-IP>:8080/
```

The address is also shown in the display footer and on the status page. If the UI is unreachable, use [TROUBLESHOOTING.md](TROUBLESHOOTING.md#web-ui-unreachable).

## 5. Initial configuration

Use the web UI for normal configuration:

- **Children & rota:** child names, weekly uniform/pack notes and before/after-school activities.
- **Stations & hubs:** station labels, enabled state, order, and departures. Each station may request 1–4 lines, but enabled stations together may request at most **4 departure lines total**. Defaults are Wallington and Carshalton, two each.
- **Weather:** labels, postcode or manual coordinates for Home and Central London; use **Look up** to resolve a postcode. The public repository ships `SM6 XXX` as a redacted placeholder for the home postcode; replace it with your real home postcode (or use manual coordinates) during setup. Kensington High Street (`W8 5SE`) and London Bridge (`SE1 9SP`) are one-click alternatives.
- **Display settings:** full e-ink refresh interval (5–60 minutes) and weather refresh interval (5–180 minutes).
- **Backup:** download a config backup after initial setup and before significant changes.

Save through the UI; valid saves are written atomically and trigger a full display refresh. Direct edits to `/var/lib/helperdisplay/config.json` are also watched and validated. An invalid direct edit is left on disk but never replaces the working config.

## 6. Install the Rail Data Marketplace key

When the key is available, put it in the root-owned environment file on the Pi:

```bash
sudoedit /etc/helperdisplay/secrets.env
# Add one line, replacing the value with the key supplied by the RDM administrator:
HELPERDISPLAY_RDM_CONSUMER_KEY=your-key-value
sudo chown root:helperdisplay /etc/helperdisplay/secrets.env
sudo chmod 0640 /etc/helperdisplay/secrets.env
sudo systemctl restart helperdisplay.service
```

Do **not** put the key in `config.json`, a backup, the repository, chat or logs. The web UI only shows whether the key is configured. After restarting, confirm live WLT/CSH boards and the status page; see [OPERATIONS.md](OPERATIONS.md#rotate-the-rail-data-marketplace-key).

## 7. Panel smoke test

The panel smoke test owns SPI/GPIO, so stop the running display service first:

```bash
sudo systemctl stop helperdisplay.service

sudo -u helperdisplay /opt/helperdisplay/.venv/bin/python -m helperdisplay \
  --hardware --panel-smoke --log-level INFO

sudo systemctl start helperdisplay.service
```

The sequence exercises boot full refresh, minute partial refreshes, a config full refresh and the shutdown frame, logging measured durations. Record the panel label/resolution, full/partial timings, readability at kitchen distance, ghosting and the safe-to-power-off frame for [ACCEPTANCE.md](ACCEPTANCE.md).

## 8. Boot, shutdown and power

- **Cold boot:** apply the 5 V wall supply. systemd starts both units without a login; the first frame is a full refresh.
- **Normal shutdown:** hold the GPIO 5 button for **3 seconds**. A short press is ignored. When the display shows the safe-to-power-off screen, wait until board activity stops, then remove USB power. Power is never cut automatically.
- **Power loss:** if power is removed without a clean shutdown, the next boot paints fresh content over the previous e-ink image. There is no battery-backed clock; the app shows the waiting-for-time state until NTP syncs.
- No UPS, soft-latch, battery monitor or automatic power cut is part of V1.

## 9. Updating the application

The installer is also the update path. Copy the new repository version to the Pi and run:

```bash
sudo bash deploy/install.sh
```

It preserves `/var/lib/helperdisplay/config.json`, `state.json`, `.bak`, and `/etc/helperdisplay/secrets.env`, replaces the application code and venv package, installs the units again, and restarts both services. After an update, verify the services and view the status page; see [ACCEPTANCE.md](ACCEPTANCE.md) for regression checks after layout/display changes.

## 10. Acceptance

Use [ACCEPTANCE.md](ACCEPTANCE.md) for the full walkthrough. At minimum, verify unattended start, LAN URL from a phone/laptop, web edits, backup/restore, the shutdown button, current weather, station boards (when the key is installed), and the 72-hour soak record.
