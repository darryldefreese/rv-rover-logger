#!/usr/bin/env python3
"""Read-only 1-minute Lithionics NeverDie (Li3) BMS CSV logger.

STRICTLY READ-ONLY: this script never writes to any BMS characteristic. It only
connects, enables passive notifications on the 0xFFE1 serial characteristic
(the BMS streams ASCII telemetry about once per second on its own), listens,
and disconnects. There is deliberately no write_gatt_char call anywhere here.

Frame formats (Lithionics "NeverDie BMS Advanced RS232-UART serial protocol"
Rev 7.15, DTYPE=2, plus the per-module frames the BLE stream adds):

  primary : id,Ah_remaining(0.1Ah),volts(0.1V),bat_gauge%,soc%,direction(1=chg),
            amps(0.1A),watts,temp(F),system_status(6 hex digits)
  &,      : status/summary frame (modules, capacity-like fields, cell mV summary)
  #,      : per-module frame: #,id,module,..,..,cell_count,t1,t2,...,<cells mV>

Configuration (environment variables; optional config.env next to this script,
shared with rover_logger.py, is auto-loaded; real env vars take precedence):
  BMS_BLE_MAC     default 6C:B2:FD:B6:B8:70 (Li3-081925004)
  BMS_LISTEN_S    default 6   max seconds to listen for a full set of frames
  ROVER_TZ        default America/New_York
  ROVER_DATA_DIR  default: this script's directory
  BMS_CSV_PATH    default: <ROVER_DATA_DIR>/bms-1min.csv
"""
import asyncio, csv, json, os, re, sys, time
from datetime import datetime
from zoneinfo import ZoneInfo

BASE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, BASE)
try:
    from rover_logger import load_config_env
    load_config_env(os.path.join(BASE, "config.env"))
except Exception:
    pass

MAC = (os.environ.get("BMS_BLE_MAC") or "6C:B2:FD:B6:B8:70").strip().upper()
DATA_DIR = os.path.abspath(os.path.expanduser(os.environ.get("ROVER_DATA_DIR") or BASE))
CSV_PATH = os.path.abspath(os.path.expanduser(
    os.environ.get("BMS_CSV_PATH") or os.path.join(DATA_DIR, "bms-1min.csv")))
LOG_PATH = os.path.join(DATA_DIR, "bms_logger.log")
LOG_MAX = 64 * 1024
TZ = ZoneInfo(os.environ.get("ROVER_TZ") or "America/New_York")
LISTEN_S = float(os.environ.get("BMS_LISTEN_S") or 6)
NOTIFY = "0000ffe1-0000-1000-8000-00805f9b34fb"

STATUS_BITS = {
    0: "High Voltage State", 1: "Charge Source Detected", 2: "NeverDie Reserve State",
    3: "OptoLoop Cell Loop open", 4: "Reserve Voltage Range", 5: "Low Voltage State",
    6: "Battery Protection State", 7: "Power Off State", 8: "AUX Contacts State",
    9: "AUX Contacts Error", 10: "Pre-charge Error", 11: "Contactor Flutter",
    12: "AC Power Present", 13: "TSM Charger Present", 14: "TSM Charger Error",
    15: "External Temp Sensor Error", 16: "AGSR State", 17: "High Temperature State",
    18: "Low Temperature State", 19: "Auxiliary Input 1 State", 20: "Charge Disable State",
    21: "Overcurrent State",
}

HEADER = [
    "timestamp_et", "pack_v", "current_a", "power_w", "direction", "soc_pct", "gauge_pct",
    "ah_remaining", "temp_f", "temp_c", "status_hex", "status_flags", "charge_disabled",
    "module_count", "modules_seen", "cell_count", "cell_min_v", "cell_max_v", "cell_delta_v",
    "mod1_id", "mod1_cells_v", "mod1_temps_raw", "mod2_id", "mod2_cells_v", "mod2_temps_raw",
    "summary_hex", "summary_raw", "modules_raw", "primary_raw", "connect_s", "listen_s",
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


class Collector:
    def __init__(self):
        self.buf = bytearray()
        self.primary = []
        self.summary = []
        self.modules = {}
        self.other = []
        self.updated = asyncio.Event()

    def on_notify(self, _, data):
        self.buf.extend(data)
        while b"\r\n" in self.buf:
            i = self.buf.index(b"\r\n")
            line = bytes(self.buf[:i])
            del self.buf[: i + 2]
            self._line(line)
        if len(self.buf) > 1024:
            self.buf.clear()

    def _line(self, raw):
        try:
            s = raw.decode("ascii").strip()
        except UnicodeDecodeError:
            return
        if not s or s == "ERROR":
            return
        f = s.split(",")
        if s.startswith("#,") and len(f) >= 13:
            self.modules[f[2]] = s
        elif s.startswith("&,") and len(f) >= 3:
            self.summary.append(s)
        elif f[0].isdigit() and len(f) >= 10:
            self.primary.append(s)
        else:
            self.other.append(s)
        self.updated.set()

    def expected_modules(self):
        if self.summary:
            try:
                n = int(self.summary[-1].split(",")[5])
                if 1 <= n <= 9:
                    return n
            except (IndexError, ValueError):
                pass
        return 1

    def complete(self):
        return bool(self.primary) and bool(self.summary) and \
            len(self.modules) >= self.expected_modules()


async def connect():
    from bleak import BleakClient, BleakScanner
    client = BleakClient(MAC, timeout=10.0)
    try:
        await client.connect()
        return client
    except Exception as e:
        if "not found" not in str(e).lower() and "notfound" not in type(e).__name__.lower():
            raise
    dev = await BleakScanner.find_device_by_address(MAC, timeout=5.0)
    if dev is None:
        raise LookupError("BMS not found (direct connect and 5s scan)")
    client = BleakClient(dev, timeout=10.0)
    await client.connect()
    return client


async def pull():
    t_start = time.monotonic()
    col = Collector()
    client = None
    t_conn = None
    try:
        client = await connect()
        t_conn = time.monotonic()
        await client.start_notify(NOTIFY, col.on_notify)  # subscribe only; no writes to FFE1
        deadline = t_conn + LISTEN_S
        extra_until = None
        while True:
            now = time.monotonic()
            if col.complete():
                # one full set seen; allow a brief moment for a repeated module frame
                if extra_until is None:
                    extra_until = min(now + 1.2, deadline)
                if now >= extra_until:
                    break
            if now >= deadline:
                break
            col.updated.clear()
            try:
                await asyncio.wait_for(col.updated.wait(), max(0.05, min(deadline, extra_until or deadline) - now))
            except asyncio.TimeoutError:
                pass
        try:
            await client.stop_notify(NOTIFY)
        except Exception:
            pass
        return col, t_conn - t_start, time.monotonic() - t_conn
    finally:
        if client is not None:
            try:
                await client.disconnect()
            except Exception:
                pass


def decode_module(s):
    f = s.split(",")
    try:
        n = int(f[5])
    except ValueError:
        n = 0
    cells = []
    for v in f[13:13 + n] if n else []:
        try:
            cells.append(int(v) / 100)
        except ValueError:
            pass
    return {"id": f[2], "cell_count": n, "temps_raw": f"{f[6]}/{f[7]}", "cells": cells}


def build_row(col, ts, connect_s, listen_s):
    p = col.primary[-1].split(",")
    ah = int(p[1]) / 10
    volts = int(p[2]) / 10
    gauge = int(p[3])
    soc = int(p[4])
    charging = p[5] == "1"
    amps = int(p[6]) / 10
    watts = int(p[7])
    sign = 1 if charging else -1
    temp_f = float(p[8])
    temp_c = temp_f if "." in p[8] else round((temp_f - 32) * 5 / 9, 1)
    status_hex = p[9].upper()
    st = int(status_hex, 16)
    flags = [STATUS_BITS.get(b, f"bit{b}") for b in range(24) if st & (1 << b)]

    mods = [decode_module(col.modules[k]) for k in sorted(col.modules, key=lambda x: (len(x), x))]
    all_cells = [c for m in mods for c in m["cells"]]
    cmin = min(all_cells) if all_cells else None
    cmax = max(all_cells) if all_cells else None
    summ = col.summary[-1] if col.summary else ""
    sf = summ.split(",") if summ else []
    mcount = ""
    if len(sf) > 5:
        mcount = sf[5]
    shex = sf[9] if len(sf) > 9 else ""

    def mget(i, key, fmt=None):
        if i >= len(mods):
            return ""
        v = mods[i][key]
        if key == "cells":
            return " ".join(f"{c:.3f}" for c in v)
        return v

    fmt = lambda v, d=3: "" if v is None else f"{v:.{d}f}"
    return [
        ts, f"{volts:.1f}", f"{sign * amps:.1f}", str(sign * watts),
        "charging" if charging else "discharging", soc, gauge, f"{ah:.1f}",
        f"{temp_f:g}", f"{temp_c:.1f}", status_hex, "; ".join(flags),
        1 if st & (1 << 20) else 0,
        mcount, len(mods),
        mods[0]["cell_count"] if mods else "",
        fmt(cmin), fmt(cmax), fmt(None if cmin is None else cmax - cmin),
        mget(0, "id"), mget(0, "cells"), mget(0, "temps_raw"),
        mget(1, "id"), mget(1, "cells"), mget(1, "temps_raw"),
        shex, summ, " | ".join(col.modules[k] for k in sorted(col.modules)),
        col.primary[-1], f"{connect_s:.2f}", f"{listen_s:.2f}",
    ]


def append_row(row):
    new = not os.path.exists(CSV_PATH) or os.path.getsize(CSV_PATH) == 0
    with open(CSV_PATH, "a", newline="") as f:
        w = csv.writer(f)
        if new:
            w.writerow(HEADER)
        w.writerow(row)
    if new:
        try:
            os.chmod(CSV_PATH, 0o644)
        except Exception:
            pass


async def main():
    if not re.match(r"^(?:[0-9A-F]{2}:){5}[0-9A-F]{2}$", MAC):
        log("config error: BMS_BLE_MAC invalid")
        return 2
    try:
        col, connect_s, listen_s = await asyncio.wait_for(pull(), timeout=25)
    except Exception as e:
        log(f"skip: {type(e).__name__}: {str(e).strip()[:160]}")
        return 0
    if not col.primary:
        log(f"skip: no primary frame in {listen_s:.1f}s (summary={len(col.summary)}, modules={len(col.modules)})")
        return 0
    ts = datetime.now(TZ).strftime("%Y-%m-%d %H:%M:%S")
    try:
        row = build_row(col, ts, connect_s, listen_s)
    except Exception as e:
        log(f"parse error: {type(e).__name__}: {e}; primary={col.primary[-1]!r}")
        return 0
    append_row(row)
    note = "" if col.complete() else f" (partial: summary={len(col.summary)}, modules={len(col.modules)})"
    log(f"ok: connect {connect_s:.2f}s, listen {listen_s:.2f}s{note}")
    return 0


if __name__ == "__main__":
    if len(sys.argv) > 1 and sys.argv[1] == "--decode-test":
        # offline parser test: feed raw lines from stdin
        c = Collector()
        for ln in sys.stdin.read().splitlines():
            c._line(ln.encode())
        print(",".join(HEADER))
        print(json.dumps(build_row(c, "test", 0, 0)))
        sys.exit(0)
    sys.exit(asyncio.run(main()))
