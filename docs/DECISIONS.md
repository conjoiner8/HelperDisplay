# HelperDisplay — Decision Log (Approved)

**Status:** Approved · **Version:** 1.0 · **Date:** 25 December 2026

The owner approved the plan and technical architecture as v1.0 on 25 December 2026, including all confirmations below. Phase 0 is complete. **Phase 1 (foundation) is implemented and awaiting owner review;** Phases 2–6 begin only when the owner gives the instruction.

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

## 4. Approval record and next steps

- **Approved:** Plan v1.0, Architecture v1.0 and this Decision Log v1.0, by the owner on 25 December 2026.
- **Phase 0:** complete. There are no open design questions.
- **Phase 1 status:** implemented after the owner's instruction; awaiting owner review. See [README.md](../README.md) for what was delivered and how to run the simulator and tests.
- **Phase 1 scope:** repository skeleton, config schema and store (including direct file-edit detection), simulator mode and test harness.
- **Next step:** owner review of Phase 1, then instruction to begin Phase 2 (postcode, weather and train data adapters).
- **Owner action in parallel:** register for Rail Data Marketplace (free account; subscribe to the *Live Departure Board* product). The Consumer key will be installed on the Pi during setup; do not commit it to this repository or send it in chat.
