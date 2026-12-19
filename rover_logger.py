#!/usr/bin/env python3
"""Read-only 1-minute Renogy Rover Boost (BT-2) CSV logger.

STRICTLY READ-ONLY: the only Modbus function this script can emit is 0x03
(Read Holding Registers), and only for the two dynamic telemetry blocks.

Configuration (environment variables; an optional `config.env` next to this
script is auto-loaded, but real environment variables take precedence):

  ROVER_BT2_MAC    required. Bluetooth MAC of the BT-2 module (AA:BB:CC:DD:EE:FF)
  ROVER_TZ         default America/New_York
  ROVER_DATA_DIR   default: this script's directory
  ROVER_CSV_PATH   default: <ROVER_DATA_DIR>/rover-1min.csv
"""
import asyncio, csv, os, re, sys, time
from datetime import datetime
from zoneinfo import ZoneInfo

BASE = os.path.dirname(os.path.abspath(__file__))


def load_config_env(path=None):
    """Load KEY=VALUE pairs from config.env into os.environ (without overriding)."""
    path = path or os.path.join(BASE, "config.env")
    loaded = {}
    try:
        with open(path, "r", encoding="utf-8") as f:
            lines = f.read().splitlines()
    except FileNotFoundError:
        return loaded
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
        if len(val) >= 2 and val[0] == val[-1] and val[0] in "\"'":
            val = val[1:-1]
        if key and key not in os.environ:
            os.environ[key] = val
        loaded[key] = val
    return loaded


load_config_env()

MAC_RE = re.compile(r"^(?:[0-9A-Fa-f]{2}:){5}[0-9A-Fa-f]{2}$")


def get_mac():
    mac = (os.environ.get("ROVER_BT2_MAC") or "").strip()
    if not mac:
        raise SystemExit(
            "rover_logger: ROVER_BT2_MAC is not set. Put your BT-2 module's Bluetooth "
            "address in config.env next to this script (see config.env.example), e.g.\n"
            "  ROVER_BT2_MAC=AA:BB:CC:DD:EE:FF\n"
            "or export ROVER_BT2_MAC before running."
        )
    if not MAC_RE.match(mac):
        raise SystemExit("rover_logger: ROVER_BT2_MAC must look like AA:BB:CC:DD:EE:FF")
    return mac.upper()


def data_dir():
    return os.path.abspath(os.path.expanduser(os.environ.get("ROVER_DATA_DIR") or BASE))


WRITE = "0000ffd1-0000-1000-8000-00805f9b34fb"
NOTIFY = "0000fff1-0000-1000-8000-00805f9b34fb"
DEV = 0xFF
FUNC_READ = 0x03  # only function code ever sent
BLOCKS = {(0x0100, 18), (0x0112, 18)}  # only registers ever read

DATA_DIR = data_dir()
CSV_PATH = os.path.abspath(os.path.expanduser(
    os.environ.get("ROVER_CSV_PATH") or os.path.join(DATA_DIR, "rover-1min.csv")))
LOG_PATH = os.path.join(DATA_DIR, "logger.log")
LOG_MAX = 64 * 1024
TZ = ZoneInfo(os.environ.get("ROVER_TZ") or "America/New_York")
HEADER = ["timestamp_et", "battery_v", "rover_soc_pct", "charge_a", "pv_v", "pv_a", "pv_w",
          "state_code", "state_name", "controller_temp_c", "battery_temp_c", "today_min_v",
          "today_max_v", "today_max_a", "today_max_w", "today_ah", "today_wh", "faults_hex",
          "connect_s"]
STATES = {0: "Not Charging", 1: "Activated", 2: "MPPT", 3: "Equalizing", 4: "Boost",
          5: "Float", 6: "Current Limiting"}


def log(msg):
    now = datetime.now(TZ)
    ts = now.strftime("%Y-%m-%d %H:%M:%S")
    abbr = now.tzname() or ""
    try:
        os.makedirs(os.path.dirname(LOG_PATH) or ".", exist_ok=True)
        if os.path.exists(LOG_PATH) and os.path.getsize(LOG_PATH) > LOG_MAX:
            with open(LOG_PATH, "rb") as f:
                f.seek(-LOG_MAX // 2, os.SEEK_END)
                tail = f.read()
            tail = tail[tail.find(b"\n") + 1:]
            with open(LOG_PATH, "wb") as f:
                f.write(b"... trimmed ...\n" + tail)
        with open(LOG_PATH, "a") as f:
            f.write(f"{ts} {abbr} {msg}\n")
    except Exception:
        pass


def crc16(d):
    c = 0xFFFF
    for b in d:
        c ^= b
        for _ in range(8):
            c = (c >> 1) ^ 0xA001 if c & 1 else c >> 1
    return c


def req(start, n):
    assert (start, n) in BLOCKS, "refusing to read a non-whitelisted block"
    f = bytes([DEV, FUNC_READ, start >> 8, start & 0xFF, n >> 8, n & 0xFF])
    c = crc16(f)
    return f + bytes([c & 0xFF, c >> 8])


buf = bytearray()
evt = asyncio.Event()


def on_notify(_, data):
    buf.extend(data)
    evt.set()


async def read_regs(client, start, n):
    for attempt in range(2):
        buf.clear(); evt.clear()
        await client.write_gatt_char(WRITE, req(start, n), response=False)
        t0 = time.monotonic()
        while time.monotonic() - t0 < 2.5:
            try:
                await asyncio.wait_for(evt.wait(), 0.3)
            except asyncio.TimeoutError:
                pass
            evt.clear()
            if len(buf) >= 5:
                if buf[1] & 0x80:
                    break
                bc = buf[2] if buf[1] == FUNC_READ else 0
                if bc and len(buf) >= 3 + bc + 2:
                    break
        raw = bytes(buf)
        if len(raw) >= 5 and raw[0] == DEV:
            body, crc = raw[:-2], raw[-2] | (raw[-1] << 8)
            if crc16(body) == crc and raw[1] == FUNC_READ and raw[2] == 2 * n and len(raw) == 3 + 2 * n + 2:
                return [(raw[3 + 2 * i] << 8) | raw[4 + 2 * i] for i in range(n)]
        await asyncio.sleep(0.3)
    raise RuntimeError(f"no valid response for 0x{start:04X} (got {bytes(buf).hex() or 'nothing'})")


def signed_temp(b):
    return -(b & 0x7F) if b & 0x80 else (b & 0x7F)


async def connect(mac):
    from bleak import BleakClient, BleakScanner
    try:
        from bleak.exc import BleakDeviceNotFoundError
    except Exception:  # older bleak
        BleakDeviceNotFoundError = None
    client = BleakClient(mac, timeout=10.0)
    try:
        await client.connect()
        return client
    except Exception as e:
        not_found = (BleakDeviceNotFoundError and isinstance(e, BleakDeviceNotFoundError)) or \
            "not found" in str(e).lower() or "was not found" in str(e).lower()
        if not not_found:
            raise
    # BlueZ cache expired: brief scan fallback
    dev = await BleakScanner.find_device_by_address(mac, timeout=4.0)
    if dev is None:
        raise LookupError("BT-2 not found (direct connect and 4s scan)")
    client = BleakClient(dev, timeout=10.0)
    await client.connect()
    return client


async def pull(mac):
    t_start = time.monotonic()
    t_conn = None
    client = None
    try:
        client = await connect(mac)
        t_conn = time.monotonic()
        await client.start_notify(NOTIFY, on_notify)
        await asyncio.sleep(0.15)
        b1 = await read_regs(client, 0x0100, 18)
        await asyncio.sleep(0.2)
        b2 = await read_regs(client, 0x0112, 18)
        return b1, b2, t_start, t_conn
    finally:
        if client is not None:
            try:
                await client.disconnect()
            except Exception:
                pass
            t_end = time.monotonic()
            pull.times = (t_end - t_start, (t_end - t_conn) if t_conn is not None else None)


pull.times = (None, None)


def row_from(b1, b2, ts, conn_total):
    r1 = {0x0100 + i: v for i, v in enumerate(b1)}
    r2 = {0x0112 + i: v for i, v in enumerate(b2)}
    st = r2[0x0120] & 0xFF
    faults = (r2[0x0121] << 16) | r2[0x0122]
    return [
        ts,
        f"{r1[0x0101] * 0.1:.1f}",
        r1[0x0100],
        f"{r1[0x0102] * 0.01:.2f}",
        f"{r1[0x0107] * 0.1:.1f}",
        f"{r1[0x0108] * 0.01:.2f}",
        r1[0x0109],
        st,
        STATES.get(st, f"Unknown({st})"),
        signed_temp(r1[0x0103] >> 8),
        signed_temp(r1[0x0103] & 0xFF),
        f"{r1[0x010B] * 0.1:.1f}",
        f"{r1[0x010C] * 0.1:.1f}",
        f"{r1[0x010D] * 0.01:.2f}",
        r1[0x010F],
        r1[0x0111],
        r2[0x0113],
        f"{faults:08X}",
        f"{conn_total:.2f}",
    ]


def append_row(row):
    os.makedirs(os.path.dirname(CSV_PATH) or ".", exist_ok=True)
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
    try:
        mac = get_mac()
    except SystemExit as e:
        log(f"config error: {e}")
        print(e, file=sys.stderr)
        return 2
    try:
        b1, b2, t_start, t_conn = await asyncio.wait_for(pull(mac), timeout=25)
    except Exception as e:
        # make sure we are disconnected before reporting
        name = type(e).__name__
        msg = str(e).strip().replace("\n", " ")[:160]
        log(f"skip: {name}: {msg}")
        return 0
    total, connected = pull.times
    ts = datetime.now(TZ).strftime("%Y-%m-%d %H:%M:%S")
    append_row(row_from(b1, b2, ts, connected if connected is not None else total))
    log(f"ok: connected {connected:.2f}s, total incl. connect {total:.2f}s")
    return 0


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
