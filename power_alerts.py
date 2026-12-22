#!/usr/bin/env python3
"""Read-only power-source push alerts for the RV via ntfy.

Reads the latest rows of the three local 1-minute CSV logs (garmin, bms,
rover) and sends an ntfy push when shore power, or non-shore / non-solar
(alternator / aux) charging, comes online or goes offline.

It never connects to Garmin, the BMS, the Rover or Homebridge, and never
writes any of their files. The private ntfy topic lives only in the local
ntfy_config.json (chmod 600), which is gitignored.

Usage:
  power_alerts.py          evaluate the latest readings (run every minute)
  power_alerts.py --test   send one live-status test notification
  power_alerts.py --dry-run  evaluate and print, but send nothing / save nothing
"""
import csv
import datetime as dt
import fcntl
import json
import os
import sys
import tempfile
import urllib.error
import urllib.request

BASE = os.path.dirname(os.path.abspath(__file__))
CONFIG = os.path.join(BASE, "ntfy_config.json")
STATE = os.path.join(BASE, "power_alerts_state.json")
LOCK = os.path.join(BASE, ".power_alerts.lock")
LOGS = {
    "garmin": os.path.join(BASE, "garmin-1min.csv"),
    "bms": os.path.join(BASE, "bms-1min.csv"),
    "rover": os.path.join(BASE, "rover-1min.csv"),
}
DASHBOARD_URL = "http://homebridge.tail21e88.ts.net:8582/"
FRESH_S = 5 * 60
TS_FMT = "%Y-%m-%d %H:%M:%S"

# Alternator / aux (non-shore, non-solar) charging thresholds, in amps of
# net battery current after subtracting the Rover's solar charging current.
ALT_ON_A = 5.0          # net charging at/above this counts as aux charging
ALT_ON_BIG_A = 15.0     # at/above this, trigger on the first sample
ALT_ON_SAMPLES = 2      # 5-15 A must hold for this many consecutive samples
ALT_OFF_A = 1.0         # net charging at/below this counts as stopped
ALT_OFF_SAMPLES = 2
ALT_OFF_DISCHARGE_A = -0.5  # discharging at/below this: stopped immediately


def now_et():
    return dt.datetime.now()


def log(msg):
    print("[%s] %s" % (now_et().strftime(TS_FMT), msg), flush=True)


def num(v):
    if v is None:
        return None
    v = str(v).strip()
    if v == "":
        return None
    try:
        return float(v)
    except ValueError:
        return None


def absn(v):
    return None if v is None else abs(v)


def fmt(v, unit="", digits=1, signed=False):
    if v is None:
        return "n/a"
    s = ("%+." if signed else "%.") + str(digits) + "f"
    return (s % v) + unit


def tail_rows(path, max_bytes=65536):
    """Return the last rows of a CSV as dicts (oldest first)."""
    try:
        with open(path, "rb") as f:
            f.seek(0, os.SEEK_END)
            size = f.tell()
            f.seek(max(0, size - max_bytes))
            data = f.read().decode("utf-8", "replace")
        with open(path, "r", newline="") as f:
            header = f.readline().strip()
    except OSError:
        return []
    lines = data.splitlines()
    if size > max_bytes and lines:
        lines = lines[1:]  # first line may be partial
    rows = []
    for line in lines:
        if not line.strip() or line.strip() == header:
            continue
        rows.append(line)
    if not rows:
        return []
    reader = csv.DictReader([header] + rows)
    out = []
    for r in reader:
        try:
            r["_t"] = dt.datetime.strptime(r.get("timestamp_et", "").strip(), TS_FMT)
        except (ValueError, AttributeError):
            continue
        out.append(r)
    return out


def latest_fresh(name, now):
    rows = tail_rows(LOGS[name])
    if not rows:
        return None, None
    r = rows[-1]
    age = (now - r["_t"]).total_seconds()
    if age > FRESH_S or age < -120:
        return None, r
    return r, r


def load_config():
    try:
        with open(CONFIG) as f:
            cfg = json.load(f)
    except (OSError, ValueError) as e:
        log("config missing/unreadable (%s); nothing sent" % e.__class__.__name__)
        return None
    if not cfg.get("url"):
        log("config has no url; nothing sent")
        return None
    return cfg


def send_ntfy(cfg, title, body, tags, priority=None, dry=False):
    if dry:
        log("DRY-RUN would send: %s | %s" % (title, body.replace("\n", " / ")))
        return True
    if not cfg or not cfg.get("enabled", True):
        log("alerts disabled; not sending: %s" % title)
        return False
    headers = {
        "Title": title,
        "Click": DASHBOARD_URL,
        "Tags": tags,
        "Content-Type": "text/plain; charset=utf-8",
    }
    if priority:
        headers["Priority"] = priority
    if cfg.get("token"):
        headers["Authorization"] = "Bearer " + cfg["token"]
    req = urllib.request.Request(cfg["url"], data=body.encode("utf-8"),
                                 headers=headers, method="POST")
    try:
        with urllib.request.urlopen(req, timeout=10) as resp:
            code = resp.status
    except urllib.error.HTTPError as e:
        code = e.code
    except Exception as e:  # network error
        log("ntfy send failed for '%s': %s" % (title, e.__class__.__name__))
        return False
    log("ntfy '%s' -> HTTP %s" % (title, code))
    return 200 <= code < 300


def load_state():
    try:
        with open(STATE) as f:
            return json.load(f)
    except (OSError, ValueError):
        return None


def save_state(st):
    fd, tmp = tempfile.mkstemp(dir=BASE, prefix=".power_alerts_state.", suffix=".tmp")
    with os.fdopen(fd, "w") as f:
        json.dump(st, f, indent=2, sort_keys=True)
        f.write("\n")
    os.chmod(tmp, 0o600)
    os.replace(tmp, STATE)


class Snap:
    """Latest fresh readings from the three logs."""

    def __init__(self):
        self.now = now_et()
        self.g, self.g_last = latest_fresh("garmin", self.now)
        self.b, self.b_last = latest_fresh("bms", self.now)
        self.r, self.r_last = latest_fresh("rover", self.now)

    # Garmin
    @property
    def shore(self):
        if not self.g:
            return None
        v = num(self.g.get("shore_connected"))
        return None if v is None else v >= 0.5

    @property
    def rpm_running(self):
        if not self.g:
            return False
        return num(self.g.get("engine_rpm_available")) == 1 and (num(self.g.get("engine_rpm")) or 0) > 0

    def gnum(self, k):
        return num(self.g.get(k)) if self.g else None

    # BMS
    @property
    def bms_a(self):
        return num(self.b.get("current_a")) if self.b else None

    @property
    def pack_v(self):
        v = num(self.b.get("pack_v")) if self.b else None
        return v if v is not None else self.gnum("house_v")

    @property
    def soc(self):
        v = num(self.b.get("soc_pct")) if self.b else None
        return v if v is not None else self.gnum("house_soc_pct")

    # Rover solar
    @property
    def solar_a(self):
        """Solar charging amps into the battery, from the Rover."""
        if self.r:
            a = num(self.r.get("charge_a"))  # Rover battery charging current
            if a is not None:
                return max(0.0, a)
            pv = num(self.r.get("pv_w"))
            if pv is not None and self.pack_v:
                return max(0.0, pv / self.pack_v)
        return None

    @property
    def net_a(self):
        """BMS current minus solar charging current (None if unknown)."""
        if self.bms_a is None or self.solar_a is None:
            return None
        return self.bms_a - self.solar_a

    @property
    def bms_ts(self):
        return self.b["_t"].strftime(TS_FMT) if self.b else None

    def stamp(self):
        return self.now.strftime("%a %b %-d, %-I:%M %p") + " ET"


def battery_line(s):
    return "Battery: %s SOC, %s" % (fmt(s.soc, "%", 0), fmt(s.pack_v, " V", 1))


def shore_online_msg(s, alt_was_on):
    lines = [
        "Shore: %s, %s, %s (ATS)" % (fmt(s.gnum("shore_v"), " V"), fmt(s.gnum("shore_a"), " A"),
                                     fmt(s.gnum("shore_w"), " W", 0)),
        "Charger AC input: %s" % fmt(s.gnum("ac_input_w"), " W", 0),
        battery_line(s),
    ]
    if alt_was_on:
        lines.append("(Alternator/aux charging stopped or handed off to shore.)")
    lines.append(s.stamp())
    return "\n".join(lines)


def shore_offline_msg(s):
    net = s.bms_a
    return "\n".join([
        battery_line(s) + (", %s" % fmt(net, " A", 1, signed=True) if net is not None else ""),
        "AC load: %s, DC load: %s" % (fmt(absn(s.gnum("ac_load_w")), " W", 0), fmt(absn(s.gnum("dc_load_w")), " W", 0)),
        s.stamp(),
    ])


def alt_online_msg(s):
    net = s.net_a
    w = net * s.pack_v if (net is not None and s.pack_v) else None
    lines = [
        "Net non-solar charge: %s%s" % (fmt(net, " A", 1, signed=True),
                                        " (%s)" % fmt(w, " W", 0) if w is not None else ""),
        "Battery total: %s, solar from Rover: %s" % (fmt(s.bms_a, " A", 1, signed=True),
                                                    fmt(s.solar_a, " A", 1)),
        battery_line(s),
    ]
    if s.rpm_running:
        lines.append("Engine RPM: %s" % fmt(s.gnum("engine_rpm"), "", 0))
    lines.append(s.stamp())
    return "\n".join(lines)


def alt_offline_msg(s):
    return "\n".join([
        "Net non-solar: %s (battery %s, solar %s)" % (fmt(s.net_a, " A", 1, signed=True),
                                                    fmt(s.bms_a, " A", 1, signed=True),
                                                    fmt(s.solar_a, " A", 1)),
        battery_line(s),
        s.stamp(),
    ])


def evaluate(cfg, dry=False):
    s = Snap()
    st = load_state()
    shore = s.shore

    if st is None:
        if shore is None:
            log("first run: no fresh Garmin row; waiting to seed state")
            return 0
        alt_on = False
        net = s.net_a
        if shore is False and net is not None and (net >= ALT_ON_BIG_A or (net >= ALT_ON_A and s.bms_a >= ALT_ON_A)):
            alt_on = True
        st = {
            "shore_online": shore,
            "alternator_online": alt_on,
            "alt_on_count": 0,
            "alt_off_count": 0,
            "last_bms_ts": s.bms_ts,
            "seeded_et": s.now.strftime(TS_FMT),
            "updated_et": s.now.strftime(TS_FMT),
        }
        if not dry:
            save_state(st)
        log("seeded state (no alert): shore_online=%s alternator_online=%s net_a=%s" % (shore, alt_on, fmt(net, signed=True)))
        return 0

    alerts = []  # (title, body, tags, priority)

    # ---- Shore power (Garmin shore_connected) ----
    if shore is not None and shore != bool(st.get("shore_online")):
        if shore:
            alerts.append(("Shore Power Online", shore_online_msg(s, bool(st.get("alternator_online"))),
                           "electric_plug", None))
        else:
            alerts.append(("Shore Power Offline", shore_offline_msg(s), "electric_plug,warning", "high"))
        st["shore_online"] = shore

    # ---- Alternator / aux charging (non-shore, non-solar) ----
    new_bms = s.bms_ts is not None and s.bms_ts != st.get("last_bms_ts")
    net = s.net_a
    alt_on = bool(st.get("alternator_online"))
    if shore is True:
        # On shore: shore charging is covered by the shore alert.
        if alt_on:
            log("alternator/aux charging cleared because shore power is connected (covered by shore alert)")
        st["alternator_online"] = False
        st["alt_on_count"] = 0
        st["alt_off_count"] = 0
    elif shore is False and new_bms and net is not None:
        if not alt_on:
            charging = net >= ALT_ON_A or (s.rpm_running and net > ALT_OFF_A)
            if charging:
                st["alt_on_count"] = int(st.get("alt_on_count", 0)) + 1
            else:
                st["alt_on_count"] = 0
            if charging and (net >= ALT_ON_BIG_A or st["alt_on_count"] >= ALT_ON_SAMPLES):
                st["alternator_online"] = True
                st["alt_on_count"] = 0
                alerts.append(("Alternator / Aux Charging Online", alt_online_msg(s), "car", None))
        else:
            if net <= ALT_OFF_DISCHARGE_A:
                stopped = True
            elif net <= ALT_OFF_A and not s.rpm_running:
                st["alt_off_count"] = int(st.get("alt_off_count", 0)) + 1
                stopped = st["alt_off_count"] >= ALT_OFF_SAMPLES
            else:
                st["alt_off_count"] = 0
                stopped = False
            if stopped:
                st["alternator_online"] = False
                st["alt_off_count"] = 0
                alerts.append(("Alternator / Aux Charging Offline", alt_offline_msg(s), "car,warning", None))
    if new_bms:
        st["last_bms_ts"] = s.bms_ts

    ok_all = True
    for title, body, tags, prio in alerts:
        ok_all = send_ntfy(cfg, title, body, tags, prio, dry=dry) and ok_all

    st["updated_et"] = s.now.strftime(TS_FMT)
    st["last_seen"] = {
        "shore": shore,
        "net_a": None if net is None else round(net, 2),
        "bms_a": s.bms_a,
        "solar_a": s.solar_a,
        "fresh": {"garmin": bool(s.g), "bms": bool(s.b), "rover": bool(s.r)},
    }
    if not dry:
        save_state(st)
    if not alerts:
        log("ok: shore=%s alternator=%s net_a=%s fresh g/b/r=%s/%s/%s" % (
            shore, st.get("alternator_online"), fmt(net, signed=True),
            int(bool(s.g)), int(bool(s.b)), int(bool(s.r))))
    return 0 if ok_all else 1


def test(cfg):
    s = Snap()
    shore = s.shore
    if shore is None:
        shore_txt = "Shore: unknown (no fresh Garmin reading)"
    elif shore:
        shore_txt = "Shore: ONLINE, %s, %s, %s (charger AC in %s)" % (
            fmt(s.gnum("shore_v"), " V"), fmt(s.gnum("shore_a"), " A"),
            fmt(s.gnum("shore_w"), " W", 0), fmt(s.gnum("ac_input_w"), " W", 0))
    else:
        shore_txt = "Shore: offline"
    body = "\n".join([
        shore_txt,
        battery_line(s) + (", %s" % fmt(s.bms_a, " A", 1, signed=True) if s.bms_a is not None else ""),
        "Alerts on: Shore Power Online/Offline, Alternator/Aux Charging Online/Offline (solar excluded).",
        "Tap to open the RV Power Logger dashboard.",
        s.stamp(),
    ])
    return 0 if send_ntfy(cfg, "RV Power Alerts Active", body, "white_check_mark") else 1


def main():
    args = sys.argv[1:]
    dry = "--dry-run" in args
    cfg = load_config()
    if "--test" in args:
        return test(cfg)
    lockf = open(LOCK, "w")
    try:
        fcntl.flock(lockf, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        log("another run is in progress; skipping")
        return 0
    return evaluate(cfg, dry=dry)


if __name__ == "__main__":
    sys.exit(main())
