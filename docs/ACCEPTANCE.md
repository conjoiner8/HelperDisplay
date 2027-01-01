# HelperDisplay — V1 Acceptance and Soak Record

This checklist is the final Phase 6 acceptance walkthrough against [PLAN.md](PLAN.md) §9. It is also the record sheet for the 72-hour wall-power soak and for any accepted follow-up changes (for example the planned display readability/font updates).

**Current status (1 January 2027):** Phase 6 documentation prepared; **72-hour soak in progress**; display readability updates planned; final owner sign-off pending. The RDM key/live WLT/CSH board verification remains pending the key being available.

## Test environment

| Item | Record |
| --- | --- |
| Date/time started | |
| Pi model / serial | |
| Panel model and physical label | |
| OS image/version | |
| App version/commit | |
| Power supply | 5 V / 2.5 A wall USB |
| Network / Pi IP | |
| RDM key configured? | yes / no |
| Weather locations | Home: … / Central London: … |
| Enabled stations and departure counts | e.g. WLT 2 + CSH 2 (total 4) |

## Pre-acceptance checks

- [ ] `sudo bash deploy/install.sh` completed successfully.
- [ ] `helperdisplay.service` and `helperdisplay-shutdown.service` are both `active (running)`.
- [ ] `sudo journalctl -u helperdisplay.service -b -n 100 --no-pager` shows no repeating traceback.
- [ ] Web UI loads from a phone and a computer on the LAN.
- [ ] A config backup has been downloaded.
- [ ] User has confirmed `/etc/helperdisplay/secrets.env` is installed with mode `0640`, root:`helperdisplay`; key status is visible on the web page (key value is never displayed).
- [ ] No test/development configuration (`.helperdisplay-dev`) is being used on the appliance.

## V1 acceptance checklist

Record evidence (command output, screenshot, observation) and pass/fail in the last columns.

| # | Acceptance criterion | How to verify | Evidence | Result |
| --- | --- | --- | --- | --- |
| 1 | **Unattended start** after cold power-up on the wall supply, no login/manual action, even if internet is initially unavailable | Reboot with `sudo reboot`; then remove/restore USB power. Observe display and both units. | | |
| 2 | **Correct clock**: `Europe/London`, minute alignment, DST handling, no unverified time shown as current | Compare display time/date with a trusted clock; check web status clock state; cold boot before NTP shows `--:--`/waiting. | | |
| 3 | **Weather**: Home (SM6 XXX default) and Central London (London Bridge default or configured alternative) show temperature, condition, high/low and rain chance; refresh and stale markers work; location edits and manual coordinates work without code changes | Check both blocks and web status; edit a label/postcode or switch to manual coordinates; confirm update and freshness labels. | | |
| 4 | **Trains**: enabled WLT/CSH stations show configured departures to central hubs; total departure lines ≤4; one station can show 4 when the other is disabled; delays/cancellations/TBC platforms handled; through trains labelled; 3-minute freshness hides stale data; station failures isolated | Configure 2+2, 3+1, and 4+disabled; observe live boards (requires RDM key); check status and stale/unavailable messaging. | | |
| 5 | **Children's rota and uniform**: today's uniform/pack note and before/after activities for both children; dashes for empty fields; correct midnight rollover; web/direct edits appear | Edit today's fields in the web UI and via config file; preview/save; check display; verify dash rendering for empty fields. | | |
| 6 | **Web UI**: reachable from phone and computer; postcode lookup, rota/uniform editing, station/hub settings and previews work; backup/restore works; no API key exposed; no login required | Exercise all pages; download backup; restore a changed copy; search page/source/API responses/backups for the key value (must be absent). | | |
| 7 | **E-ink quality**: minute updates are partial; periodic full refresh controls ghosting; refreshes never overlap | Observe multiple minute changes; check status refresh counts/actions and journal; inspect ghosting after full refresh; tune interval if needed. | | |
| 8 | **Clean shutdown**: 3-second hold shows safe-to-power-off frame and halts; short press does nothing; power interruption after safe screen boots cleanly | Test short press; test 3 s hold; wait for safe screen/halt; power-cycle and confirm boot. | | |
| 9 | **Power**: continuous operation from the agreed wall USB supply for the soak period; no soft-latch/UPS/battery management | Run the 72-hour soak; record interruptions and supply details. | | |
| 10 | **Reliability**: 72 hours continuous, no manual restarts, no unhandled exceptions, stable memory, no missed minute updates | Use the soak record below; review journal and memory samples. | | |
| 11 | **Documentation**: someone else can set up, find/edit the UI, change rota/uniform and weather locations, back up/restore, rotate the key and recover from common failures | Follow [INSTALL.md](INSTALL.md), [OPERATIONS.md](OPERATIONS.md), [TROUBLESHOOTING.md](TROUBLESHOOTING.md) without developer assistance; record gaps. | | |
| 12 | **Display readability**: agreed font size/bold changes render legibly at kitchen distance, preview matches panel, no overflow/truncation | After the planned GUI updates, rerun golden/layout tests, inspect web preview and panel at normal viewing distance, and check all content limits. | | |

## 72-hour soak record

Run at real cadence on the wall supply, without manual restarts. Record at least every 12 hours and whenever anything unusual happens.

| Item | Record |
| --- | --- |
| Soak start (date/time, timezone) | |
| Soak end (target +72 h) | |
| Power supply/lead | |
| Ambient/kitchen conditions | |
| Config revision at start | |
| Key configured during soak? | |
| Final uptime / reboot count | |

### Periodic observations

| Elapsed | Time | Service active? | Memory (`MemoryCurrent`) | Missed minute updates? | Ghosting/readability | Errors in journal | Notes |
| --- | --- | --- | --- | --- | --- | --- | --- |
| 0 h | | | | | | | |
| 12 h | | | | | | | |
| 24 h | | | | | | | |
| 36 h | | | | | | | |
| 48 h | | | | | | | |
| 60 h | | | | | | | |
| 72 h | | | | | | | |

### Commands for soak evidence

```bash
# Service health/restarts and memory
systemctl is-active helperdisplay.service helperdisplay-shutdown.service
systemctl show -p ActiveEnterTimestamp -p NRestarts -p MemoryCurrent helperdisplay.service
uptime
free -h

# Errors/warnings and refresh activity
journalctl -u helperdisplay.service --since "12 hours ago" -p warning --no-pager
journalctl -u helperdisplay.service --since "12 hours ago" --no-pager | tail -n 100

# Panel/CPU temperature if available
vcgencmd measure_temp 2>/dev/null || true

# Config/state presence
ls -l /var/lib/helperdisplay/
```

### Soak completion criteria

- [ ] Both services remained active for 72 hours (or any restart is explained and accepted).
- [ ] No unhandled exceptions or repeating traceback in the journal.
- [ ] Memory use stayed stable (no sustained growth).
- [ ] Minute updates were not missed; refresh operations did not overlap.
- [ ] Partial updates and periodic full refreshes produced acceptable ghosting/readability.
- [ ] No manual intervention was required beyond the planned acceptance tests.
- [ ] Weather/train freshness/unavailable messages behaved correctly during any upstream/network outage.
- [ ] The web UI and backup/restore remained usable at the end of the soak.

If any item fails, record the symptom, timestamp, journal excerpt and corrective action (including the app/config commit) before restarting the soak clock.

## Owner sign-off

| Role | Name | Date | Result / notes |
| --- | --- | --- | --- |
| Owner / acceptance | | | Pass / conditional / fail |
| Builder / handover | | | |

**Known open items at preparation time:**

- [ ] Rail Data Marketplace Consumer key installed and live WLT/CSH boards verified.
- [ ] Display readability/font updates applied and re-verified against preview/golden tests and the panel.
- [ ] 72-hour soak completed and recorded above.
- [ ] Any conditional acceptance items closed.
- [ ] Optional power-bank test (only if an always-on/low-current bank is available; not required for V1).

When all applicable items pass, update the project status in [README.md](../README.md), [PLAN.md](PLAN.md) and [DECISIONS.md](DECISIONS.md) and record the final acceptance date.
