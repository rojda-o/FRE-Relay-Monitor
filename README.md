# FRE Relay Monitor

Records **when the radio ripple-control receiver (FRE) actually switches its
relays**, with UTC timestamps, so relay actions can be matched against the
telegrams decoded by the SDR platform
([`FRE-Detection-Mitigation`](https://github.com/tarikbilla/FRE-Detection-Mitigation)).

Part of Ripple-Control-Paper (RRCR, CYSECDIGITAL-Lab, THM). This is the
**ground-truth channel**: the SDR tells us what was broadcast, this tells us what
the receiver did about it. Receive-only, nothing is ever sent to the FRE.

```
FRE K1..K4 relay contacts
   │  dry contacts, 3.3 V logic only
   ▼
ESP32-S3  (esp32/click_logger_multi)   detects every relay change, heartbeat every 60 s
   │  USB serial, 115200 baud
   ▼
Raspberry Pi   stamps each line with the Pi's NTP-synced UTC clock
   │           (see "How capture runs on the Pi today" below)
   ▼
~/FRE-Relay-Data/relays_YYYY-MM-DD.jsonl + .csv  ──────►  MongoDB Atlas
                                                      fre_dataset_v3.relay_events
```

The SDR platform and the relay capture run on the **same Pi**, so both datasets
use the same clock and can be joined on `ts_utc`.

## How capture runs on the Pi today

On the Raspberry Pi, relay capture is handled by the **platform**
(`FRE-Detection-Mitigation`, module `src/fre_platform/relay/monitor.py`), which
was **integrated from this repo's `logger/relay_logger.py`** and keeps the ESP
wire protocol and the daily-file format identical. The platform owns the ESP
serial port, writes `~/FRE-Relay-Data/`, and uploads the `relay_events`
collection to Atlas (`fre_dataset_v3`).

This repository therefore has two jobs:

1. **Firmware source of truth** — `esp32/` is the code flashed to the device.
2. **Standalone logger** — `logger/` runs on its own (a second station, or fully
   offline) when the platform is not running. A serial port has one owner, so run
   the standalone logger only when the platform is not reading the ESP.

## The receiver and its relays

Device: Langmatz LK2-E5-0455, 129.1 kHz (DCF49), sold as Syna EK 393.
From the Syna sheet *"Installations- und Funktionsbeschreibung
Funkrundsteuerempfänger"* (Stand 18. Mai 2012, p. 2):

| Relay | Meaning | Active position | Screws (a / c / b) |
|---|---|---|---|
| K1 | 100 % feed-in allowed | `a` | 3 / 4 / 5 |
| K2 | max. 60 % | `a` | 6 / 7 / 8 |
| K3 | max. 30 % | `a` | 9 / 10 / 11 |
| K4 | 0 % (no feed-in) | `a` | 12 / 13 / 14 |
| K5, K6 | not used | – | 15–20 |

- Contacts are potential-free changeover contacts (250 V / 25 A rated).
- The sheet says only one relay is energized at a time. During switchover
  (up to 100 ms) both or no contacts may be closed for a moment.

**What position `a` vs `b` means** (Syna manual + grid-operator FRE docs, and
**confirmed on our own unit**, 26–27 Nov 2026):

- **`b` = OFF / rest / de-energized.** Confirmed directly: when the unit arrived
  unpowered, all four relays sat at `b`.
- **`a` = ON / active / "this level is being requested".** Once powered and
  synced, the receiver drives the commanded relay to `a`.

Read the power level from **all four relays together** (like the speed buttons on
a fan — only one is "on" at a time):

| Relay at `a` | Power level |
|---|---|
| K1 | 100 % |
| K2 | 60 % |
| K3 | 30 % |
| K4 | 0 % |

So one relay alone doesn't tell you the level: e.g. **K1 going `a`→`b`** means
"100 % handed off" — look at which other relay went to `a` at the same moment to
know the new level.

The relay→level mapping above (K1=100 … K4=0) was **verified on our unit** on 26–27 Nov 2026. One caveat remains: the
single-relay `level_pct` is ambiguous whenever **more than one relay reads `a` at
the same moment** — during a switchover, or when an "EIN" command latches a relay
on — so always read the level from the full `K1..K4` snapshot, not from one event.

- Screws **1 and 2 are L and N (230 V mains). Never touch them.**
- Status LED: synchronised = on 10 s / off 1 s; no sync = on 1 s / off 1 s (p. 3).

## Wiring

| FRE screw | Connect to |
|---|---|
| 4, 7, 10, 13 (all `c`) | GND rail (ESP32 GND) |
| 3 (K1 `a`) | ESP32 GPIO 4 |
| 6 (K2 `a`) | ESP32 GPIO 5 |
| 9 (K3 `a`) | ESP32 GPIO 6 |
| 12 (K4 `a`) | ESP32 GPIO 7 |
| 5, 8, 11, 14 (`b`) | not connected |

No resistors needed: the ESP32's internal pull-ups are used.
Reading: **LOW = contact at `a`**, **HIGH = at `b`**.
A logic analyzer can be tapped on the same GPIO lines for detailed timing.

> **Safety:** the signal screws sit right next to the 230 V screws. For permanent
> use, use ferrules or solid-core wire (not bare jumper ends), route the wires
> through the cable entry, and keep the cover on.

## Setup on the Raspberry Pi (standalone logger)

Use this when running the logger on its own — i.e. when the platform is **not**
capturing the relays on this Pi.

1. Flash `esp32/click_logger_multi/click_logger_multi.ino` to the ESP32-S3
   (Arduino IDE, board "ESP32S3 Dev Module"). The serial monitor at 115200 baud
   should show `BOOT,...,v2`, then a `STATE,...` line every minute.
2. Plug the ESP32 into the Pi and find its stable port name:
   ```
   ls /dev/serial/by-id/
   ```
3. Install and start the service (creates the data folder and the Python
   environment, installs requirements, sets up systemd):
   ```
   cd ~/Desktop/FRE-Relay-Monitor
   bash deploy/install.sh /dev/serial/by-id/<the-esp-port>
   ```
4. Check:
   ```
   systemctl status fre-relay-logger      # should be "active (running)"
   journalctl -u fre-relay-logger -f      # live view of events
   timedatectl                            # "System clock synchronized: yes"
   ```

> Only install this service when the platform is **not** running its relay
> capture on this Pi — one process can own the ESP serial port at a time.

Day-to-day commands:

| Task | Command |
|---|---|
| Stop / start | `sudo systemctl stop fre-relay-logger` / `start` |
| Today's events | `grep event ~/FRE-Relay-Data/relays_$(date -u +%F).csv` |
| Is it still recording? | `tail -3 ~/FRE-Relay-Data/relays_$(date -u +%F).csv` |
| After editing the code | `sudo systemctl restart fre-relay-logger` |
| ESP port changed | run `deploy/install.sh` again with the new port |

### Where things live, and updating the code

The data and the Python environment live **outside** the code folder:

| What | Where |
|---|---|
| Code (this folder) | `~/Desktop/FRE-Relay-Monitor/` |
| Data | `~/FRE-Relay-Data/` |
| Python environment | `~/.venvs/fre-relay-monitor/` |

(These `~/Desktop/...` and `~/...` paths are how it was set up on our Pi — adjust
for a different machine.)

So the code folder can be replaced, re-copied or deleted without losing data.
To update: put the new code folder in place (copy, scp or unzip, any way), then
run `bash deploy/install.sh <port>` again. It only updates and restarts; data
and environment are kept. Never delete `~/FRE-Relay-Data/`.

Should a data file get deleted while the logger runs anyway, it notices within
5 s, starts a new file and writes a `file_reopened` record.

To run by hand instead (e.g. for testing), stop the service first:
`~/.venvs/fre-relay-monitor/bin/python logger/relay_logger.py --port /dev/serial/by-id/<port>`

## Data format

One file per UTC day, in two formats with the same content:

- `~/FRE-Relay-Data/relays_YYYY-MM-DD.jsonl`: one JSON document per line (for MongoDB)
- `~/FRE-Relay-Data/relays_YYYY-MM-DD.csv`: same records as a table (for Excel/pandas)

| Field | Meaning |
|---|---|
| `ts_utc` | Pi's UTC time when the line arrived (ms precision). Use this for joins. |
| `host` | Pi hostname |
| `schema_version` | record layout version (currently 1) |
| `clock_synced` | was the Pi's clock NTP-synced at that moment (`true`/`false`/empty) |
| `type` | see below |
| `esp_ms` | the ESP32's own stopwatch: milliseconds since the ESP booted (resets to 0 on reboot). **Not** wall-clock time — use `ts_utc` for that. Its *difference* between two events gives the switchover time to 1 ms (unaffected by USB delay). E.g. `90060` then `90123` = 63 ms apart. |
| `fw` | ESP firmware version (on `boot` records) |
| `relay`, `position`, `level_pct` | for `event`: e.g. `K3`, `a`, `30`. `level_pct` is the relay's nominal step from the Syna sheet — a **derived label**, not a measurement and not a claim about the plant's actual output. The measured truth is `relay` + `position`. |
| `K1`..`K4` | for `state`: position of every relay (`a`/`b`) |
| `detail` | text for logger records (port, error message, gap length) |
| `raw` | the exact line the ESP sent |

Record types:

| `type` | Written when |
|---|---|
| `event` | a relay changed position (after 20 ms debounce) |
| `state` | heartbeat every 60 s with all four positions (proves the monitor was alive) |
| `boot` | ESP32 (re)started |
| `logger_start` | logger process started |
| `serial_connected` / `serial_lost` / `serial_unavailable` | USB connection to the ESP came / went / can't be opened |
| `gap` / `data_resumed` | no line from the ESP for > 180 s / lines arrive again |
| `disk_low` | less than 500 MB free |
| `file_reopened` | the data file was deleted or moved while open; a new one was started |
| `other` | unreadable line (ESP boot/ROM noise), kept in `raw` |

> **Note on `other` records:** the ESP's power-on prints (`ESP-ROM:…`,
> `SPIWP:0xee`, `mode:DIO`) are parsed as `type:"other"` and **kept in the daily
> files** so gaps stay explainable — but they are **not relay measurements** and
> should not reach `relay_events`. Both the uploader here and the platform skip
> `"other"` on upload, so the ESP boot noise never enters the dataset.

**Reading switchover timing:** a real command shows up as two `event` records,
for example `K1 → b` then `K3 → a`. Use the `esp_ms` difference (1 ms resolution,
unaffected by USB delay) for the switchover duration. Very short states (< 20 ms)
are hidden by the debounce.

**Live console view:** `journalctl -u fre-relay-logger -f` prints events in a
readable form (the saved files keep the raw machine format):

```
13:05:48.447 UTC  K1 (100%)  ->  b (rest/off)
13:05:48.697 UTC  K2 (60%)   ->  a (active/on)   (+63 ms since last)
```

It shows the UTC time, the relay with its power level, the position with its
meaning, and — when two switches land close together (a switchover) — the gap
between them.

**Storage:** about 0.5 MB/day for both formats together (dominated by the
heartbeat), about 175 MB/year. Not a concern on the Pi's SD card.

## MongoDB

On the Pi, the **platform uploads the relay events** (into `fre_dataset_v3`,
collection `relay_events`), so you normally don't run the uploader there.
`logger/upload_to_mongo.py` is the **standalone / offline back-fill** path (a
second station, or re-uploading old daily files), and a reference for the
conventions:

- **Same settings as the platform**, read the same way: `$FRE_ENV_FILE`, else
  `/etc/fre-platform/fre.env`, else `~/Desktop/FRE-Detection-Mitigation/.env`;
  environment variables win. Credentials as `FRE_MONGODB_URI`, or
  `FRE_MONGODB_USERNAME` + `_PASSWORD` + `_HOST`. Database from `FRE_MONGODB_DB`
  (defaults to `fre_dataset_v3`).
- **Same document conventions**: every document carries `schema_version`,
  `dataset_version`, `experiment_id`, `station_id`, `ts` (UTC date) and `source`
  (`relay-monitor`). Relay events join the telegram collection on `ts` /
  `station_id`.
- **Own collection only**: writes to **`relay_events`**; the platform's other
  collections are never touched.
- **Idempotent writes** (upsert by deterministic `_id` with `$setOnInsert`):
  re-running never duplicates.
- **Skips `type:"other"`**: boot/ROM noise stays in the files, not the database.
- **Quota**: only one heartbeat per hour is uploaded (all events, boots and
  logger records always), about 4 MB per year.

```
cd ~/Desktop/FRE-Relay-Monitor
~/.venvs/fre-relay-monitor/bin/python logger/upload_to_mongo.py              # dry run: settings + what would go up
~/.venvs/fre-relay-monitor/bin/python logger/upload_to_mongo.py --ping       # test the Atlas login, writes nothing
~/.venvs/fre-relay-monitor/bin/python logger/upload_to_mongo.py --since 2026-11-18 --commit
```

The local files stay the source of truth.

> **Where the relay ground-truth for the paper lives:** the live data is in Atlas
> (`fre_dataset_v3.relay_events`). The dataset exports used for the paper — v1, v2
> and v3 (through 9 Dec 2026) — were downloaded and archived in the project's
> Hessenbox.

## Robustness

| Situation | What happens |
|---|---|
| ESP unplugged / USB glitch | `serial_lost` record; reconnects every 5 s; `serial_connected` when back |
| ESP resets | `boot` record; timestamps unaffected (Pi clock is used) |
| ESP connected but silent | `gap` record after 180 s |
| Logger crashes / Pi reboots | systemd restarts it (`Restart=always`, enabled at boot) |
| Power cut | every line is flushed immediately; at most a half line is lost |
| Data file / data folder deleted while running | noticed within 5 s; new file started, `file_reopened` record |
| Pi clock not synced yet after boot | `clock_synced=false` on those records, so they can be filtered |
| Write error / disk nearly full | retries; `disk_low` record below 500 MB |
| Code folder replaced or deleted | data and Python environment are outside it, nothing lost; re-run `install.sh` |
| Code changes later | bump `FW_VERSION` (ESP) or `SCHEMA_VERSION` (logger); old and new data stay distinguishable |

## Files

```
esp32/click_logger_multi/click_logger_multi.ino   ESP32-S3 firmware
logger/relay_logger.py                            Pi logger (serial -> daily JSONL/CSV)
logger/upload_to_mongo.py                         standalone Atlas upload (dry run by default)
deploy/install.sh                                 data folder + venv + systemd setup
deploy/fre-relay-logger.service                   systemd unit template
requirements.txt                                  pyserial, pymongo
```
