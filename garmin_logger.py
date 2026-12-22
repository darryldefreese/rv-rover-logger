#!/usr/bin/env python3
"""Read-only 1-minute Garmin EmpirBus (WDU) power CSV logger: shore power, house/inverter summary.

STRICTLY READ-ONLY: the only frames this script can send to the Garmin controller are
  96/0  subscribe to status for a list of channel ids
  96/1  subscribe N2K (as the Garmin web client / RV Remote / Homebridge do)
  49/1  system request (sent twice after the first frame, as the Garmin client does)
  128/0 heartbeat acknowledgement
There is deliberately no control frame (message type 17) anywhere in this file, so it
cannot switch, dim, or change anything on the coach. It opens its own WebSocket
alongside Homebridge's connection, listens briefly, and closes it again.

It is LAN-only (no Bluetooth), so it does not use /tmp/rover-bt2-logger.lock and
cannot delay the Rover/BMS BLE loggers. Overlapping runs are prevented with
/tmp/garmin-logger.lock.

Configuration (environment variables; optional config.env next to this script,
shared with rover_logger.py, is auto-loaded; real env vars take precedence):
  GARMIN_HOST        default 192.168.2.108
  GARMIN_PORT        default 8888
  GARMIN_LISTEN_S    default 5    seconds to listen after connecting
  GARMIN_SETTLE_S    default 1.5  stop early once every wanted channel was seen and this long passed
  ROVER_TZ           default America/New_York
  ROVER_DATA_DIR     default: this script's directory
  GARMIN_CSV_PATH    default: <ROVER_DATA_DIR>/garmin-1min.csv
"""
import base64, csv, fcntl, json, os, socket, struct, sys, time
from datetime import datetime
from zoneinfo import ZoneInfo

BASE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, BASE)
try:
    from rover_logger import load_config_env
    load_config_env(os.path.join(BASE, "config.env"))
except Exception:
    pass

HOST = (os.environ.get("GARMIN_HOST") or "192.168.2.108").strip()
PORT = int(os.environ.get("GARMIN_PORT") or 8888)
DATA_DIR = os.path.abspath(os.path.expanduser(os.environ.get("ROVER_DATA_DIR") or BASE))
CSV_PATH = os.path.abspath(os.path.expanduser(
    os.environ.get("GARMIN_CSV_PATH") or os.path.join(DATA_DIR, "garmin-1min.csv")))
LOG_PATH = os.path.join(DATA_DIR, "garmin_logger.log")
LOG_MAX = 64 * 1024
LOCK_PATH = "/tmp/garmin-logger.lock"
TZ = ZoneInfo(os.environ.get("ROVER_TZ") or "America/New_York")
LISTEN_S = float(os.environ.get("GARMIN_LISTEN_S") or 5)
SETTLE_S = float(os.environ.get("GARMIN_SETTLE_S") or 1.5)

# Channels read (ids from the coach's /signal-info.json, "Grech RV_Production_Project" v9).
CH = {
    # shore power (ATS)
    "ats_v": 251, "ats_a": 253, "ats_hz": 161, "shore_status": 245,
    # charger AC input (shore side of the MultiPlus)
    "acin_v": 231, "acin_a": 232, "acin_hz": 233, "shore_limit_a": 237,
    "passthrough": 241, "inverting": 240,
    # inverter AC output (AC loads)
    "inv_v": 234, "inv_a": 235,
    # charger DC output
    "chg_v": 205, "chg_a": 206,
    # house battery
    "house_v": 218, "house_a": 219, "house_soc": 222, "house_w": 225, "dc_load_w": 224,
    # alternator candidates / engine
    "engine_rpm": 104, "charge_a_105": 105, "charge_v_106": 106,
    # Garmin solar (kept for reference; currently flagged unavailable by the controller)
    "solar_w": 134,
}
WANTED = set(CH.values())

HEADER = [
    "timestamp_et", "shore_connected",
    "shore_v", "shore_a", "shore_w", "shore_hz", "shore_status_245",
    "ac_input_v", "ac_input_a", "ac_input_w", "ac_input_hz", "shore_limit_a",
    "ac_passthrough", "inverting",
    "inverter_out_v", "inverter_out_a", "ac_load_w",
    "charger_out_v", "charger_out_a",
    "house_v", "house_a", "house_soc_pct", "house_power_w", "dc_load_w",
    "engine_rpm", "engine_rpm_available",
    "charge_current_105_a", "charge_voltage_106_v",
    "garmin_solar_w", "garmin_solar_available",
    "channels_seen", "connect_s", "listen_s",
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


# ---- minimal RFC 6455 WebSocket client (stdlib only) -------------------------------------
class WSError(Exception):
    pass


class WS:
    def __init__(self, host, port, path="/ws", timeout=6.0):
        self.sock = socket.create_connection((host, port), timeout=timeout)
        self.sock.settimeout(timeout)
        key = base64.b64encode(os.urandom(16)).decode()
        self.sock.sendall((f"GET {path} HTTP/1.1\r\nHost: {host}:{port}\r\nUpgrade: websocket\r\n"
                           f"Connection: Upgrade\r\nSec-WebSocket-Key: {key}\r\n"
                           f"Sec-WebSocket-Version: 13\r\n\r\n").encode())
        buf = b""
        while b"\r\n\r\n" not in buf:
            chunk = self.sock.recv(4096)
            if not chunk:
                raise WSError("closed during handshake")
            buf += chunk
            if len(buf) > 65536:
                raise WSError("handshake too large")
        head, _, rest = buf.partition(b"\r\n\r\n")
        status = head.split(b"\r\n")[0]
        if b" 101" not in status:
            raise WSError("handshake failed: " + status.decode(errors="replace"))
        self.buf = bytearray(rest)
        self.closed = False

    def _recv_exact(self, n):
        while len(self.buf) < n:
            chunk = self.sock.recv(65536)
            if not chunk:
                raise WSError("connection closed")
            self.buf += chunk
        out = bytes(self.buf[:n]); del self.buf[:n]
        return out

    def settimeout(self, t):
        self.sock.settimeout(max(0.05, t))

    def _send_frame(self, opcode, payload):
        mask = os.urandom(4)
        n = len(payload)
        hdr = bytes([0x80 | opcode])
        if n < 126:
            hdr += bytes([0x80 | n])
        elif n < 65536:
            hdr += bytes([0x80 | 126]) + struct.pack("!H", n)
        else:
            hdr += bytes([0x80 | 127]) + struct.pack("!Q", n)
        self.sock.sendall(hdr + mask + bytes(b ^ mask[i % 4] for i, b in enumerate(payload)))

    def send_text(self, text):
        self._send_frame(0x1, text.encode())

    def recv_message(self):
        parts = []
        while True:
            h = self._recv_exact(2)
            fin = h[0] & 0x80; opcode = h[0] & 0x0F
            masked = h[1] & 0x80; n = h[1] & 0x7F
            if n == 126:
                n = struct.unpack("!H", self._recv_exact(2))[0]
            elif n == 127:
                n = struct.unpack("!Q", self._recv_exact(8))[0]
            mask = self._recv_exact(4) if masked else None
            data = self._recv_exact(n) if n else b""
            if mask:
                data = bytes(b ^ mask[i % 4] for i, b in enumerate(data))
            if opcode == 0x9:
                self._send_frame(0xA, data); continue
            if opcode == 0xA:
                continue
            if opcode == 0x8:
                self.closed = True
                return None
            parts.append(data)
            if fin:
                return b"".join(parts).decode("utf-8", errors="replace")

    def close(self):
        try:
            if not self.closed:
                self._send_frame(0x8, struct.pack("!H", 1000))
                self.sock.settimeout(1.0)
                end = time.time() + 1.0
                while time.time() < end:
                    if self.recv_message() is None:
                        break
        except Exception:
            pass
        try:
            self.sock.close()
        except Exception:
            pass


def enc(t, c, d):
    # Safety guard: never emit a control frame (type 17) or anything but the read/session frames.
    if (t, c) not in ((96, 0), (96, 1), (49, 1), (128, 0)):
        raise RuntimeError(f"refusing to send frame {t}/{c}")
    return json.dumps({"messagetype": t, "messagecmd": c, "size": len(d), "data": d}, separators=(",", ":"))


def i32(d, at):
    u = d[at] | (d[at + 1] << 8) | (d[at + 2] << 16) | (d[at + 3] << 24)
    return u - (1 << 32) if u & 0x80000000 else u


def read_garmin():
    """Return ({channel_id: (family, flags, raw_or_on, value_type)}, connect_s, listen_s)."""
    ids = sorted(WANTED)
    sub = [len(ids) & 0xff, len(ids) >> 8]
    for i in ids:
        sub += [i & 0xff, i >> 8]
    t0 = time.time()
    ws = WS(HOST, PORT, "/ws")
    connect_s = time.time() - t0
    state = {}
    try:
        ws.send_text(enc(96, 0, sub))
        ws.send_text(enc(96, 1, [0, 0]))
        tl = time.time(); first = True; last_hb = tl
        while True:
            now = time.time()
            if now - tl >= LISTEN_S:
                break
            if WANTED <= set(state) and now - tl >= SETTLE_S:
                break
            ws.settimeout(min(0.5, LISTEN_S - (now - tl)))
            try:
                m = ws.recv_message()
            except socket.timeout:
                m = ""
            except OSError:
                m = ""
            if m is None:
                break
            if m:
                try:
                    f = json.loads(m)
                except Exception:
                    f = {}
                if first:
                    first = False
                    ws.send_text(enc(49, 1, [0, 0, 0]))
                    ws.send_text(enc(49, 1, [0, 0, 0]))
                mt, mc, d = f.get("messagetype"), f.get("messagecmd"), f.get("data") or []
                if mt == 48 and mc == 5:
                    ws.send_text(enc(128, 0, [0])); last_hb = time.time()
                if mt == 16 and len(d) >= 3:
                    cid = d[0] | (d[1] << 8)
                    if mc == 5 and len(d) >= 8:
                        state[cid] = (mc, d[2], i32(d, 4), d[3])
                    elif mc in (0, 1):
                        state[cid] = (mc, d[2], 1 if d[2] & 0x01 else 0, None)
            if time.time() - last_hb >= 4:
                ws.send_text(enc(128, 0, [0])); last_hb = time.time()
        listen_s = time.time() - tl
    finally:
        ws.close()
    return state, connect_s, listen_s


def avail(state, cid):
    s = state.get(cid)
    return s is not None and not (s[1] & 0x80)


def scal(state, cid, div, nd=2, only_available=True):
    s = state.get(cid)
    if s is None or s[0] != 5:
        return None
    if only_available and (s[1] & 0x80):
        return None
    return round(s[2] / div, nd)


def flag(state, cid):
    s = state.get(cid)
    if s is None or (s[1] & 0x80):
        return None
    return 1 if s[2] else 0


def fmt(v):
    if v is None:
        return ""
    if isinstance(v, float) and v.is_integer():
        return str(int(v)) if abs(v) >= 1000 else f"{v:.1f}" if False else str(v)
    return str(v)


def mul(a, b, nd=0):
    return None if a is None or b is None else round(a * b, nd)


def build_row(state, connect_s, listen_s):
    ats_v = scal(state, CH["ats_v"], 1000, 1)
    ats_a = scal(state, CH["ats_a"], 1000, 2)
    ats_hz = scal(state, CH["ats_hz"], 1000, 1)
    shore_status = flag(state, CH["shore_status"])
    acin_v = scal(state, CH["acin_v"], 1000, 1)
    acin_a = scal(state, CH["acin_a"], 1000, 2)
    acin_hz = scal(state, CH["acin_hz"], 1000, 1)

    # Shore connected: the ATS line voltage is authoritative when available (RV Remote rule:
    # present above 60 V); otherwise fall back to the charger AC input voltage, then to 245.
    if ats_v is not None:
        shore = 1 if ats_v > 60 else 0
    elif acin_v is not None:
        shore = 1 if acin_v > 60 else 0
    elif shore_status is not None:
        shore = shore_status
    else:
        shore = None

    if shore == 0:
        # Off shore the ATS channels are flagged unavailable and hold stale values; report zeros.
        shore_v, shore_a, shore_w, shore_hz = 0.0, 0.0, 0, 0.0
    elif ats_v is not None:
        shore_v, shore_a, shore_hz = ats_v, ats_a, ats_hz
        shore_w = mul(ats_v, ats_a)
    else:
        shore_v, shore_a, shore_hz = acin_v, acin_a, acin_hz
        shore_w = mul(acin_v, acin_a)

    inv_v = scal(state, CH["inv_v"], 1000, 1)
    inv_a = scal(state, CH["inv_a"], 1000, 2)
    house_v = scal(state, CH["house_v"], 1000, 2)
    house_a = scal(state, CH["house_a"], 1000, 2)
    rpm_avail = 1 if avail(state, CH["engine_rpm"]) else 0
    rpm = scal(state, CH["engine_rpm"], 1, 0)
    solar_avail = 1 if avail(state, CH["solar_w"]) else 0

    vals = [
        datetime.now(TZ).strftime("%Y-%m-%d %H:%M:%S"), shore,
        shore_v, shore_a, shore_w, shore_hz, shore_status,
        acin_v, acin_a, mul(acin_v, acin_a), acin_hz, scal(state, CH["shore_limit_a"], 1000, 1),
        flag(state, CH["passthrough"]), flag(state, CH["inverting"]),
        inv_v, inv_a, mul(inv_v, inv_a),
        scal(state, CH["chg_v"], 1000, 2), scal(state, CH["chg_a"], 1000, 2),
        house_v, house_a, scal(state, CH["house_soc"], 1000, 1),
        scal(state, CH["house_w"], 1000, 1), scal(state, CH["dc_load_w"], 100, 1),
        rpm, rpm_avail,
        scal(state, CH["charge_a_105"], 1000, 2, only_available=False),
        scal(state, CH["charge_v_106"], 1000, 2, only_available=False),
        scal(state, CH["solar_w"], 1000, 1), solar_avail,
        len(state), f"{connect_s:.2f}", f"{listen_s:.2f}",
    ]
    return [fmt(v) for v in vals]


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


def main():
    lockf = open(LOCK_PATH, "a")
    try:
        fcntl.flock(lockf, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        log("skip: previous garmin_logger run still active")
        return 0
    try:
        state, connect_s, listen_s = read_garmin()
    except Exception as e:
        log(f"error: {type(e).__name__}: {e}")
        return 1
    if not (WANTED & set(state)):
        log(f"error: no status received from {HOST}:{PORT} (channels seen {len(state)})")
        return 1
    row = build_row(state, connect_s, listen_s)
    append_row(row)
    missing = sorted(WANTED - set(state))
    log(f"ok: shore={row[1]} shore_w={row[4]} ac_load_w={row[16]} house={row[19]}V/{row[20]}A "
        f"channels {len(state)}/{len(WANTED)}" + (f" missing {missing}" if missing else "") +
        f", connect {connect_s:.2f}s, listen {listen_s:.2f}s")
    return 0


if __name__ == "__main__":
    sys.exit(main())
