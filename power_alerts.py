#!/usr/bin/env python3
"""Read-only power-source push alerts for the RV via ntfy.

Reads the latest rows of the local 1-minute CSV logs (garmin, bms, rover,
cerbo) and sends an ntfy push when shore power, or non-shore / non-solar
(alternator / aux) charging, comes online or goes offline. It also alerts on
BMS charge disabling / resuming, BMS alarms, and a full battery.

It never connects to Garmin, the BMS, the Rover or Homebridge, and never
writes any of their files. The private ntfy topic lives only in the local
ntfy_config.json (chmod 600), which is gitignored.

Usage:
  power_alerts.py          evaluate the latest readings (run every minute)
  power_alerts.py --test   send one live-status test notification
  power_alerts.py --dry-run  evaluate and print, but send nothing / save nothing
"""
import csv
from concurrent.futures import ThreadPoolExecutor
import datetime as dt
import fcntl
import json
import math
import os
import sys
import tempfile
import urllib.error
import urllib.request

BASE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, BASE)
import csv_durable  # noqa: E402  (tolerant CSV reading)
import local_tz  # noqa: E402  (van-local display zone from GPS)
CONFIG = os.path.join(BASE, "ntfy_config.json")
STATE = os.path.join(BASE, "power_alerts_state.json")
LOCK = os.path.join(BASE, ".power_alerts.lock")
LOGS = {
    "garmin": os.path.join(BASE, "garmin-1min.csv"),
    "bms": os.path.join(BASE, "bms-1min.csv"),
    "rover": os.path.join(BASE, "rover-1min.csv"),
    "cerbo": os.path.join(BASE, "cerbo-1min.csv"),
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
ALT_ON_ENGINE_A = 3.0   # with the engine running (Garmin RPM > 0), +3 A is enough
# If both BMS and Garmin currents are fresh, use the BMS unless it missed the
# current minute's row while Garmin has one, or its latest row is older than
# Garmin's latest row by more than this (BMS samples missed, e.g. its BLE
# link is busy with a phone app).
BMS_LAG_S = 90
RPM_SCALED_MIN = 50000  # Garmin raw RPM at/above this is rpm x 1000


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
            data = csv_durable.clean_bytes(f.read()).decode("utf-8", "replace")
        with open(path, "rb") as f:
            header = csv_durable.clean_bytes(f.readline()).decode("utf-8", "replace").strip()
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
    for r in csv_durable.safe_rows(reader):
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
    """Latest fresh readings from the logs."""

    def __init__(self):
        self.now = now_et()
        self.g, self.g_last = latest_fresh("garmin", self.now)
        self.b, self.b_last = latest_fresh("bms", self.now)
        self.r, self.r_last = latest_fresh("rover", self.now)
        if "cerbo" in LOGS:
            self.c, self.c_last = latest_fresh("cerbo", self.now)
        else:
            self.c, self.c_last = None, None

    # Garmin
    @property
    def shore(self):
        if not self.g:
            return None
        v = num(self.g.get("shore_connected"))
        return None if v is None else v >= 0.5

    @property
    def engine_rpm(self):
        """Engine RPM from Garmin (None if not available). Raw values are x1000."""
        if not self.g or num(self.g.get("engine_rpm_available")) != 1:
            return None
        raw = num(self.g.get("engine_rpm"))
        if raw is None:
            return None
        return raw / 1000.0 if raw >= RPM_SCALED_MIN else raw

    @property
    def rpm_running(self):
        rpm = self.engine_rpm
        return rpm is not None and rpm > 0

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
    def solar_txt(self):
        """Solar amps for alert text; '0.0 A (Rover unavailable)' when assumed zero."""
        if self.solar_a is None:
            return "0.0 A (Rover unavailable)"
        return fmt(self.solar_a, " A", 1)

    @property
    def garmin_a(self):
        """House battery current from Garmin (positive = charging)."""
        if not self.g:
            return None
        for k in ("house_i_a", "house_a"):
            v = num(self.g.get(k))
            if v is not None:
                return v
        return None

    @property
    def charge(self):
        """(current_a, source, row_timestamp) used for alternator detection.

        BMS is primary while its latest row is fresh and roughly as recent as
        Garmin's; otherwise Garmin house current is the automatic fallback.
        """
        b_ok = self.b is not None and self.bms_a is not None
        g_ok = self.g is not None and self.garmin_a is not None
        if b_ok and g_ok:
            # The BMS normally writes its row (:17-:21) before this check runs
            # (:21). If the BMS has no row for the current minute but Garmin
            # does, the BMS missed this minute (e.g. phone app holding its BLE
            # link), so use Garmin right away instead of a stale BMS value.
            minute = self.now.replace(second=0, microsecond=0)
            b_missed = self.b["_t"] < minute and self.g["_t"] >= minute
            lag = (self.g["_t"] - self.b["_t"]).total_seconds()
            if b_missed or lag > BMS_LAG_S:
                return self.garmin_a, "Garmin", self.g["_t"]
            return self.bms_a, "BMS", self.b["_t"]
        if b_ok:
            return self.bms_a, "BMS", self.b["_t"]
        if g_ok:
            return self.garmin_a, "Garmin", self.g["_t"]
        return None, None, None

    @property
    def charge_a(self):
        return self.charge[0]

    @property
    def charge_src(self):
        return self.charge[1]

    @property
    def net_a(self):
        """Battery charge current (BMS or Garmin fallback) minus solar charging current."""
        c = self.charge_a
        if c is None:
            return None
        # If the Rover log is stale or missing (e.g. the BT-2 did not respond,
        # "BT-2 not found"), treat solar as 0 A instead of leaving net_a unknown,
        # which used to suppress the alternator/aux alerts.
        solar = self.solar_a
        if solar is None:
            solar = 0.0
        return c - solar

    @property
    def sample_ts(self):
        t = self.charge[2]
        return t.strftime(TS_FMT) if t else None

    @property
    def bms_ts(self):
        return self.b["_t"].strftime(TS_FMT) if self.b else None

    def stamp(self):
        # Alert text uses the van's local zone. Log files and CSV stamps stay ET.
        return local_tz.format_alert_stamp(self.now)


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
    net = s.charge_a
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
        "Battery total: %s, solar from Rover: %s" % (fmt(s.charge_a, " A", 1, signed=True),
                                                    s.solar_txt),
        battery_line(s),
        "Current source: %s%s" % (s.charge_src or "n/a",
                                  " (BMS unavailable)" if s.charge_src == "Garmin" and not s.b else ""),
    ]
    if s.rpm_running:
        lines.append("Engine RPM: %s" % fmt(s.engine_rpm, "", 0))
    lines.append(s.stamp())
    return "\n".join(lines)


def alt_offline_msg(s):
    lines = [
        "Net non-solar: %s (battery %s, solar %s)" % (fmt(s.net_a, " A", 1, signed=True),
                                                    fmt(s.charge_a, " A", 1, signed=True),
                                                    s.solar_txt),
        battery_line(s),
        "Current source: %s%s" % (s.charge_src or "n/a",
                                  " (BMS unavailable)" if s.charge_src == "Garmin" and not s.b else ""),
    ]
    if s.rpm_running:
        lines.append("Engine RPM: %s" % fmt(s.engine_rpm, "", 0))
    lines.append(s.stamp())
    return "\n".join(lines)


# Lithionics fault / cutoff flags from bms_logger.STATUS_BITS. Other flags are
# informational (AUX Contacts State, AC Power Present, reserve states, etc.).
# "Charge Disable State" has its own BMS Charging Disabled / Resumed alerts.
BMS_FAULT_FLAGS = (
    "High Voltage State",
    "OptoLoop Cell Loop open",
    "Low Voltage State",
    "Battery Protection State",
    "AUX Contacts Error",
    "Pre-charge Error",
    "Contactor Flutter",
    "TSM Charger Error",
    "External Temp Sensor Error",
    "High Temperature State",
    "Low Temperature State",
    "Overcurrent State",
)
BATTERY_FULL_RESET_SOC = 95.0


def text_of(row, key):
    if not row:
        return ""
    v = row.get(key)
    return "" if v is None else str(v).strip()


def finite(row, key):
    v = num(text_of(row, key))
    if v is None or not math.isfinite(v):
        return None
    return v


def binary(row, key):
    v = finite(row, key)
    if v == 1:
        return True
    if v == 0:
        return False
    return None


def bms_flags(row):
    return [x.strip() for x in text_of(row, "status_flags").split(";") if x.strip()]


def bms_faults(row):
    faults = {f.lower() for f in BMS_FAULT_FLAGS}
    return [f for f in bms_flags(row) if f.lower() in faults]


def charge_signals(s):
    b, c = s.b, s.c
    allow = None
    if c is not None and "bms_allow_to_charge" in c and c.get("bms_allow_to_charge") is not None:
        # This Lithionics BMS normally leaves Allow-to-Charge blank.
        v = text_of(c, "bms_allow_to_charge")
        if v == "0":
            allow = True
        elif v in ("", "1"):
            allow = False
    return {
        "BMS charge_disabled=1": binary(b, "charge_disabled"),
        "Cerbo system_charge_disabled=1": binary(c, "system_charge_disabled"),
        "Cerbo bms_allow_to_charge=0": allow,
    }


def alarm_signals(s):
    b, c = s.b, s.c
    bms_alarm = None
    if b is not None and b.get("status_flags") is not None:
        bms_alarm = ["BMS: " + f for f in bms_faults(b)]
    cerbo_alarm = None
    active = binary(c, "bms_alarm_active")
    if active is not None:
        names = [x.strip() for x in text_of(c, "bms_alarms").split(";") if x.strip()]
        cerbo_alarm = ["Cerbo: " + n for n in (names or ["BMS alarm"])] if active else []
    return {"bms": bms_alarm, "cerbo": cerbo_alarm}


def full_soc(s):
    """Use fresh BMS SOC, falling back to fresh Cerbo SOC only if needed."""
    v = finite(s.b, "soc_pct")
    if v is not None:
        return v, "BMS"
    v = finite(s.c, "bms_soc_pct")
    if v is not None:
        return v, "Cerbo"
    return None, None


def bms_context(s, include_flags=True):
    b, c = s.b, s.c

    def pick(bk, ck):
        v = finite(b, bk)
        return v if v is not None else finite(c, ck)

    soc, _ = full_soc(s)
    parts = ["SOC %s" % fmt(soc, "%", 0),
             fmt(pick("pack_v", "bms_v"), " V", 1),
             fmt(pick("current_a", "bms_a"), " A", 1, signed=True)]
    lines = ["Battery: " + ", ".join(parts)]
    cell = finite(b, "cell_max_v")
    if cell is not None:
        lines[0] += ", peak cell " + fmt(cell, " V", 3)
    if include_flags:
        flags = bms_flags(b)
        if flags:
            lines.append("BMS status: " + "; ".join(flags))
    return lines


def update_condition(st, key, signals, on, off, context, s):
    """Track each source's last fresh value. Stale/missing sources cannot
    trigger an alert or clear a condition that they previously reported."""
    sources_key = key + "_sources"
    previous = dict(st.get(sources_key) or {})

    if key not in st:
        known = {k: v for k, v in signals.items() if v is not None}
        if known:
            st[sources_key] = known
            st[key] = any(bool(v) for v in known.values())
            st[key + "_details"] = flatten(known)
            log("seeded %s=%s (no alert)" % (key, st[key]))
        return None

    current = dict(previous)
    for k, v in signals.items():
        if v is not None:
            current[k] = v

    st[sources_key] = current
    active = any(bool(v) for v in current.values())
    was = bool(st.get(key))
    details = flatten(current)

    if active == was:
        if active:
            st[key + "_details"] = details
        return None

    title, label, tags, prio = on if active else off
    shown = details if active else list(st.get(key + "_details") or [])
    lines = []
    if shown:
        lines.append(("%s: " % label) + "; ".join(shown))
    lines.extend(context)
    lines.append(s.stamp())
    if active:
        st[key + "_details"] = details
    else:
        st[key + "_details"] = []
    st[key] = True if active else False
    return (title, "\n".join(lines), tags, prio)


def flatten(signals):
    out = []
    for k, v in signals.items():
        if isinstance(v, list):
            out.extend(v)
        elif v:
            out.append(k)
    return out


def evaluate_bms(s, st):
    alerts = []
    charge = update_condition(
        st, "bms_charge_disabled", charge_signals(s),
        ("BMS Charging Disabled", "Source", "warning,battery", "high"),
        ("BMS Charging Resumed", "Previously disabled by", "white_check_mark,battery", None),
        bms_context(s), s)
    if charge:
        alerts.append(charge)

    alarm = update_condition(
        st, "bms_alarm_active", alarm_signals(s),
        ("BMS Alarm Active", "Alarms", "warning,rotating_light", "high"),
        ("BMS Alarm Cleared", "Cleared alarms", "white_check_mark,battery", None),
        bms_context(s, include_flags=False), s)
    if alarm:
        alerts.append(alarm)

    soc, src = full_soc(s)
    if soc is not None:
        if "battery_full_notified" not in st:
            st["battery_full_notified"] = soc >= 100
            log("seeded battery_full_notified=%s (no alert)" % st["battery_full_notified"])
        elif st["battery_full_notified"]:
            if soc <= BATTERY_FULL_RESET_SOC:
                st["battery_full_notified"] = False
        elif soc >= 100:
            st["battery_full_notified"] = True
            lines = bms_context(s, include_flags=False)
            lines.append("Source: " + src)
            lines.append(s.stamp())
            alerts.append(("Battery Full (100%)", "\n".join(lines),
                           "battery,white_check_mark", None))
    return alerts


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
        if shore is False and net is not None and (
                net >= ALT_ON_BIG_A or net >= ALT_ON_A or (s.rpm_running and net >= ALT_ON_ENGINE_A)):
            alt_on = True
        st = {
            "shore_online": shore,
            "alternator_online": alt_on,
            "alt_on_count": 0,
            "alt_off_count": 0,
            "last_bms_ts": s.bms_ts,
            "last_sample_ts": s.sample_ts,
            "seeded_et": s.now.strftime(TS_FMT),
            "updated_et": s.now.strftime(TS_FMT),
        }
        evaluate_bms(s, st)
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
    # A new sample = a new row from whichever current source is in use
    # (BMS normally, Garmin house current when the BMS logger misses rows).
    last_sample = st.get("last_sample_ts", st.get("last_bms_ts"))
    new_sample = s.sample_ts is not None and s.sample_ts != last_sample
    net = s.net_a
    alt_on = bool(st.get("alternator_online"))
    if shore is True:
        # On shore: shore charging is covered by the shore alert.
        if alt_on:
            log("alternator/aux charging cleared because shore power is connected (covered by shore alert)")
        st["alternator_online"] = False
        st["alt_on_count"] = 0
        st["alt_off_count"] = 0
    elif shore is False and new_sample and net is not None:
        if not alt_on:
            charging = net >= ALT_ON_A or (s.rpm_running and net >= ALT_ON_ENGINE_A)
            if charging:
                st["alt_on_count"] = int(st.get("alt_on_count", 0)) + 1
            else:
                st["alt_on_count"] = 0
            if charging and (net >= ALT_ON_BIG_A or (s.rpm_running and net >= ALT_ON_ENGINE_A)
                             or st["alt_on_count"] >= ALT_ON_SAMPLES):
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
    if new_sample:
        st["last_sample_ts"] = s.sample_ts
    if s.bms_ts is not None:
        st["last_bms_ts"] = s.bms_ts

    alerts.extend(evaluate_bms(s, st))

    # Several BMS notifications can coincide (for example, a full battery
    # and a charge cutoff). Send simultaneous pushes in parallel so the
    # one-minute cron job's 20-second timeout is less likely to expire
    # before the state is saved.
    ok_all = True
    if len(alerts) > 1 and not dry:
        with ThreadPoolExecutor(max_workers=len(alerts)) as pool:
            results = list(pool.map(
                lambda a: send_ntfy(cfg, a[0], a[1], a[2], a[3], dry=False), alerts))
        ok_all = all(results)
    else:
        for title, body, tags, prio in alerts:
            ok_all = send_ntfy(cfg, title, body, tags, prio, dry=dry) and ok_all

    st["updated_et"] = s.now.strftime(TS_FMT)
    st["last_seen"] = {
        "shore": shore,
        "net_a": None if net is None else round(net, 2),
        "bms_a": s.bms_a,
        "garmin_a": s.garmin_a,
        "charge_src": s.charge_src,
        "engine_rpm": s.engine_rpm,
        "solar_a": s.solar_a,
        "solar_assumed_zero": s.solar_a is None,
        "fresh": {"garmin": bool(s.g), "bms": bool(s.b), "rover": bool(s.r), "cerbo": bool(s.c)},
    }
    if not dry:
        save_state(st)
    if dry:
        soc_now, soc_src = full_soc(s)
        log("DRY-RUN battery: soc=%s src=%s bms_charge_disabled=%s bms_alarm_active=%s battery_full_notified=%s fresh b/c=%s/%s" % (
            fmt(soc_now, "%", 0), soc_src or "none", st.get("bms_charge_disabled"),
            st.get("bms_alarm_active"), st.get("battery_full_notified"),
            int(bool(s.b)), int(bool(s.c))))
    if not alerts:
        log("ok: shore=%s alternator=%s net_a=%s src=%s rpm=%s fresh g/b/r=%s/%s/%s" % (
            shore, st.get("alternator_online"), fmt(net, signed=True), s.charge_src or "none",
            fmt(s.engine_rpm, "", 0),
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
        battery_line(s) + (", %s (%s)" % (fmt(s.charge_a, " A", 1, signed=True), s.charge_src)
                           if s.charge_a is not None else ""),
        "Alerts on: Shore Power Online/Offline, Alternator/Aux Charging Online/Offline (solar excluded), BMS Charging Disabled/Resumed, BMS Alarm Active/Cleared, Battery Full (100%).",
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
