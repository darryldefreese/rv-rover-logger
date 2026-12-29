#!/usr/bin/env python3
"""Read-only 1-minute ARCO Zeus (secondary alternator regulator) BLE CSV logger.

STRICTLY READ-ONLY: this script never writes to any Zeus characteristic. The
Zeus exposes a Nordic UART service; the RX characteristic
(6e400002-b5a3-f393-e0a9-e50e24dcca9e) is the app's command channel and is
never touched here. The logger only connects, subscribes to passive
notifications on the TX characteristic (6e400003-b5a3-f393-e0a9-e50e24dcca9e),
listens for the telemetry the Zeus streams on its own (about 3 frames twice a
second while the engine runs), and disconnects. There is deliberately no
write_gatt_char call anywhere in this file.

Engine-off gate: the Zeus only advertises while the engine is running, so
before touching Bluetooth the logger reads the latest row of garmin-1min.csv.
If that row is fresh (<= 3 min old) and shows the engine off (RPM 0 or the RPM
channel flagged unavailable), the run exits immediately without any BLE scan
or connection, adding essentially no time to the shared 1-minute cron run.
If Garmin says the engine is running, or Garmin data is missing/stale, a short
scan/connect is attempted. Use --force to bypass the gate.

Stream format (observed 2026-12-23; ARCO does not publish the protocol).
Each burst is three 20-byte binary frames, little-endian:

  d0 00 ..  telemetry
     byte 3      state byte (0x0f while charging; 0x05 seen briefly)   [inferred]
     byte 5      19-22, possibly alternator temperature in C          [inferred]
     bytes 6-7   uint16, 913 -> 1640 -> ~700, possibly alternator RPM [inferred]
     bytes 8-9   uint16, tracks the previous field at ~0.4-0.5x       [inferred]
     bytes 12-15 float32 gross alternator current (A)                 [high confidence]
     bytes 16-19 float32 alternator/battery voltage (V)               [high confidence]
  d0 02 ..  secondary telemetry (not decoded yet; stored raw)
  d0 03 ..  settings (constant during the capture)
     bytes 4-7   float32 output limit, 100.0 (likely %)               [inferred]
     bytes 8-11  float32 56.8, likely the charge voltage setpoint (V) [inferred]

Configuration (environment variables; optional config.env next to this script,
shared with rover_logger.py, is auto-loaded; real env vars take precedence):
  ZEUS_BLE_MAC      Bluetooth address of the Zeus (default: find by name)
  ZEUS_BLE_NAME     advertised name to match when ZEUS_BLE_MAC is unset
                    (default "ARCO Smart Regulator")
  ZEUS_LISTEN_S     max seconds to listen after subscribing (default 4)
  ZEUS_SCAN_S       scan timeout (default 4)
  ZEUS_GATE_FRESH_S max age of the Garmin row used by the gate (default 180)
  ZEUS_DISABLED     set to 1 to disable the logger entirely
  ROVER_TZ          default America/New_York
  ROVER_DATA_DIR    default: this script's directory
  ZEUS_CSV_PATH     default: <ROVER_DATA_DIR>/zeus-1min.csv
  GARMIN_CSV_PATH   default: <ROVER_DATA_DIR>/garmin-1min.csv

Offline parser check:
  zeus_logger.py --parse-capture FILE.json   decode packets[] from a capture
"""
import csv
import json
import math
import os
import re
import struct
import sys
import time
from datetime import datetime
from zoneinfo import ZoneInfo

BASE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, BASE)
import csv_durable  # noqa: E402  (durable append + power-loss repair)


def load_config_env(path):
    """Load KEY=VALUE pairs from config.env without overriding real env vars.

    A small local copy of rover_logger.load_config_env, so the parked
    engine-off path does not pay for importing asyncio/bleak dependencies.
    """
    try:
        with open(path, "r", encoding="utf-8") as f:
            lines = f.read().splitlines()
    except OSError:
        return
    for line in lines:
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        if line.startswith("export "):
            line = line[len("export "):].strip()
        if "=" not in line:
            continue
        key, val = line.split("=", 1)
        key, val = key.strip(), val.strip()
        if len(val) >= 2 and val[0] == val[-1] and val[0] in "'":
            val = val[1:-1]
        if key and key not in os.environ:
            os.environ[key] = val


load_config_env(os.path.join(BASE, "config.env"))

MAC = (os.environ.get("ZEUS_BLE_MAC") or "").strip().upper()
NAME = (os.environ.get("ZEUS_BLE_NAME") or "ARCO Smart Regulator").strip()
DATA_DIR = os.path.abspath(os.path.expanduser(os.environ.get("ROVER_DATA_DIR") or BASE))
CSV_PATH = os.path.abspath(os.path.expanduser(
    os.environ.get("ZEUS_CSV_PATH") or os.path.join(DATA_DIR, "zeus-1min.csv")))
GARMIN_CSV = os.path.abspath(os.path.expanduser(
    os.environ.get("GARMIN_CSV_PATH") or os.path.join(DATA_DIR, "garmin-1min.csv")))
LOG_PATH = os.path.join(DATA_DIR, "zeus_logger.log")
LOG_MAX = 64 * 1024
TZ = ZoneInfo(os.environ.get("ROVER_TZ") or "America/New_York")
LISTEN_S = float(os.environ.get("ZEUS_LISTEN_S") or 4)
SCAN_S = float(os.environ.get("ZEUS_SCAN_S") or 4)
GATE_FRESH_S = float(os.environ.get("ZEUS_GATE_FRESH_S") or 180)
RPM_SCALED_MIN = 50000  # Garmin raw RPM at/above this is rpm x 1000

# Nordic UART TX (notify). The RX/command characteristic 6e400002 is never used.
NOTIFY = "6e400003-b5a3-f393-e0a9-e50e24dcca9e"

HEADER = [
    "timestamp_et", "alt_current_a", "alt_voltage_v", "alt_power_w", "setpoint_v", "limit_pct",
    "raw_u16_a", "raw_u16_b", "raw_temp_b5", "raw_state_b3",
    "d000_hex", "d002_hex", "d003_hex", "rssi", "frames", "connect_s", "listen_s",
]


def log(msg):
    now = datetime.now(TZ)
    line = f"{now.strftime('%Y-%m-%d %H:%M:%S')} {now.tzname() or ''} {msg}\n"
    try:
        if os.path.exists(LOG_PATH) and os.path.getsize(LOG_PATH) > LOG_MAX:
            with open(LOG_PATH, "rb") as f:
                f.seek(-LOG_MAX // 2, os.SEEK_END)
                tail = f.read()
            tail = tail[tail.find(b"\n") + 1:]
            with open(LOG_PATH, "wb") as f:
                f.write(b"... trimmed ...\n" + tail)
        with open(LOG_PATH, "a") as f:
            f.write(line)
    except Exception:
        pass


# ---------------------------------------------------------------- gate ----
def _num(v):
    try:
        return float(str(v).strip())
    except (TypeError, ValueError):
        return None


def garmin_engine_state(path=None, now=None):
    """Return (state, detail): state is 'off', 'running' or 'unknown'."""
    path = path or GARMIN_CSV
    now = now or datetime.now(TZ).replace(tzinfo=None)
    try:
        with open(path, "rb") as f:
            f.seek(0, os.SEEK_END)
            size = f.tell()
            f.seek(max(0, size - 4096))
            tail = csv_durable.clean_bytes(f.read()).decode("utf-8", "replace")
        with open(path, "rb") as f:
            header = next(csv.reader([csv_durable.clean_bytes(f.readline()).decode("utf-8", "replace")]))
    except (OSError, StopIteration, csv.Error):
        return "unknown", "garmin csv missing"
    lines = [ln for ln in tail.splitlines() if ln.strip()]
    if size > 4096 and lines:
        lines = lines[1:]
    lines = [ln for ln in lines if not ln.startswith(header[0])]
    if not lines:
        return "unknown", "garmin csv empty"
    row = dict(zip(header, next(csv.reader([lines[-1]]))))
    try:
        ts = datetime.strptime(row.get("timestamp_et", "").strip(), "%Y-%m-%d %H:%M:%S")
    except ValueError:
        return "unknown", "garmin timestamp unreadable"
    age = (now - ts).total_seconds()
    if age > GATE_FRESH_S or age < -120:
        return "unknown", f"garmin row stale ({age:.0f}s)"
    avail = _num(row.get("engine_rpm_available"))
    rpm = _num(row.get("engine_rpm"))
    if rpm is not None and rpm >= RPM_SCALED_MIN:
        rpm = rpm / 1000.0
    if avail == 0 or (rpm is not None and rpm <= 0) or (rpm is None and avail != 1):
        return "off", f"garmin engine off (rpm={row.get('engine_rpm') or 'n/a'}, avail={row.get('engine_rpm_available')})"
    if rpm is None:
        return "unknown", "garmin rpm unreadable"
    return "running", f"garmin engine running ({rpm:.0f} rpm)"


# -------------------------------------------------------------- parser ----
def frame_type(b):
    if len(b) < 20 or b[0] != 0xD0:
        return None
    return {0x00: "d000", 0x02: "d002", 0x03: "d003"}.get(b[1])


def _f32(b, off):
    v = struct.unpack_from("<f", b, off)[0]
    return v if math.isfinite(v) else None


def _r(v, d=2):
    return "" if v is None else f"{v:.{d}f}"


class Collector:
    """Groups the streamed frames; keeps the latest frame of each type."""

    def __init__(self):
        self.latest = {}
        self.counts = {"d000": 0, "d002": 0, "d003": 0}
        self.other = 0
        self.updated = None  # asyncio.Event, set when listening

    def feed(self, data):
        b = bytes(data)
        t = frame_type(b)
        if t is None:
            self.other += 1
            return
        self.latest[t] = b[:20]
        self.counts[t] += 1
        if self.updated is not None:
            self.updated.set()

    def complete(self):
        return all(k in self.latest for k in ("d000", "d002", "d003"))

    def total(self):
        return sum(self.counts.values())


def decode(col, rssi=None):
    """Return dict of decoded fields from the latest frames (strings for CSV)."""
    out = {k: "" for k in HEADER}
    f0 = col.latest.get("d000")
    f2 = col.latest.get("d002")
    f3 = col.latest.get("d003")
    if f0 is not None:
        cur = _f32(f0, 12)
        volt = _f32(f0, 16)
        # sanity window: reject absurd decodes rather than log garbage
        if cur is not None and not (-50.0 <= cur <= 1000.0):
            cur = None
        if volt is not None and not (0.0 <= volt <= 120.0):
            volt = None
        out["alt_current_a"] = _r(cur)
        out["alt_voltage_v"] = _r(volt)
        out["alt_power_w"] = "" if cur is None or volt is None else f"{round(cur * volt, 1):.1f}"
        out["raw_u16_a"] = str(int.from_bytes(f0[6:8], "little"))
        out["raw_u16_b"] = str(int.from_bytes(f0[8:10], "little"))
        out["raw_temp_b5"] = str(f0[5])
        out["raw_state_b3"] = f"0x{f0[3]:02x}"
        out["d000_hex"] = f0.hex()
    if f2 is not None:
        out["d002_hex"] = f2.hex()
    if f3 is not None:
        lim = _f32(f3, 4)
        sp = _f32(f3, 8)
        if lim is not None and not (0.0 <= lim <= 1000.0):
            lim = None
        if sp is not None and not (0.0 <= sp <= 120.0):
            sp = None
        out["limit_pct"] = _r(lim, 1)
        out["setpoint_v"] = _r(sp, 2)
        out["d003_hex"] = f3.hex()
    out["rssi"] = "" if rssi is None else str(int(rssi))
    out["frames"] = str(col.total())
    return out


# ----------------------------------------------------------------- BLE ----
async def find_device():
    from bleak import BleakScanner
    rssi = {}

    def match(dev, adv):
        rssi[dev.address.upper()] = getattr(adv, "rssi", None)
        if MAC:
            return dev.address.upper() == MAC
        names = [(getattr(adv, "local_name", None) or ""), (dev.name or "")]
        return any(n.strip() == NAME for n in names)

    dev = await BleakScanner.find_device_by_filter(match, timeout=SCAN_S)
    if dev is None:
        raise LookupError("Zeus not found (%ss scan%s)" % (SCAN_S, "" if MAC else " by name"))
    return dev, rssi.get(dev.address.upper())


async def pull():
    from bleak import BleakClient
    t_start = time.monotonic()
    dev, rssi = await find_device()
    col = Collector()
    col.updated = asyncio.Event()
    client = BleakClient(dev, timeout=8.0)
    t_conn = None
    try:
        await client.connect()
        t_conn = time.monotonic()
        # Subscribe only (CCCD). No data is ever written to a Zeus characteristic.
        await client.start_notify(NOTIFY, lambda _c, data: col.feed(data))
        deadline = t_conn + LISTEN_S
        while True:
            now = time.monotonic()
            if col.complete() or now >= deadline or not client.is_connected:
                break
            col.updated.clear()
            try:
                await asyncio.wait_for(col.updated.wait(), max(0.05, deadline - now))
            except asyncio.TimeoutError:
                pass
        try:
            await client.stop_notify(NOTIFY)
        except Exception:
            pass
        return col, rssi, t_conn - t_start, time.monotonic() - t_conn
    finally:
        try:
            await client.disconnect()
        except Exception:
            pass


def append_row(row):
    new = csv_durable.append_rows(CSV_PATH, [row], HEADER, log)
    if new:
        try:
            os.chmod(CSV_PATH, 0o644)
        except Exception:
            pass


def main(force=False):
    if (os.environ.get("ZEUS_DISABLED") or "").strip() in ("1", "true", "yes"):
        return 0
    if MAC and not re.match(r"^(?:[0-9A-F]{2}:){5}[0-9A-F]{2}$", MAC):
        log("config error: ZEUS_BLE_MAC invalid")
        return 0
    if not force:
        state, detail = garmin_engine_state()
        if state == "off":
            log(f"skip: {detail}; no BLE")
            return 0
    # asyncio is imported only when Bluetooth may be used, so parked skips stay cheap.
    global asyncio
    import asyncio
    t0 = time.monotonic()
    try:
        col, rssi, connect_s, listen_s = asyncio.run(asyncio.wait_for(pull(), timeout=16))
    except Exception as e:
        log(f"skip: {type(e).__name__}: {str(e).strip()[:160]} ({time.monotonic() - t0:.1f}s)")
        return 0
    if "d000" not in col.latest:
        log(f"skip: no d0 00 telemetry frame in {listen_s:.1f}s (frames={col.total()}, other={col.other})")
        return 0
    d = decode(col, rssi)
    d["timestamp_et"] = datetime.now(TZ).strftime("%Y-%m-%d %H:%M:%S")
    d["connect_s"] = f"{connect_s:.2f}"
    d["listen_s"] = f"{listen_s:.2f}"
    append_row([d[k] for k in HEADER])
    note = "" if col.complete() else " (partial set)"
    log(f"ok: {d['alt_current_a']} A, {d['alt_voltage_v']} V, {d['alt_power_w']} W, "
        f"setpoint {d['setpoint_v']} V; scan+connect {connect_s:.2f}s, listen {listen_s:.2f}s, "
        f"frames {col.total()}{note}")
    return 0


def parse_capture(path):
    """Decode a capture JSON ({'packets': [{'t', 'hex'}, ...]}) burst by burst."""
    with open(path) as f:
        data = json.load(f)
    packets = data["packets"] if isinstance(data, dict) else data
    rows, col, stats = [], Collector(), {"packets": 0, "unknown": 0, "bad_len": 0}
    pending_t = None
    for p in packets:
        stats["packets"] += 1
        b = bytes.fromhex(p["hex"])
        if len(b) != 20:
            stats["bad_len"] += 1
        t = frame_type(b)
        if t is None:
            stats["unknown"] += 1
            continue
        if t == "d000" and "d000" in col.latest and col.complete():
            d = decode(col)
            d["timestamp_et"] = pending_t
            rows.append(d)
            col = Collector()
        if t == "d000" or pending_t is None:
            pending_t = p.get("t")
        col.feed(b)
    if "d000" in col.latest:
        d = decode(col)
        d["timestamp_et"] = pending_t
        rows.append(d)
    return rows, stats


if __name__ == "__main__":
    args = sys.argv[1:]
    if args and args[0] == "--parse-capture":
        rows, stats = parse_capture(args[1])
        cols = ["timestamp_et", "alt_current_a", "alt_voltage_v", "alt_power_w", "setpoint_v",
                "limit_pct", "raw_u16_a", "raw_u16_b", "raw_temp_b5", "raw_state_b3"]
        print(",".join(cols))
        for r in rows:
            print(",".join(str(r[c]) for c in cols))
        print(json.dumps({"bursts": len(rows), **stats}))
        sys.exit(0)
    if args and args[0] == "--gate":
        print(garmin_engine_state())
        sys.exit(0)
    sys.exit(main(force="--force" in args))
