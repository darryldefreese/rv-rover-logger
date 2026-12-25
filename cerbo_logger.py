#!/usr/bin/env python3
"""Read-only 1-minute Victron Cerbo GX logger over the existing HTTPS login and websocket-mqtt.

STRICTLY READ-ONLY toward the Cerbo:
  - HTTPS POST /auth/login.php only to obtain a session cookie
  - MQTT CONNECT, SUBSCRIBE to N/<portal>/#, and the standard read keepalive
    R/<portal>/keepalive (asks Venus OS to publish current values)
  - never publishes any W/ write topic, never changes settings, relays, or the MultiPlus

Credentials live only in a local gitignored file (cerbo_config.json, mode 600) next to
this script, or in CERBO_* environment variables. They are never written to the CSV or log.

LAN-only, so it does not take the Bluetooth lock. Overlapping runs use /tmp/cerbo-logger.lock.

Output: cerbo-1min.csv (timestamp_et first). Log: cerbo_logger.log.
"""
from __future__ import annotations

import base64
import csv
import fcntl
import http.cookiejar
import json
import os
import socket
import ssl
import struct
import sys
import time
import urllib.parse
import urllib.request
from datetime import datetime
from zoneinfo import ZoneInfo

BASE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, BASE)
try:
    from rover_logger import load_config_env
    load_config_env(os.path.join(BASE, "config.env"))
except Exception:
    pass

DATA_DIR = os.path.abspath(os.path.expanduser(os.environ.get("ROVER_DATA_DIR") or BASE))
CSV_PATH = os.path.abspath(os.path.expanduser(
    os.environ.get("CERBO_CSV_PATH") or os.path.join(DATA_DIR, "cerbo-1min.csv")))
LOG_PATH = os.path.join(DATA_DIR, "cerbo_logger.log")
CONFIG_PATH = os.path.abspath(os.path.expanduser(
    os.environ.get("CERBO_CONFIG") or os.path.join(BASE, "cerbo_config.json")))
SESSION_PATH = os.path.abspath(os.path.expanduser(
    os.environ.get("CERBO_SESSION") or os.path.join(DATA_DIR, "cerbo_session.json")))
LOCK_PATH = "/tmp/cerbo-logger.lock"
LOG_MAX = 64 * 1024
TZ = ZoneInfo(os.environ.get("ROVER_TZ") or "America/New_York")
LISTEN_S = float(os.environ.get("CERBO_LISTEN_S") or 4.0)

VEBUS_STATE = {
    0: "Off", 1: "Low Power", 2: "Fault", 3: "Bulk", 4: "Absorption", 5: "Float",
    6: "Storage", 7: "Equalize", 8: "Passthru", 9: "Inverting", 10: "PowerAssist",
    11: "Power Supply", 244: "Sustain", 252: "External Control",
}
VEBUS_MODE = {1: "Charger Only", 2: "Inverter Only", 3: "On", 4: "Off"}
RELAY_FUNCTION = {0: "Alarm", 1: "Generator start/stop", 2: "Manual", 3: "Tank pump"}
SYSTEM_STATE = dict(VEBUS_STATE)
SYSTEM_STATE.update({245: "Wakeup", 256: "Discharging", 257: "Sustain", 258: "Recharge",
                     259: "Scheduled recharge"})

HEADER = [
    "timestamp_et",
    "relay1_state", "relay1_label",
    "relay2_state", "relay2_label", "relay2_function", "relay2_function_name", "relay2_polarity",
    "vebus_state", "vebus_state_name", "vebus_mode", "vebus_mode_name",
    "ac_in_v", "ac_in_i", "ac_in_f", "ac_in_p", "ac_in_current_limit_a",
    "ac_out_v", "ac_out_i", "ac_out_f", "ac_out_p",
    "vebus_dc_v", "vebus_dc_i", "vebus_dc_p",
    "vebus_alarm_active", "vebus_alarms",
    "bms_cvl_v", "bms_ccl_a", "bms_dcl_a",
    "bms_allow_to_charge", "bms_allow_to_discharge",
    "bms_soc_pct", "bms_v", "bms_a", "bms_temp_c",
    "bms_alarm_active", "bms_alarms",
    "system_state", "system_state_name",
    "system_charge_disabled", "system_discharge_disabled",
    "system_battery_v", "system_battery_a", "system_battery_soc_pct",
    "system_ac_in_p", "system_ac_consumption_p",
    "topics_seen", "connect_s", "listen_s",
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


def load_cerbo_config():
    cfg = {}
    if os.path.exists(CONFIG_PATH):
        with open(CONFIG_PATH, "r", encoding="utf-8") as f:
            cfg = json.load(f)
    host = (os.environ.get("CERBO_HOST") or cfg.get("host") or "192.168.2.143").strip()
    user = (os.environ.get("CERBO_USERNAME") or cfg.get("username") or "remoteconsole").strip()
    password = os.environ.get("CERBO_PASSWORD") or cfg.get("password") or ""
    portal = (os.environ.get("CERBO_PORTAL_ID") or cfg.get("portal_id") or "").strip().lower()
    if not password or not portal:
        raise RuntimeError("cerbo config missing password or portal id")
    return {"host": host, "username": user, "password": password, "portal_id": portal}


def _ssl_ctx():
    return ssl._create_unverified_context()


def login(cfg):
    ctx = _ssl_ctx()
    cj = http.cookiejar.CookieJar()
    opener = urllib.request.build_opener(
        urllib.request.HTTPSHandler(context=ctx),
        urllib.request.HTTPCookieProcessor(cj),
    )
    data = urllib.parse.urlencode({"username": cfg["username"], "password": cfg["password"]}).encode()
    req = urllib.request.Request(f"https://{cfg['host']}/auth/login.php", data=data, method="POST")
    with opener.open(req, timeout=8) as resp:
        resp.read(64)
        final = resp.geturl()
    cookie = None
    for c in cj:
        if c.name == "VENUS_SESSION_ID" and c.value:
            cookie = c.value
    if not cookie or "login.php" in (final or ""):
        raise RuntimeError("cerbo login failed")
    _save_session(cookie)
    return cookie


def _save_session(cookie):
    try:
        fd = os.open(SESSION_PATH, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w") as f:
            json.dump({"cookie": cookie}, f)
        os.chmod(SESSION_PATH, 0o600)
    except Exception:
        pass


def _load_session():
    try:
        with open(SESSION_PATH, "r", encoding="utf-8") as f:
            cookie = (json.load(f) or {}).get("cookie") or ""
        return cookie or None
    except Exception:
        return None


class AuthError(Exception):
    pass


class WS:
    def __init__(self, host, cookie, timeout=8.0):
        raw = socket.create_connection((host, 443), timeout=timeout)
        self.sock = _ssl_ctx().wrap_socket(raw, server_hostname=host)
        self.sock.settimeout(timeout)
        key = base64.b64encode(os.urandom(16)).decode()
        req = (
            f"GET /websocket-mqtt HTTP/1.1\r\n"
            f"Host: {host}\r\n"
            f"Upgrade: websocket\r\n"
            f"Connection: Upgrade\r\n"
            f"Sec-WebSocket-Key: {key}\r\n"
            f"Sec-WebSocket-Version: 13\r\n"
            f"Sec-WebSocket-Protocol: mqtt\r\n"
            f"Cookie: VENUS_SESSION_ID={cookie}\r\n"
            f"Origin: https://{host}\r\n"
            f"\r\n"
        )
        self.sock.sendall(req.encode())
        buf = b""
        while b"\r\n\r\n" not in buf:
            chunk = self.sock.recv(4096)
            if not chunk:
                raise AuthError("closed during websocket handshake")
            buf += chunk
            if len(buf) > 65536:
                raise RuntimeError("handshake too large")
        head, _, rest = buf.partition(b"\r\n\r\n")
        status = head.split(b"\r\n")[0]
        if b" 101" not in status:
            raise AuthError("websocket handshake failed: " + status.decode(errors="replace"))
        self.buf = bytearray(rest)
        self.closed = False

    def _recv_exact(self, n):
        while len(self.buf) < n:
            chunk = self.sock.recv(65536)
            if not chunk:
                raise RuntimeError("connection closed")
            self.buf += chunk
        out = bytes(self.buf[:n])
        del self.buf[:n]
        return out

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

    def send_bin(self, payload):
        self._send_frame(0x2, payload)

    def recv_message(self):
        parts = []
        while True:
            h = self._recv_exact(2)
            fin = h[0] & 0x80
            opcode = h[0] & 0x0F
            masked = h[1] & 0x80
            n = h[1] & 0x7F
            if n == 126:
                n = struct.unpack("!H", self._recv_exact(2))[0]
            elif n == 127:
                n = struct.unpack("!Q", self._recv_exact(8))[0]
            mask = self._recv_exact(4) if masked else None
            data = self._recv_exact(n) if n else b""
            if mask:
                data = bytes(b ^ mask[i % 4] for i, b in enumerate(data))
            if opcode == 0x9:
                self._send_frame(0xA, data)
                continue
            if opcode == 0xA:
                continue
            if opcode == 0x8:
                self.closed = True
                return None
            parts.append(data)
            if fin:
                return b"".join(parts)

    def close(self):
        try:
            if not self.closed:
                self._send_frame(0x8, struct.pack("!H", 1000))
        except Exception:
            pass
        try:
            self.sock.close()
        except Exception:
            pass


def enc_len(n):
    out = bytearray()
    while True:
        b = n % 128
        n //= 128
        if n:
            b |= 0x80
        out.append(b)
        if not n:
            return bytes(out)


def mqtt_str(s):
    b = s.encode()
    return struct.pack("!H", len(b)) + b


def mqtt_connect(client_id="rv-cerbo-readonly"):
    body = mqtt_str("MQTT") + bytes([4, 0x02, 0, 30]) + mqtt_str(client_id)
    return bytes([0x10]) + enc_len(len(body)) + body


def mqtt_subscribe(packet_id, topic):
    if not topic.startswith("N/") or topic.startswith("W/"):
        raise RuntimeError("refusing subscribe outside N/")
    body = struct.pack("!H", packet_id) + mqtt_str(topic) + bytes([0])
    return bytes([0x82]) + enc_len(len(body)) + body


def mqtt_publish_readonly(topic, payload=b""):
    """Only the Venus read keepalive may be published. Any W/ topic is refused."""
    parts = topic.split("/")
    if len(parts) != 3 or parts[0] != "R" or parts[2] != "keepalive" or not parts[1]:
        raise RuntimeError("refusing MQTT publish")
    if topic.startswith("W/") or "/W/" in topic:
        raise RuntimeError("refusing MQTT write")
    body = mqtt_str(topic) + payload
    return bytes([0x30]) + enc_len(len(body)) + body


def parse_packets(buf):
    packets = []
    i = 0
    while i < len(buf):
        start = i
        b0 = buf[i]
        i += 1
        mul = 1
        rem = 0
        while True:
            if i >= len(buf):
                return packets, buf[start:]
            enc = buf[i]
            i += 1
            rem += (enc & 127) * mul
            mul *= 128
            if enc & 128 == 0:
                break
            if mul > 128 ** 3:
                raise RuntimeError("bad remaining length")
        if i + rem > len(buf):
            return packets, buf[start:]
        packets.append((b0, buf[i:i + rem]))
        i += rem
    return packets, b""


def decode_publish(b0, body):
    if len(body) < 2:
        return None, b""
    tlen = struct.unpack("!H", body[:2])[0]
    topic = body[2:2 + tlen].decode("utf-8", "replace")
    qos = (b0 >> 1) & 3
    idx = 2 + tlen + (2 if qos else 0)
    return topic, body[idx:]


def payload_value(payload):
    try:
        obj = json.loads(payload.decode("utf-8"))
    except Exception:
        return None
    if isinstance(obj, dict) and "value" in obj:
        return obj["value"]
    return obj


def _num(v):
    if v is None:
        return None
    if isinstance(v, bool):
        return 1 if v else 0
    if isinstance(v, (int, float)):
        return v
    try:
        return float(v)
    except (TypeError, ValueError):
        return None


def _fmt_num(v, digits=None):
    if v is None:
        return ""
    if isinstance(v, bool):
        return "1" if v else "0"
    if isinstance(v, float):
        if digits is None:
            if abs(v - round(v)) < 1e-9:
                return str(int(round(v)))
            return f"{v:.3f}".rstrip("0").rstrip(".")
        return f"{v:.{digits}f}"
    return str(v)


def relay_label(state):
    if state is None:
        return ""
    try:
        s = int(state)
    except (TypeError, ValueError):
        return ""
    if s == 1:
        return "Closed"
    if s == 0:
        return "Open"
    return str(s)


def find_instance(topics, service):
    found = set()
    prefix = service + "/"
    for t in topics:
        if t.startswith(prefix):
            rest = t[len(prefix):]
            inst = rest.split("/", 1)[0]
            if inst:
                found.add(inst)
    if not found:
        return None

    def key(x):
        return (0, int(x)) if x.isdigit() else (1, x)
    return sorted(found, key=key)[0]


def collect_alarms(topics, prefix):
    names = []
    active = 0
    seen = False
    for t, v in topics.items():
        if not t.startswith(prefix):
            continue
        # Skip per-phase duplicates when the same alarm exists at the top level? Keep leaf names.
        seen = True
        n = _num(v)
        if n is None:
            continue
        if n != 0:
            active = 1
            names.append(t[len(prefix):].strip("/"))
    if not seen:
        return "", ""
    return str(active), ";".join(sorted(names))


def snapshot_from_topics(topics, portal):
    rel = {}
    head = f"N/{portal}/"
    for t, v in topics.items():
        if t.startswith(head):
            rel[t[len(head):]] = v
        elif not t.startswith("N/"):
            rel[t] = v
    batt = find_instance(rel, "battery")
    vebus = find_instance(rel, "vebus")

    def g(path):
        return rel.get(path)

    r1 = _num(g("system/0/Relay/0/State"))
    r2 = _num(g("system/0/Relay/1/State"))
    r2f = _num(g("settings/0/Settings/Relay/1/Function"))
    r2p = _num(g("settings/0/Settings/Relay/1/Polarity"))
    vs = _num(g(f"vebus/{vebus}/State")) if vebus else None
    vm = _num(g(f"vebus/{vebus}/Mode")) if vebus else None
    ss = _num(g("system/0/SystemState/State"))

    vb_alarm_active, vb_alarms = ("", "")
    if vebus:
        vb_alarm_active, vb_alarms = collect_alarms(rel, f"vebus/{vebus}/Alarms/")
    bms_alarm_active, bms_alarms = ("", "")
    if batt:
        bms_alarm_active, bms_alarms = collect_alarms(rel, f"battery/{batt}/Alarms/")

    allow_c = g(f"battery/{batt}/Io/AllowToCharge") if batt else None
    allow_d = g(f"battery/{batt}/Io/AllowToDischarge") if batt else None

    def vn(path, digits=None):
        return _fmt_num(_num(g(path)), digits)

    row = {
        "relay1_state": _fmt_num(r1),
        "relay1_label": relay_label(r1),
        "relay2_state": _fmt_num(r2),
        "relay2_label": relay_label(r2),
        "relay2_function": _fmt_num(r2f),
        "relay2_function_name": RELAY_FUNCTION.get(int(r2f), "") if r2f is not None else "",
        "relay2_polarity": _fmt_num(r2p),
        "vebus_state": _fmt_num(vs),
        "vebus_state_name": VEBUS_STATE.get(int(vs), str(int(vs))) if vs is not None else "",
        "vebus_mode": _fmt_num(vm),
        "vebus_mode_name": VEBUS_MODE.get(int(vm), str(int(vm))) if vm is not None else "",
        "ac_in_v": vn(f"vebus/{vebus}/Ac/ActiveIn/L1/V", 2) if vebus else "",
        "ac_in_i": vn(f"vebus/{vebus}/Ac/ActiveIn/L1/I", 2) if vebus else "",
        "ac_in_f": vn(f"vebus/{vebus}/Ac/ActiveIn/L1/F", 2) if vebus else "",
        "ac_in_p": vn(f"vebus/{vebus}/Ac/ActiveIn/L1/P", 0) if vebus else "",
        "ac_in_current_limit_a": vn(f"vebus/{vebus}/Ac/ActiveIn/CurrentLimit", 1) if vebus else "",
        "ac_out_v": vn(f"vebus/{vebus}/Ac/Out/L1/V", 2) if vebus else "",
        "ac_out_i": vn(f"vebus/{vebus}/Ac/Out/L1/I", 2) if vebus else "",
        "ac_out_f": vn(f"vebus/{vebus}/Ac/Out/L1/F", 2) if vebus else "",
        "ac_out_p": vn(f"vebus/{vebus}/Ac/Out/L1/P", 0) if vebus else "",
        "vebus_dc_v": vn(f"vebus/{vebus}/Dc/0/Voltage", 2) if vebus else "",
        "vebus_dc_i": vn(f"vebus/{vebus}/Dc/0/Current", 2) if vebus else "",
        "vebus_dc_p": vn(f"vebus/{vebus}/Dc/0/Power", 0) if vebus else "",
        "vebus_alarm_active": vb_alarm_active,
        "vebus_alarms": vb_alarms,
        "bms_cvl_v": vn(f"battery/{batt}/Info/MaxChargeVoltage", 2) if batt else "",
        "bms_ccl_a": vn(f"battery/{batt}/Info/MaxChargeCurrent", 1) if batt else "",
        "bms_dcl_a": vn(f"battery/{batt}/Info/MaxDischargeCurrent", 1) if batt else "",
        "bms_allow_to_charge": "" if allow_c is None else _fmt_num(_num(allow_c)),
        "bms_allow_to_discharge": "" if allow_d is None else _fmt_num(_num(allow_d)),
        "bms_soc_pct": vn(f"battery/{batt}/Soc", 1) if batt else "",
        "bms_v": vn(f"battery/{batt}/Dc/0/Voltage", 2) if batt else "",
        "bms_a": vn(f"battery/{batt}/Dc/0/Current", 2) if batt else "",
        "bms_temp_c": vn(f"battery/{batt}/Dc/0/Temperature", 1) if batt else "",
        "bms_alarm_active": bms_alarm_active,
        "bms_alarms": bms_alarms,
        "system_state": _fmt_num(ss),
        "system_state_name": SYSTEM_STATE.get(int(ss), str(int(ss))) if ss is not None else "",
        "system_charge_disabled": vn("system/0/SystemState/ChargeDisabled"),
        "system_discharge_disabled": vn("system/0/SystemState/DischargeDisabled"),
        "system_battery_v": vn("system/0/Dc/Battery/Voltage", 2),
        "system_battery_a": vn("system/0/Dc/Battery/Current", 2),
        "system_battery_soc_pct": vn("system/0/Dc/Battery/Soc", 1),
        "system_ac_in_p": vn("system/0/Ac/ActiveIn/L1/Power", 0),
        "system_ac_consumption_p": vn("system/0/Ac/Consumption/L1/Power", 0),
        "topics_seen": str(len(rel)),
    }
    return row


def read_cerbo(cfg):
    portal = cfg["portal_id"]
    cookie = _load_session()
    logged_in = False
    if not cookie:
        cookie = login(cfg)
        logged_in = True
    t0 = time.time()
    try:
        ws = WS(cfg["host"], cookie)
    except AuthError:
        if logged_in:
            raise
        cookie = login(cfg)
        ws = WS(cfg["host"], cookie)
    connect_s = time.time() - t0
    topics = {}
    mqtt_buf = b""
    completed = False
    tl = time.time()
    try:
        ws.send_bin(mqtt_connect())
        while True:
            now = time.time()
            if now - tl >= LISTEN_S:
                break
            if completed and now - tl >= 0.3:
                break
            ws.sock.settimeout(max(0.2, LISTEN_S - (now - tl)))
            try:
                msg = ws.recv_message()
            except socket.timeout:
                break
            if msg is None:
                break
            mqtt_buf += msg
            packets, mqtt_buf = parse_packets(mqtt_buf)
            for b0, body in packets:
                ptype = b0 >> 4
                if ptype == 2:
                    if len(body) >= 2 and body[1] != 0:
                        raise RuntimeError("MQTT connect refused")
                    ws.send_bin(mqtt_subscribe(1, f"N/{portal}/#"))
                elif ptype == 9:
                    ws.send_bin(mqtt_publish_readonly(f"R/{portal}/keepalive", b""))
                elif ptype == 3:
                    topic, payload = decode_publish(b0, body)
                    if not topic:
                        continue
                    if topic.endswith("/full_publish_completed"):
                        completed = True
                    topics[topic] = payload_value(payload)
    finally:
        ws.close()
    listen_s = time.time() - tl
    return topics, connect_s, listen_s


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
        log("skip: previous cerbo_logger run still active")
        return 0
    try:
        cfg = load_cerbo_config()
    except Exception as e:
        log(f"error: config: {type(e).__name__}")
        return 1
    try:
        topics, connect_s, listen_s = read_cerbo(cfg)
    except Exception as e:
        log(f"error: {type(e).__name__}")
        return 1
    if not topics:
        log("error: no MQTT values received")
        return 1
    fields = snapshot_from_topics(topics, cfg["portal_id"])
    if not fields.get("relay2_state") and not fields.get("vebus_state") and not fields.get("bms_v"):
        log(f"error: expected Cerbo values missing (topics {fields.get('topics_seen')})")
        return 1
    now = datetime.now(TZ).strftime("%Y-%m-%d %H:%M:%S")
    fields["timestamp_et"] = now
    fields["connect_s"] = f"{connect_s:.2f}"
    fields["listen_s"] = f"{listen_s:.2f}"
    append_row([fields.get(h, "") for h in HEADER])
    log(
        f"ok: relay2={fields.get('relay2_label') or fields.get('relay2_state')} "
        f"vebus={fields.get('vebus_state_name')} mode={fields.get('vebus_mode_name')} "
        f"cvl={fields.get('bms_cvl_v')} ccl={fields.get('bms_ccl_a')} "
        f"topics={fields.get('topics_seen')} connect {connect_s:.2f}s listen {listen_s:.2f}s"
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())
