# rv-rover-logger

A strictly **read-only** 1-minute CSV logger and small HTTP JSON API for a
**Renogy Rover Boost** MPPT charge controller (e.g. `RCC10RVRB`) fitted with a
**Renogy BT-2** Bluetooth module, designed to run on a Raspberry Pi.

Every minute the logger connects to the BT-2 over Bluetooth LE, reads two blocks
of live telemetry registers (about 3 seconds connected), appends one timestamped
row to a CSV file, and disconnects straight away so the phone/tablet app can use
the BT-2. The HTTP API only reads that CSV file; it never touches Bluetooth.

## Strictly read-only design

- The only Modbus function code the logger can emit is **`0x03` (Read Holding
  Registers)**. There is no write path (`0x06` / `0x10`) anywhere in the code.
- Only two register blocks are whitelisted: `0x0100` (18 registers) and
  `0x0112` (18 registers), the dynamic telemetry blocks. Any other request is
  refused before it is sent (`req()` asserts against the whitelist).
- Responses are validated (device address, function code, byte count, length and
  Modbus CRC-16) before a row is written.
- The HTTP API accepts **GET** (and CORS `OPTIONS`) only; `POST`, `PUT`,
  `PATCH` and `DELETE` return `405`.
- The BT-2 accepts one Bluetooth connection at a time. If the Renogy app is
  connected, that minute is skipped and logged as `skip: ...`; the next minute
  tries again. Runs are wrapped in `flock` and `timeout` so they never overlap.

## Files

| File | Purpose |
|---|---|
| `rover_logger.py` | One read-only BLE pull; appends a row to the CSV. Run from cron every minute. |
| `rover_api.py` | Read-only HTTP JSON API serving the CSV (Python standard library only). |
| `ensure_rover_api.sh` | Starts `rover_api.py` if it is not running (for `@reboot` / periodic cron). |
| `config.env.example` | Template for your private, gitignored `config.env`. |
| `requirements.txt` | `bleak` (needed by the logger only). |
| `tests/test_rover.py` | `unittest` suite (no Bluetooth or third-party packages needed). |

## Configuration

Settings come from environment variables. If a `config.env` file exists next to
the scripts, it is loaded automatically; variables already set in the
environment take precedence.

```
cp config.env.example config.env
# edit config.env: set ROVER_BT2_MAC to your BT-2 module's Bluetooth address
```

| Variable | Used by | Default | Meaning |
|---|---|---|---|
| `ROVER_BT2_MAC` | logger | *(required)* | Bluetooth address of the BT-2 module, `AA:BB:CC:DD:EE:FF`. The logger exits with a clear message if it is unset. |
| `ROVER_TZ` | logger, API | `America/New_York` | Time zone for CSV timestamps, logs and staleness. |
| `ROVER_DATA_DIR` | logger, API | script directory | Directory for `rover-1min.csv` and `logger.log`. |
| `ROVER_CSV_PATH` | logger, API | `<ROVER_DATA_DIR>/rover-1min.csv` | Full path of the CSV. |
| `ROVER_API_HOST` | API | `0.0.0.0` | API bind address. |
| `ROVER_API_PORT` | API | `8582` | API port. |
| `ROVER_PYTHON` | `ensure_rover_api.sh` | `$HOME/bt2-venv/bin/python` if present, else `python3` | Interpreter used to start the API. |

Find your BT-2 address with `bluetoothctl scan on` (it advertises as
`BT-TH-XXXXXX`) or in the Renogy app.

## Raspberry Pi setup

```bash
sudo apt update
sudo apt install -y python3-venv bluez
git clone https://github.com/darryldefreese/rv-rover-logger.git ~/rv-rover-logger
cd ~/rv-rover-logger
python3 -m venv ~/bt2-venv
~/bt2-venv/bin/pip install -r requirements.txt

cp config.env.example config.env
nano config.env          # set ROVER_BT2_MAC

# Make sure Bluetooth is unblocked (persistently)
sudo rfkill unblock bluetooth
sudo hciconfig hci0 up    # or: bluetoothctl power on
rfkill list bluetooth

# One manual test pull
~/bt2-venv/bin/python rover_logger.py
tail -2 rover-1min.csv
```

The account running the logger needs permission to use Bluetooth (membership of
the `bluetooth` group, or run via a user that BlueZ allows).

### Cron

`crontab -e`:

```cron
* * * * *   /usr/bin/flock -n /tmp/rover-bt2-logger.lock /usr/bin/timeout 30 $HOME/bt2-venv/bin/python $HOME/rv-rover-logger/rover_logger.py >> $HOME/rv-rover-logger/logger.log 2>&1
@reboot     $HOME/rv-rover-logger/ensure_rover_api.sh
*/5 * * * * $HOME/rv-rover-logger/ensure_rover_api.sh
```

`logger.log` is trimmed automatically when it grows past 64 KB.

### Outside temperature

Schedule `weather_logger.py` every 10 minutes, 24/7:

```
7-59/10 * * * * /usr/bin/timeout 30 /usr/bin/python3 $HOME/rv-rover-logger/weather_logger.py >> $HOME/rv-rover-logger/weather_logger.log 2>&1
```

Each run fetches current weather from Open-Meteo for the last known GPS position
from the hourly Mercedes poll. Samples are appended to `weather-1hr.csv`; this
original file name is retained so earlier hourly readings stay on the Climate chart.

## CSV columns

`timestamp_et, battery_v, rover_soc_pct, charge_a, pv_v, pv_a, pv_w, state_code,
state_name, controller_temp_c, battery_temp_c, today_min_v, today_max_v,
today_max_a, today_max_w, today_ah, today_wh, faults_hex, connect_s`

(The `timestamp_et` column name is kept for compatibility; it holds local time
in `ROVER_TZ`.) Charging states: 0 Not Charging, 1 Activated, 2 MPPT,
3 Equalizing, 4 Boost, 5 Float, 6 Current Limiting. Temperatures use the
Renogy sign-bit encoding (bit 7 set = negative).

## HTTP API

Base URL: `http://<pi-host>:8582`. CORS is open (`Access-Control-Allow-Origin: *`)
and responses are `Cache-Control: no-store`.

| Endpoint | Description |
|---|---|
| `GET /health` | `{"ok": true}` |
| `GET /rover/latest` | Latest CSV row as JSON, plus `timestamp_iso`, `age_seconds` and `stale` (`true` when older than 5 minutes). `503` if there are no readings yet. |
| `GET /rover/history?hours=24` | Points from the last `hours` hours (1–168, default 24), evenly downsampled to at most 360 points. Each point: `t` (ISO timestamp), `pv_w`, `pv_v`, `battery_v`, `charge_a`, `state_code`, `today_wh`. |
| `GET /rover/csv` | Download the full CSV. |

Example `/rover/latest` response:

```json
{"ok":true,"timestamp_et":"2026-12-19 07:31:07","timestamp_iso":"2026-12-19T07:31:07-05:00","age_seconds":20,"stale":false,"battery_v":53.1,"rover_soc_pct":100,"charge_a":0.0,"pv_v":14.6,"pv_a":0.0,"pv_w":0,"state_code":2,"state_name":"MPPT","controller_temp_c":11,"battery_temp_c":25,"today_min_v":53.0,"today_max_v":53.1,"today_max_a":0.0,"today_max_w":0,"today_ah":0,"today_wh":0,"faults_hex":"00000000","connect_s":4.31}
```

```bash
curl http://localhost:8582/rover/latest
curl "http://localhost:8582/rover/history?hours=24"
```

The API has no authentication; keep it on your LAN / private network (for
example a VPN such as Tailscale) and do not expose port 8582 to the internet.

## RV Remote integration

[RV Remote](https://github.com/darryldefreese/rv-remote) has an optional
read-only **Solar / Rover** card that polls `/rover/latest` and
`/rover/history?hours=24` (for a 24-hour sparkline). Point it at this API by
setting `ROVER_API_URL` in RV Remote's gitignored `Config.local.xcconfig`, e.g.
`ROVER_API_URL = http://<pi-host>:8582`. The card is independent of the RV
controls: if the Pi or API is unreachable, the card simply shows the Pi as
offline and every other RV Remote function keeps working.

## Tests

```bash
python3 -m unittest discover -s tests -v
```

## Private files

`config.env`, `*.csv` and `*.log` are gitignored so device addresses and
logged data are never committed.

## Lithionics BMS logger (added 2026-12-20)

- `bms_logger.py`: strictly read-only 1-minute logger for the Lithionics NeverDie Li3 BMS
  (`Li3-081925004`, default MAC `6C:B2:FD:B6:B8:70`, override with `BMS_BLE_MAC`). It only
  connects, subscribes to passive notifications on `0xFFE1`, and parses the ASCII stream the
  BMS sends on its own. It never writes to the BMS. Output: `bms-1min.csv`; log: `bms_logger.log`.
- `bt_loggers.sh`: runs `rover_logger.py` and then `bms_logger.py` one after the other.
- Cron (both share the Bluetooth lock):
  `* * * * * /usr/bin/flock -n /tmp/rover-bt2-logger.lock /usr/bin/timeout 58 /home/robbie/bt2-read/bt_loggers.sh >> /home/robbie/bt2-read/logger.log 2>&1`
- API additions (GET only): `/bms/latest`, `/bms/csv`.
- `bms_probe_readonly.py`: one-off GATT discovery / reads / passive notification capture.

## Garmin EmpirBus power logger (added 2026-12-22)

- `garmin_logger.py`: strictly read-only 1-minute logger for the Garmin/EmpirBus controller
  (`ws://192.168.2.108:8888/ws`, override with `GARMIN_HOST` / `GARMIN_PORT`). It opens its own
  WebSocket next to Homebridge's connection, sends only subscribe (96/0, 96/1), the system request
  (49/1) and heartbeat acks (128/0), never a control frame (type 17), listens about 2 s, and closes.
  Standard library only (small built-in WebSocket client). Output: `garmin-1min.csv`; log: `garmin_logger.log`.
  It is LAN-only, so it runs from its own cron line without the Bluetooth lock
  (`/tmp/garmin-logger.lock` only prevents overlapping Garmin runs):
  `* * * * * /usr/bin/timeout 25 /usr/bin/python3 /home/robbie/bt2-read/garmin_logger.py >> /home/robbie/bt2-read/garmin_logger.log 2>&1`
- Shore power: ATS line voltage 251, current 253, frequency 161 (W = V x A), shore status 245, plus the
  charger's AC input 231/232/233. When shore is not connected the ATS channels are flagged unavailable
  and hold stale values, so shore V/A/W are logged as 0.
- Also logged: inverter AC output 234/235 (AC load W), charger DC output 205/206, house battery
  218/219/222/225 and DC load 224, engine RPM 104, and channels 105 "Charge Current" / 106 "Charge Voltage"
  (logged as reported; with the engine off they hold implausible constant values, so they are not
  treated as alternator power). The controller has no channel named alternator.
- API additions (GET only): `/garmin/latest`, `/garmin/csv`.

## Web dashboard (added 2026-12-22)

- `GET /` serves `dashboard.html`: a single-file, mobile-friendly dashboard (plain HTML/CSS/JS and
  Canvas, no external libraries or CDNs). It opens on **Solar & Events** (PV voltage with
  night/twilight/daylight shading for Lawrenceville, GA, the Rover mode strip, shore-on bands and
  Shore ON/OFF markers, an optional battery-voltage overlay and a battery/shore power strip, plus the
  detected power events list). Other tabs: **Battery & BMS**, **Shore & AC/DC**, **4-Panel Overview**,
  and **Raw Data** (Rover/BMS/Garmin tables, 50/100/250 rows, CSV download links). Time ranges:
  12h, 24h, 48h (default), 7d, All; Refresh and an Auto (60 s) toggle.
- `dashboard_data.py` builds `GET /api/dashboard?hours=12|24|48|168|all` (default 48): compact
  columnar JSON with timestamps as seconds from `t0`, sky bands, Rover mode and shore segments,
  detected events (shore connect/disconnect, Rover mode changes, PV drops to 0 V, BMS charge
  start/stop before the Garmin log began) and latest values. For ranges over 48 h the series are
  downsampled to roughly 700 points, keeping per-bucket minima/maxima and state transitions.
  BMS cell voltages outside 2.0-4.5 V (garbled reads) are dropped, as are clock-glitch rows stamped
  more than a day before the preceding rows.
- `GET /api/raw?source=rover|bms|garmin&limit=100` returns the newest rows of one log (limit 1-1000);
  it is only fetched when the Raw Data tab is opened.
- All responses are gzip-compressed when the client sends `Accept-Encoding: gzip`.
- Everything is read-only and the existing endpoints are unchanged.

## Offline snapshot and logger restart markers (added 2026-12-25)

- **Save Snapshot** button (next to Refresh and Auto (60s)) downloads
  `GET /snapshot.html?hours=12|24|48|168|all` (the range currently selected). The response is a single
  self-contained HTML file, `rv-power-snapshot-YYYY-MM-DD-HHMM-ET.html`
  (`Content-Disposition: attachment`, gzip when accepted). It is `dashboard.html` with the
  `/api/dashboard` JSON and the newest 250 raw rows of each log (rover, bms, garmin, zeus) inlined as
  `window.__SNAPSHOT__`; every `<` in that JSON is escaped as `\u003c`, so embedded text can never close
  the `<script>` element.
- Opened offline (for example via `file://`), the snapshot makes no network requests. It shows the banner
  `Offline snapshot · 48h · captured Dec 25, 2026, 3:40 PM ET`, hides Refresh, Auto (60s), Save Snapshot,
  the time-range buttons and the live CSV/JSON links, and keeps every tab (including Raw Data, with its
  source and 50/100/250-row switches), chart, toggle, crosshair tooltip and the detected events list.
- **Logger / Pi restarts**: when `rover_api.py` starts it appends one row to
  `<ROVER_DATA_DIR>/logger-restarts.csv` (`timestamp_et,reason,boot_id,uptime_s,source`; gitignored like
  the other CSVs). A start within 5 minutes of boot is `pi_reboot` (timestamped at the boot time from
  `/proc/stat`); a later start is `api_restart`. The Pi has no battery-backed clock, so right after a
  boot its clock shows an old date until NTP sets it; the row is held until the clock is trustworthy
  (NTP synchronized, or not behind the newest CSV row) and then written with the corrected time.
  The API is started by the `@reboot` and `*/5` `ensure_rover_api.sh` cron entries, so no cron change
  is needed.
- The first start after this feature is installed creates `logger-restarts.csv` and seeds earlier
  history: earlier API starts from the `rover_api listening` lines in `api.log`, earlier Pi boots from
  those starts whose log line carries the unsynced boot clock (placed at the first logged sample after
  the logging gap, marked approx.), and the current boot from `/proc/stat`.
- `/api/dashboard` returns `restarts` and adds `kind: "logger_restart"` events. The Solar chart draws
  each Pi reboot as a magenta dashed vertical line on both panels, labelled `Pi reboot` or
  `Pi reboot (approx.)`, with a `Pi reboot` entry in the chart legend; the hover tooltip names a restart
  when the crosshair is near it, and **Detected power events** lists
  `Logger restarted (Pi reboot)` or `Logger restarted (Pi reboot, approx.)`.
  API restarts are still recorded in `logger-restarts.csv` and returned by the API, but the dashboard
  (live and offline snapshots) does not display them in charts, legends, tooltips, or event lists.

## ARCO Zeus alternator logger (added 2026-12-23)

- `zeus_logger.py`: strictly read-only 1-minute logger for the ARCO Zeus secondary-alternator
  regulator. The Zeus only advertises over Bluetooth while the engine runs, and streams three
  20-byte binary frames (`d0 00`, `d0 02`, `d0 03`) about twice a second on its own over the
  Nordic UART TX characteristic `6e400003-b5a3-f393-e0a9-e50e24dcca9e`. The logger only connects,
  subscribes to those notifications, listens up to about 4 s (until one full set arrives) and
  disconnects. It never writes to the Zeus; the UART RX/command characteristic `6e400002` is never
  used. Output: `zeus-1min.csv`; log: `zeus_logger.log`.
- Engine-off gate: before using Bluetooth it reads the latest row of `garmin-1min.csv`. If that row
  is fresh (within 3 minutes) and shows the engine off, it exits immediately without any scan or
  connection, so parked runs add no Bluetooth time. If Garmin says the engine is running, or the
  Garmin row is missing/stale, it scans briefly (by `ZEUS_BLE_MAC` if set, otherwise by advertised
  name `ZEUS_BLE_NAME`, default `ARCO Smart Regulator`). `--force` bypasses the gate;
  `ZEUS_DISABLED=1` turns it off. `zeus_logger.py --parse-capture FILE.json` decodes a saved capture.
- Columns: `timestamp_et`, `alt_current_a`, `alt_voltage_v`, `alt_power_w` (current x voltage),
  `setpoint_v`, `limit_pct`, `raw_u16_a`, `raw_u16_b`, `raw_temp_b5`, `raw_state_b3`, `d000_hex`,
  `d002_hex`, `d003_hex`, `rssi`, `frames`, `connect_s`, `listen_s`. ARCO does not publish the
  protocol: gross current/voltage are high confidence (they matched the Garmin house voltage and
  charging behaviour), while setpoint, limit, and the `raw_*` fields (possible alternator RPM,
  temperature and state) are inferred and labelled "(approx.)" on the dashboard.
- `bt_loggers.sh` runs it after the Rover and BMS loggers inside the same Bluetooth lock; it has its
  own 18 s timeout and its errors are isolated from the other two loggers.
- API additions (GET only): `/zeus/latest`, `/zeus/csv`; `/api/raw?source=zeus`.
- Dashboard: the fourth summary card is now **Alternator · Garmin + Zeus**. While the engine runs it
  shows Garmin engine RPM, the Zeus gross output (A / V / kW, approx.) and setpoint, and the net
  house battery charge; when parked it shows the last engine run (time, duration, Zeus gross
  average/max, net house max, average RPM). A new **Alternator** tab charts Zeus gross W/A, Zeus
  voltage and setpoint, Garmin engine RPM and net house battery power, and **Raw Data** has a Zeus
  table. `/api/dashboard` gains `zeus` series and an `alternator` summary.

## Power alerts: Rover fallback (2026-12-23)

- `power_alerts.py`: if the Rover log is stale or missing (for example the BT-2 did not respond),
  solar charging current is now treated as 0 A instead of leaving the net current unknown, which
  previously suppressed the Alternator / Aux Charging Online/Offline notifications. The alert text
  notes "0.0 A (Rover unavailable)" in that case.


## Power alerts: BMS and full battery (2026-12-30)

- `power_alerts.py` also reads `cerbo-1min.csv` alongside `bms-1min.csv`.
- **BMS Charging Disabled** / **BMS Charging Resumed**: charging is disabled when the BMS reports
  `charge_disabled=1`, or the Cerbo reports `system_charge_disabled=1` or an explicit
  `bms_allow_to_charge=0`. A blank Allow-to-Charge value is ignored.
- **BMS Alarm Active** / **BMS Alarm Cleared**: triggered by a Cerbo BMS alarm or a Lithionics
  fault/cutoff flag. Informational flags such as `AUX Contacts State` do not trigger an alarm.
- **Battery Full (100%)**: uses fresh BMS SOC, or Cerbo SOC if the BMS is unavailable. It will not
  notify again until SOC drops to 95% or lower and returns to 100%.
- Logs older than five minutes are ignored, and each source retains its last known condition.
  New alert state is initialized silently from current readings when upgrading.

## Victron Cerbo GX logger (added 2026-12-25)

- `cerbo_logger.py`: strictly read-only 1-minute logger for the Cerbo GX. It logs in to the
  existing HTTPS console (`POST /auth/login.php`, user `remoteconsole`) and opens
  `wss://<cerbo>/websocket-mqtt`. It subscribes to `N/<portal>/#` and may publish only the
  standard read keepalive `R/<portal>/keepalive`. It never publishes a `W/` write topic and
  never changes Cerbo settings, relays, or the MultiPlus.
- Credentials are read from the gitignored local file `cerbo_config.json` (mode 600) or from
  `CERBO_PASSWORD` / `CERBO_PORTAL_ID`. Copy `cerbo_config.example.json` and fill in the real
  values on the Pi only. The session cookie is cached in gitignored `cerbo_session.json`
  (mode 600) and refreshed by logging in again if the websocket handshake is rejected.
- Output: `cerbo-1min.csv`. It is LAN-only, so cron runs it without the Bluetooth lock:
  `* * * * * /usr/bin/flock -n /tmp/cerbo-logger.lock /usr/bin/timeout 20 /usr/bin/python3 /home/robbie/bt2-read/cerbo_logger.py >> /home/robbie/bt2-read/cerbo_logger.log 2>&1`
- Logged values include Cerbo Relay 1 and Relay 2 state (Victron: 1 = Closed, 0 = Open),
  Relay 2 function, MultiPlus-II state/mode, AC input/output, DC, alarms, and the Lithionics
  BMS limits CVL / CCL / DCL. `Io/AllowToCharge` is stored when the BMS publishes it; this
  coach's Lithionics RV-C battery did not publish that path.
- API additions (GET only): `/cerbo/latest`, `/cerbo/csv`, `/api/raw?source=cerbo`.
  `/api/dashboard` includes `cerbo` series, `live.cerbo`, and events for Relay 1 open/close,
  MultiPlus state/mode changes, and MultiPlus/BMS alarm changes. Offline snapshots embed the
  Cerbo raw rows too.
- Dashboard: the Solar card shows a Relay 1 pill (`Relay 1: Closed` or `Relay 1: OPEN`). Relay 1 is the wired solar cutoff; Relay 2 is unused.
  A **Victron · Cerbo** tab shows the summary and charts MultiPlus AC in/out W, BMS CCL/CVL,
  and the Relay 1 state. The Cerbo summary still lists Relay 2 as unused. **Raw Data** has a Cerbo source.

## Power-loss hardening (added 2026-12-29)

The Pi can lose power abruptly. `csv_durable.py` protects every CSV the loggers
append to (`rover`, `bms`, `garmin`, `climate`, `zeus`, `cerbo`, `logger-restarts`):

* Each append flushes and `fsync()`s the file, and `fsync()`s the directory when
  the CSV is newly created.
* Before each append, only the last 64 KB of the CSV is checked and any
  power-cut damage is repaired in place: NUL bytes are removed, a final line
  without its newline is dropped, and a final line with the wrong field count
  or an unparseable timestamp is dropped. A repair writes one `repair:` line to
  that logger's `.log`.
* The dashboard, API, restart log, power alerts and the Zeus engine check read
  CSVs with NUL bytes removed and skip unreadable lines, so a damaged tail
  never breaks them.

Check (and repair) the current CSVs by hand:

```
python3 csv_durable.py            # all CSVs in this directory / ROVER_DATA_DIR
python3 csv_durable.py some.csv   # specific files
```

## Graceful Pi shutdown from RV Remote (added 2026-12-29)

RV Remote can tell the Pi it is about to lose power, so the Pi shuts down cleanly
instead of losing power mid-write.

- `POST /system/shutdown` with JSON body `{"confirm":"shutdown"}` (optional
  `"source"`, default `rv_remote`). The API appends a `graceful_shutdown` row to
  `logger-restarts.csv` (fsynced through `csv_durable`), answers **202**
  `{"ok":true,"status":"shutting_down"}`, and about 2 seconds later a detached
  worker runs `sync` and then `sudo -n /usr/sbin/shutdown -h now` (falling back to
  `sudo -n /usr/bin/systemctl poweroff`). A repeat request while one is pending
  returns 202 with `"already_pending":true` and does not schedule a second one.
- `GET /system/shutdown` returns 405. A missing or wrong `confirm`, or a missing
  body, returns 400. If the sudoers rule below is not installed, POST returns 503
  `shutdown not permitted on the Pi` and nothing is recorded.
- `GET /system/status` returns `{"ok":true,"uptime_s":...,"shutdown_pending":...,"shutdown_available":...}`.
- `SHUTDOWN_DRY_RUN=1` (or `DRY_RUN=1`) records the marker and logs
  `shutdown: DRY RUN, power-off skipped` without powering off. For testing only.
- Dashboard: a `graceful_shutdown` row is drawn as a slate-gray dashed **Shutdown**
  marker (magenta dashed lines stay `Pi reboot`). A data gap that
  starts right after a Shutdown marker is a planned RV shutdown; a gap followed by
  a Pi reboot with no Shutdown marker before it is shown as before. The events list
  shows `Pi shut down (planned)` (`kind: "logger_shutdown"`).
- The Pi stays off after a clean shutdown until its power is cycled. If the button
  is tapped but the RV is not turned off, the Pi stays off until power is cycled.

One-time setup on the Pi, so the API user may power off without a password
(validate with `visudo`):

```
sudo visudo -f /etc/sudoers.d/rv-logger-shutdown
# contents (replace <user> with the account that runs rover_api.py):
<user> ALL=(root) NOPASSWD: /usr/sbin/shutdown -h now, /usr/bin/systemctl poweroff
sudo chmod 440 /etc/sudoers.d/rv-logger-shutdown
sudo visudo -c
```

On Debian, `/usr/sbin/shutdown` is a symlink to `systemctl`; sudo matches the
command as typed, so both paths are listed. Check without powering off:
`sudo -n -l /usr/sbin/shutdown -h now`.
