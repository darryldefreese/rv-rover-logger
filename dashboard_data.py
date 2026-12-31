"""Read-only dashboard data builder for rover_api.py.

Reads the 1-minute CSV logs written by rover_logger.py, bms_logger.py,
garmin_logger.py, zeus_logger.py (ARCO Zeus alternator regulator) and cerbo_logger.py
(Victron Cerbo GX, read-only) and builds the compact columnar JSON served at
/api/dashboard. Never writes anything and never talks to any device.
"""
from __future__ import annotations

import bisect
import csv
import math
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import csv_durable  # noqa: E402  (tolerant CSV reading)
from datetime import datetime, timedelta, timezone

import local_tz  # noqa: E402  (GPS location and van-local display zone)
GAP_S = 180                   # break chart lines across logger gaps > 3 min
TARGET_POINTS = 700
CELL_OK = (2.0, 4.5)          # plausible LiFePO4 cell voltage window (filters garbled reads)

ROVER_COLS = {"pv_v": "pv_v", "pv_w": "pv_w", "battery_v": "battery_v", "charge_a": "charge_a",
              "state_code": "state_code"}
BMS_COLS = {"status_hex": "status_hex", "pack_v": "pack_v", "current_a": "current_a", "power_w": "power_w", "soc_pct": "soc_pct",
            "cell_min_v": "cell_min_v", "cell_max_v": "cell_max_v"}
GARMIN_COLS = {"shore_connected": "shore_connected", "shore_v": "shore_v", "shore_a": "shore_a",
               "shore_w": "shore_w", "ac_input_w": "ac_input_w", "ac_load_w": "ac_load_w",
               "dc_load_w": "dc_load_w", "house_v": "house_v", "house_a": "house_a",
               "house_power_w": "house_power_w", "house_soc_pct": "house_soc_pct",
               "shore_limit_a": "shore_limit_a", "inverting": "inverting", "engine_rpm": "engine_rpm"}
ZEUS_COLS = {"alt_current_a": "alt_current_a", "alt_voltage_v": "alt_voltage_v",
             "alt_power_w": "alt_power_w", "setpoint_v": "setpoint_v", "limit_pct": "limit_pct",
             "raw_u16_a": "raw_u16_a", "raw_temp_b5": "raw_temp_b5", "rssi": "rssi"}
CERBO_COLS = {
    "relay1_state": "relay1_state", "relay2_state": "relay2_state",
    "relay2_function": "relay2_function",
    "vebus_state": "vebus_state", "vebus_mode": "vebus_mode",
    "ac_in_p": "ac_in_p", "ac_out_p": "ac_out_p",
    "ac_in_v": "ac_in_v", "ac_out_v": "ac_out_v",
    "bms_cvl_v": "bms_cvl_v", "bms_ccl_a": "bms_ccl_a", "bms_dcl_a": "bms_dcl_a",
    "bms_allow_to_charge": "bms_allow_to_charge",
    "bms_allow_to_discharge": "bms_allow_to_discharge",
    "vebus_alarm_active": "vebus_alarm_active", "bms_alarm_active": "bms_alarm_active",
    "system_charge_disabled": "system_charge_disabled",
    "bms_soc_pct": "bms_soc_pct", "bms_v": "bms_v", "bms_a": "bms_a",
    "relay1_label": "relay1_label", "relay2_label": "relay2_label",
    "relay2_function_name": "relay2_function_name",
    "vebus_state_name": "vebus_state_name", "vebus_mode_name": "vebus_mode_name",
    "vebus_alarms": "vebus_alarms", "bms_alarms": "bms_alarms",
    "system_state_name": "system_state_name",
}
CERBO_TEXT = ("relay1_label", "relay2_label", "relay2_function_name", "vebus_state_name",
              "vebus_mode_name", "vebus_alarms", "bms_alarms", "system_state_name")
TEXT_KEEP = {"status_hex", *CERBO_TEXT}
ZEUS_GAP_S = 150     # Zeus rows exist only while the engine runs; break lines between runs
RPM_SCALED_MIN = 50000  # Garmin raw RPM at/above this is rpm x 1000
STATE_NAMES = {0: "Not Charging", 1: "Constant Current", 2: "MPPT", 3: "Equalize", 4: "Boost",
               5: "Float", 6: "Overcharge", 7: "Constant Voltage"}
DECIMALS = {"soc_pct": 0, "house_soc_pct": 0, "pv_w": 0, "power_w": 0, "shore_w": 0, "ac_input_w": 0,
            "ac_load_w": 0, "dc_load_w": 0, "house_power_w": 0, "state_code": 0, "shore_connected": 0,
            "inverting": 0, "engine_rpm": 0, "alt_power_w": 0, "raw_u16_a": 0,
            "raw_temp_b5": 0, "rssi": 0, "limit_pct": 0,
            "relay1_state": 0, "relay2_state": 0, "relay2_function": 0,
            "vebus_state": 0, "vebus_mode": 0, "ac_in_p": 0, "ac_out_p": 0,
            "bms_allow_to_charge": 0, "bms_allow_to_discharge": 0,
            "vebus_alarm_active": 0, "bms_alarm_active": 0, "system_charge_disabled": 0,
            "bms_soc_pct": 0}


def _f(v):
    v = (v or "").strip()
    if not v:
        return None
    try:
        return float(v)
    except ValueError:
        return None


_cache: dict[str, tuple] = {}


def _parse_line(line: str, header: list[str]) -> dict | None:
    try:
        vals = next(csv.reader([line]))
    except (csv.Error, StopIteration):
        return None
    if not vals:
        return None
    return {h: (vals[i] if i < len(vals) else "") for i, h in enumerate(header)}


def _read_records(path: str, start: int, header: list[str] | None):
    """Read complete lines from byte offset start. Returns (records, header, new_offset).

    A trailing partial line (writer still appending) is left for the next call.
    """
    recs = []
    with open(path, "rb") as f:
        f.seek(start)
        data = f.read()
    cut = data.rfind(b"\n")
    if cut < 0:
        return recs, header, start
    complete = data[:cut + 1]
    offset = start + len(complete)
    text = csv_durable.clean_bytes(complete).decode("utf-8", errors="replace")
    for line in text.splitlines():
        if not line.strip():
            continue
        if header is None:
            header = next(csv.reader([line]))
            header = [h.strip() for h in header]
            continue
        raw = _parse_line(line, header)
        if raw is None:
            continue
        try:
            dt = datetime.strptime((raw.get("timestamp_et") or "").strip(),
                                   "%Y-%m-%d %H:%M:%S")
        except ValueError:
            continue
        recs.append((dt, raw))
    return recs, header, offset


def _build_series(recs: list, cols: dict[str, str], tz) -> dict:
    stamped = []
    for dt, raw in recs:
        stamped.append((int(dt.replace(tzinfo=tz).timestamp()), raw))
    # Drop clock-glitch rows: a row stamped > 1 day earlier than the latest
    # timestamp seen before it in file order (e.g. two 2026-12-10 rows on Dec 19).
    kept, max_t = [], None
    for t, raw in stamped:
        if max_t is not None and t < max_t - 86400:
            continue
        kept.append((t, raw))
        max_t = t if max_t is None else max(max_t, t)
    stamped = sorted(kept, key=lambda r: r[0])
    out: dict = {"t": [], "ts_et": []}
    for name in cols:
        out[name] = []
    last_t = None
    for t, raw in stamped:
        if t == last_t:
            continue  # duplicate timestamp: keep first
        last_t = t
        out["t"].append(t)
        out["ts_et"].append(datetime.fromtimestamp(t, tz).strftime("%Y-%m-%d %H:%M:%S"))
        for name, col in cols.items():
            out[name].append((raw.get(col) or "").strip() or None if name in TEXT_KEEP
                            else _f(raw.get(col)))
    if "engine_rpm" in cols:
        out["engine_rpm"] = [v / 1000.0 if v is not None and v >= RPM_SCALED_MIN else v
                             for v in out["engine_rpm"]]
    if "state_code" in cols:
        out["state_name"] = [STATE_NAMES.get(int(c), "Unknown") if c is not None else None
                             for c in out["state_code"]]
    if "cell_min_v" in cols:
        lo, hi = [], []
        for a, b in zip(out["cell_min_v"], out["cell_max_v"]):
            ok = (a is not None and b is not None and CELL_OK[0] <= a <= CELL_OK[1]
                  and CELL_OK[0] <= b <= CELL_OK[1] and b >= a)
            lo.append(a if ok else None)
            hi.append(b if ok else None)
        out["cell_min_v"], out["cell_max_v"] = lo, hi
        out["spread_mv"] = [round((b - a) * 1000) if a is not None else None for a, b in zip(lo, hi)]
    return out


def _tail_check(path: str, offset: int) -> bytes:
    """Bytes just before the cached offset, to notice an in-place tail repair."""
    if offset <= 0:
        return b""
    try:
        with open(path, "rb") as f:
            f.seek(max(0, offset - 64))
            return f.read(min(64, offset))
    except OSError:
        return b""


def _prefix_unchanged(path: str, hit: dict) -> bool:
    """False if a power-loss repair rewrote/truncated the file before the cached offset."""
    if "check" not in hit:
        return True
    return _tail_check(path, hit["offset"]) == hit["check"]


def load(path: str, cols: dict[str, str], tz) -> dict:
    """Return {'t': [...unix], 'name': [...values]} sorted by time.

    Cached in memory by path + inode. When the file only grew, only the newly
    appended complete lines are read and parsed; the parsed records are kept.
    """
    try:
        st = os.stat(path)
    except OSError:
        _cache.pop(path, None)
        return {"t": []}
    hit = _cache.get(path)
    ident = (st.st_dev, st.st_ino)
    recs = None
    header = None
    offset = 0
    if hit and hit["ident"] == ident and st.st_size >= hit["offset"] and \
            _prefix_unchanged(path, hit) and not (
            st.st_size == hit["size"] and st.st_mtime_ns != hit["mtime"]):
        if st.st_size == hit["size"] and st.st_mtime_ns == hit["mtime"]:
            return hit["out"]
        # Grew (or same size rewritten? handled above): read the appended tail.
        if st.st_size > hit["offset"]:
            try:
                new, header, offset = _read_records(path, hit["offset"], hit["header"])
            except OSError:
                return {"t": []}
            recs = hit["recs"] + new
        else:
            return hit["out"]
    if recs is None:
        try:
            recs, header, offset = _read_records(path, 0, None)
        except OSError:
            return {"t": []}
    out = _build_series(recs, cols, tz)
    _cache[path] = {"ident": ident, "size": st.st_size, "mtime": st.st_mtime_ns,
                    "offset": offset, "header": header, "recs": recs, "out": out,
                    "cols": tuple(cols), "check": _tail_check(path, offset)}
    return out


def _win(s: dict, t0: int, t1: int) -> tuple[int, int]:
    t = s["t"]
    return bisect.bisect_left(t, t0), bisect.bisect_right(t, t1)


def _round(name: str, v):
    if v is None:
        return None
    d = DECIMALS.get(name, 2)
    if name in ("cell_min_v", "cell_max_v"):
        d = 3
    r = round(v, d) if d else int(round(v))
    return r


def _minmax_pick(t, series_list, idx, buckets):
    """Pick indices preserving min/max of each series per bucket, in time order."""
    n = len(idx)
    if n <= buckets * 2:
        return idx
    keep = {idx[0], idx[-1]}
    per = n / buckets
    for b in range(buckets):
        a, z = int(b * per), int((b + 1) * per)
        chunk = idx[a:z]
        if not chunk:
            continue
        keep.add(chunk[0])
        for vals in series_list:
            lo = hi = None
            for i in chunk:
                v = vals[i]
                if v is None:
                    continue
                if lo is None or v < vals[lo]:
                    lo = i
                if hi is None or v > vals[hi]:
                    hi = i
            if lo is not None:
                keep.add(lo)
                keep.add(hi)
    return sorted(keep)


def sun_events(day, tz, lat_deg, lon_deg):
    base=datetime(day.year,day.month,day.day,12,tzinfo=tz).astimezone(timezone.utc)
    jd=base.timestamp()/86400+2440587.5
    T=(jd-2451545.0)/36525
    L0=(280.46646+T*(36000.76983+T*0.0003032))%360
    M=357.52911+T*(35999.05029-0.0001537*T)
    e=0.016708634-T*(0.000042037+0.0000001267*T)
    Mr=math.radians(M)
    C=math.sin(Mr)*(1.914602-T*(0.004817+0.000014*T))+math.sin(2*Mr)*(0.019993-0.000101*T)+math.sin(3*Mr)*0.000289
    tl=L0+C
    om=125.04-1934.136*T
    lam=tl-0.00569-0.00478*math.sin(math.radians(om))
    e0=23+(26+(21.448-T*(46.815+T*(0.00059-T*0.001813)))/60)/60
    eps=e0+0.00256*math.cos(math.radians(om))
    dec=math.asin(math.sin(math.radians(eps))*math.sin(math.radians(lam)))
    y=math.tan(math.radians(eps/2))**2
    L0r=math.radians(L0)
    eqt=4*math.degrees(y*math.sin(2*L0r)-2*e*math.sin(Mr)+4*e*y*math.sin(Mr)*math.cos(2*L0r)-0.5*y*y*math.sin(4*L0r)-1.25*e*e*math.sin(2*Mr))
    off=datetime(day.year,day.month,day.day,12,tzinfo=tz).utcoffset().total_seconds()/60
    noon=720-4*lon_deg-eqt+off  # minutes local
    lat=math.radians(lat_deg)
    def ha(elev):
        c=(math.cos(math.radians(90-elev))-math.sin(lat)*math.sin(dec))/(math.cos(lat)*math.cos(dec))
        return math.degrees(math.acos(c)) if -1<=c<=1 else None
    out=[]
    for elev,sgn in ((-6,-1),(-0.833,-1),(-0.833,1),(-6,1)):
        h=ha(elev)
        if h is None: out.append(None); continue
        m=noon+sgn*4*h
        out.append(datetime(day.year,day.month,day.day,tzinfo=tz)+timedelta(minutes=m))
    return out

def sky_bands(t0: int, t1: int, tz, lat_deg=None, lon_deg=None, samples=None) -> list:
    """Night / twilight / daylight bands.

    Sunrise, sunset and twilight are computed for the van's position. When
    mercedes-1hr.csv has GPS history, each event uses the position recorded
    at that event (last hourly sample at or before it). Otherwise every event
    uses the latest GPS, or the local fallback location. With no location at
    all, no bands are returned.
    """
    if lat_deg is None or lon_deg is None:
        if not samples:
            return []
        lat_deg, lon_deg = samples[-1][1], samples[-1][2]
    fallback = (lat_deg, lon_deg)
    # Build ordered list of (time, kind)
    evs = []
    end = datetime.fromtimestamp(t1, tz).date() + timedelta(days=1)
    d = datetime.fromtimestamp(t0, tz).date() - timedelta(days=1)
    while d <= end:
        noon = int(datetime(d.year, d.month, d.day, 12, tzinfo=tz).timestamp())
        plat, plon = local_tz.position_at(samples or [], noon, fallback)
        dawn, rise, sset, dusk = sun_events(d, tz, plat, plon)
        # Recompute each event at the position recorded when that event happened.
        base = [dawn, rise, sset, dusk]
        refined = []
        for i, ev in enumerate(base):
            if ev is None:
                refined.append(None)
                continue
            elat, elon = local_tz.position_at(samples or [], int(ev.timestamp()), fallback)
            refined.append(base[i] if (elat, elon) == (plat, plon) else sun_events(d, tz, elat, elon)[i])
        dawn, rise, sset, dusk = refined
        for ev, k in ((dawn, "dawn"), (rise, "rise"), (sset, "set"), (dusk, "dusk")):
            if ev is not None:
                evs.append((int(ev.timestamp()), k))
        d += timedelta(days=1)
    evs.sort()
    after = {"dawn": "twi", "rise": "day", "set": "twi", "dusk": "night"}
    before_first = {"dawn": "night", "rise": "twi", "set": "day", "dusk": "twi"}
    bands = []
    cur = t0
    state = None
    for i, (tm, k) in enumerate(evs):
        if tm <= t0:
            state = after[k]
            continue
        if state is None:
            state = before_first[k]
        if tm >= t1:
            break
        bands.append([cur, tm, state])
        cur, state = tm, after[k]
    if state is None:
        state = "night"
    bands.append([cur, t1, state])
    merged = []
    for b in bands:
        if merged and merged[-1][2] == b[2]:
            merged[-1][1] = b[1]
        elif b[1] > b[0]:
            merged.append(b)
    return merged


def _segments(t: list, vals: list, a: int, z: int, gap=GAP_S) -> list:
    """Run-length segments [start, end, value] over indices [a, z)."""
    segs = []
    i = a
    while i < z:
        j = i
        while j + 1 < z and vals[j + 1] == vals[i] and t[j + 1] - t[j] <= gap:
            j += 1
        segs.append([t[i], t[j] + 60, vals[i]])
        if j + 1 < z and t[j + 1] - t[j] > gap:
            segs.append([t[j] + 60, t[j + 1], None])  # gap
        i = j + 1
    return segs


def _nearest(s: dict, t: int, tol=180):
    ts = s.get("t") or []
    if not ts:
        return None
    k = bisect.bisect_left(ts, t)
    best = None
    for c in (k - 1, k):
        if 0 <= c < len(ts) and abs(ts[c] - t) <= tol:
            if best is None or abs(ts[c] - t) < abs(ts[best] - t):
                best = c
    return best


def _fmt(tz, t):
    return datetime.fromtimestamp(t, tz).strftime("%a %b %-d, %-I:%M %p")


def _runs(t: list, gap=ZEUS_GAP_S) -> list:
    """Group consecutive timestamps into runs [(first_idx, last_idx)]."""
    runs = []
    for i in range(len(t)):
        if runs and t[i] - t[runs[-1][1]] <= gap:
            runs[-1][1] = i
        else:
            runs.append([i, i])
    return runs


def _runs_flagged(t: list, flag: list, gap=GAP_S) -> list:
    """Runs [(first_idx, last_idx)] of consecutive flag==1 samples (no gaps inside)."""
    runs = []
    prev = None
    for i, f in enumerate(flag):
        if not f:
            prev = None
            continue
        if prev is not None and t[i] - t[prev] <= gap:
            runs[-1][1] = i
        else:
            runs.append([i, i])
        prev = i
    return runs


def _rng(vals, a, z, fn):
    xs = [v for v in vals[a:z + 1] if v is not None]
    return fn(xs) if xs else None


def alternator_summary(gm: dict, bm: dict, ze: dict, now: int, tz) -> dict:
    """Alternator card data: Garmin engine RPM + net house charge, Zeus gross output.

    'last_run' summarises the most recent engine run (from Garmin RPM when
    available, otherwise from the Zeus rows), so the card stays useful parked.
    """
    out: dict = {"running": False, "rpm": None, "rpm_age_s": None}
    rpm_fresh = False
    if gm.get("t"):
        i = len(gm["t"]) - 1
        age = max(0, now - gm["t"][i])
        rpm = gm["engine_rpm"][i]
        out["rpm_age_s"] = age
        if age <= 300:
            rpm_fresh = True
            out["rpm"] = 0 if rpm is None else round(rpm)
            out["running"] = rpm is not None and rpm > 0
        out["house_a"] = gm["house_a"][i]
        out["house_w"] = None if gm["house_power_w"][i] is None else round(gm["house_power_w"][i])
        out["house_v"] = gm["house_v"][i]
        out["garmin_ts"] = gm["ts_et"][i]
    if bm.get("t"):
        i = len(bm["t"]) - 1
        if now - bm["t"][i] <= 300:
            out["bms_a"] = bm["current_a"][i]
    if ze.get("t"):
        i = len(ze["t"]) - 1
        age = max(0, now - ze["t"][i])
        out["zeus"] = {"ts": ze["ts_et"][i], "age_s": age, "fresh": age <= 180,
                       "a": ze["alt_current_a"][i], "v": ze["alt_voltage_v"][i],
                       "w": None if ze["alt_power_w"][i] is None else round(ze["alt_power_w"][i]),
                       "setpoint_v": ze["setpoint_v"][i], "limit_pct": ze["limit_pct"][i],
                       "rssi": ze["rssi"][i]}
        if not rpm_fresh and age <= 180:
            out["running"] = True
    else:
        out["zeus"] = None

    # ---- last engine run ----
    last = None
    if gm.get("t"):
        run_flag = [1 if (r is not None and r > 0) else 0 for r in gm["engine_rpm"]]
        segs = _runs_flagged(gm["t"], run_flag)
        if segs:
            a, z = segs[-1]
            last = {"start": gm["t"][a], "end": gm["t"][z], "src": "garmin"}
            rp = [v for v in gm["engine_rpm"][a:z + 1] if v is not None]
            last["rpm_avg"] = round(sum(rp) / len(rp)) if rp else None
            last["rpm_max"] = round(max(rp)) if rp else None
            ha = [v for v in gm["house_a"][a:z + 1] if v is not None]
            # Garmin house_power_w is negative while charging, so report the
            # largest magnitude seen while the net current was charging.
            hw = [abs(w) for a_, w in zip(gm["house_a"][a:z + 1], gm["house_power_w"][a:z + 1])
                  if w is not None and a_ is not None and a_ > 0]
            last["net_a_avg"] = round(sum(ha) / len(ha), 1) if ha else None
            last["net_a_max"] = round(max(ha), 1) if ha else None
            last["net_w_max"] = round(max(hw)) if hw else None
    if ze.get("t"):
        runs = _runs(ze["t"])
        a, z = runs[-1]
        zs, zend = ze["t"][a], ze["t"][z]
        if last is None or zend >= last["start"] - 300:
            if last is None:
                last = {"start": zs, "end": zend, "src": "zeus"}
            last["zeus"] = {
                "samples": z - a + 1,
                "a_avg": _rng(ze["alt_current_a"], a, z, lambda x: round(sum(x) / len(x), 1)),
                "a_max": _rng(ze["alt_current_a"], a, z, lambda x: round(max(x), 1)),
                "w_avg": _rng(ze["alt_power_w"], a, z, lambda x: round(sum(x) / len(x))),
                "w_max": _rng(ze["alt_power_w"], a, z, lambda x: round(max(x))),
                "v_max": _rng(ze["alt_voltage_v"], a, z, lambda x: round(max(x), 2)),
                "setpoint_v": ze["setpoint_v"][z],
            }
            last["start"] = min(last["start"], zs)
            last["end"] = max(last["end"], zend)
    if last:
        last["start_label"] = _fmt(tz, last["start"])
        last["end_label"] = _fmt(tz, last["end"])
        last["minutes"] = max(1, round((last["end"] - last["start"]) / 60) + 1)
        last["age_s"] = max(0, now - last["end"])
        last.pop("start"), last.pop("end")
    out["last_run"] = last
    return out


CLIMATE_COLS = {
    "inside_temp_f": "inside_temp_f", "setpoint_f": "setpoint_f",
    "hvac_mode": "hvac_mode", "call_cool": "call_cool", "call_heat": "call_heat",
    "ac_fan_speed": "ac_fan_speed", "timberline_mode": "timberline_mode",
    "timberline_zone1": "timberline_zone1", "timberline_hot_water": "timberline_hot_water",
    "maxxair_on": "maxxair_on", "maxxair_speed": "maxxair_speed",
}
TEXT_KEEP.update({"hvac_mode", "ac_fan_speed", "timberline_mode", "maxxair_speed"})
DECIMALS.update({"call_cool": 0, "call_heat": 0,
                 "timberline_zone1": 0, "timberline_hot_water": 0, "maxxair_on": 0,
                 "outside_temp_f": 1, "outside_humidity_pct": 0,
                 "cloud_cover_pct": 0, "weather_code": 0})

WEATHER_COLS = {
    "outside_temp_f": "outside_temp_f",
    "outside_humidity_pct": "outside_humidity_pct",
    "cloud_cover_pct": "cloud_cover_pct",
    "weather_code": "weather_code",
}

# Which payload sections each dashboard tab needs. Live KPI summaries are always included.
TAB_SECTIONS = {
    "solar": {"rover", "bms", "garmin", "modes", "shore", "events"},
    "batt": {"bms", "garmin", "shore"},
    "shore": {"garmin", "shore"},
    "quad": {"rover", "bms", "garmin", "modes", "shore"},
    "alt": {"garmin", "bms", "zeus"},
    "cerbo": {"cerbo"},
    "climate": {"climate", "weather", "garmin", "shore"},
    "raw": set(),
}


def _text_segments(t, vals, a, z, gap=GAP_S):
    segs = []
    i = a
    while i < z:
        j = i
        while j + 1 < z and vals[j + 1] == vals[i] and t[j + 1] - t[j] <= gap:
            j += 1
        segs.append([t[i], t[j] + 60, vals[i]])
        if j + 1 < z and t[j + 1] - t[j] > gap:
            segs.append([t[j] + 60, t[j + 1], None])
        i = j + 1
    return segs


def climate_markers(cl: dict, t0: int, t1: int) -> list:
    """State-change markers for the Climate chart: [offset, group, text].

    group is one of ac, heat, timberline, ac_fan, maxxair (used for marker color).
    """
    out = []
    t = cl.get("t") or []

    def emit(ts, group, text):
        if t0 <= ts <= t1:
            out.append([ts - t0, group, text])

    def changed(i, key):
        v = cl.get(key) or []
        if i >= len(v) or v[i] is None or v[i - 1] is None or v[i] == v[i - 1]:
            return False
        return t[i] - t[i - 1] <= GAP_S * 4

    tb_names = {"diesel": "Diesel", "electric": "Electric", "both": "Diesel + Electric"}
    fan_names = {"off": "Off", "low": "Low", "high": "High", "auto": "Auto"}
    mx_names = {"off": "Off", "low": "Low", "medium": "Medium", "high": "High"}
    for i in range(1, len(t)):
        if changed(i, "hvac_mode"):
            prev, cur = cl["hvac_mode"][i - 1], cl["hvac_mode"][i]
            if cur == "cool":
                emit(t[i], "ac", "A/C Cool")
            elif cur == "heat":
                emit(t[i], "heat", "Heat On")
            elif cur == "dry":
                emit(t[i], "ac", "A/C Dry")
            elif cur == "fan":
                emit(t[i], "ac", "A/C Fan Only")
            elif cur == "off":
                emit(t[i], "heat" if prev == "heat" else "ac", "Heat Off" if prev == "heat" else "A/C Off")
            else:
                emit(t[i], "ac", "A/C " + str(cur))
        if changed(i, "timberline_mode"):
            prev, cur = cl["timberline_mode"][i - 1], cl["timberline_mode"][i]
            if cur == "off":
                emit(t[i], "timberline", "Timberline Off")
            elif prev == "off":
                emit(t[i], "timberline", "Timberline On" + (f" ({tb_names[cur]})" if cur in tb_names else ""))
            else:
                emit(t[i], "timberline", "Timberline " + tb_names.get(cur, str(cur)))
        if changed(i, "timberline_hot_water"):
            emit(t[i], "timberline", "Hot Water On" if cl["timberline_hot_water"][i] == 1 else "Hot Water Off")
        if changed(i, "ac_fan_speed"):
            cur = cl["ac_fan_speed"][i]
            emit(t[i], "ac_fan", "A/C Fan " + fan_names.get(cur, str(cur)))
        mx_speed = changed(i, "maxxair_speed")
        mx_on = changed(i, "maxxair_on")
        if mx_speed or mx_on:
            speed = (cl.get("maxxair_speed") or [None] * len(t))[i]
            on = (cl.get("maxxair_on") or [None] * len(t))[i]
            if speed == "off" or (speed in (None, "") and on == 0):
                emit(t[i], "maxxair", "MaxxAir Off")
            elif speed in mx_names:
                emit(t[i], "maxxair", "MaxxAir " + mx_names[speed])
            else:
                emit(t[i], "maxxair", "MaxxAir On")
    out.sort(key=lambda m: m[0])
    return out


def build(paths: dict, hours_raw: str, tz, tab: str | None = None, since: int | None = None,
          weather_since: int | None = None) -> dict:
    now = int(datetime.now(tz).timestamp())
    disp = local_tz.public_display_zone()
    label_tz = tz
    try:
        from zoneinfo import ZoneInfo
        label_tz = ZoneInfo(disp["iana"])
    except Exception:
        label_tz = tz
    rv = load(paths["rover"], ROVER_COLS, tz)
    bm = load(paths["bms"], BMS_COLS, tz)
    gm = load(paths["garmin"], GARMIN_COLS, tz)
    ze = load(paths["zeus"], ZEUS_COLS, tz) if paths.get("zeus") else {"t": []}
    ce = load(paths["cerbo"], CERBO_COLS, tz) if paths.get("cerbo") else {"t": []}
    cl = load(paths["climate"], CLIMATE_COLS, tz) if paths.get("climate") else {"t": []}
    we = load(paths["weather"], WEATHER_COLS, tz) if paths.get("weather") else {"t": []}
    starts = [s["t"][0] for s in (rv, bm, gm, ze, ce, cl, we) if s.get("t")]
    ends = [s["t"][-1] for s in (rv, bm, gm, ze, ce, cl, we) if s.get("t")]
    t1 = max(ends + [now - 86400 * 3650]) + 60
    h = (hours_raw or "48").strip().lower()
    if h == "all":
        t0 = min(starts) if starts else t1 - 86400
        hours = None
    else:
        try:
            hours = int(float(h))
        except ValueError:
            hours = 48
        if hours not in (12, 24, 48, 168):
            hours = max(1, min(hours, 24 * 60))
        t0 = now - hours * 3600
    # Full 1-minute resolution for ranges up to 24 h; longer ranges are downsampled.
    full = hours is None or hours > 24
    out = {"ok": True, "hours": "all" if hours is None else hours, "tz": str(tz), "now": now,
           "t0": t0, "t1": t1, "downsampled": False}

    def pack(s, names, extra_keep=(), cursor=None):
        a, z = _win(s, t0 - 60, t1) if s.get("t") else (0, 0)
        idx = list(range(a, z))
        window_n = len(idx)
        cutoff = cursor if since is not None and cursor is not None else since
        if cutoff is not None:
            idx = [i for i in idx if s["t"][i] > cutoff]
        if full and window_n > TARGET_POINTS:
            # The flag describes the range, not this slice: a delta refresh returns
            # only a few new rows, but the rows the page already holds for a 48 h+
            # range are downsampled, and the chart's gap threshold depends on it.
            out["downsampled"] = True
        if full and len(idx) > TARGET_POINTS:
            # state transitions always kept
            trans = set()
            for k in extra_keep:
                v = s[k]
                for i in idx[1:]:
                    if v[i] != v[i - 1]:
                        trans.update((i - 1, i))
            picked = set(_minmax_pick(s["t"], [s[n] for n in names if n not in extra_keep], idx,
                                      TARGET_POINTS // 3))
            idx = sorted(picked | trans)
            if len(idx) > 800:
                # Too many state flips to keep every one inside the point budget.
                # Keep the min/max envelope, then thin the transitions evenly.
                base = sorted(picked)
                extra = sorted(trans - picked)
                room = max(0, 800 - len(base))
                if extra and room < len(extra):
                    step = len(extra) / room if room else len(extra) + 1
                    extra = [extra[int(i * step)] for i in range(room)] if room else []
                idx = sorted(set(base) | set(extra))
            if len(idx) > 800:
                step = (len(idx) - 1) / 799
                idx = sorted({idx[round(i * step)] for i in range(800)} | {idx[0], idx[-1]})
            out["downsampled"] = True
        d = {"t": [s["t"][i] - t0 for i in idx]}
        for n in names:
            d[n] = [_round(n, s[n][i]) for i in idx]
        return d

    if rv.get("t"):
        out["rover"] = pack(rv, ["pv_v", "pv_w", "battery_v", "charge_a", "state_code"], ("state_code",))
        a, z = _win(rv, t0 - 60, t1)
        out["modes"] = [[s - t0, e - t0, STATE_NAMES.get(int(v), "Unknown") if v is not None else None]
                        for s, e, v in _segments(rv["t"], rv["state_code"], a, z)]
    if bm.get("t"):
        out["bms"] = pack(bm, ["pack_v", "current_a", "power_w", "soc_pct", "cell_min_v", "cell_max_v",
                               "spread_mv"])
    if ze.get("t"):
        a, z = _win(ze, t0 - 60, t1)
        idx = list(range(a, z))
        names = ["alt_current_a", "alt_voltage_v", "alt_power_w", "setpoint_v", "limit_pct",
                 "raw_u16_a", "raw_temp_b5", "rssi"]
        if since is not None:
            idx = [i for i in idx if ze["t"][i] > since]
        d = {"t": [ze["t"][i] - t0 for i in idx]}
        for n in names:
            d[n] = [_round(n, ze[n][i]) for i in idx]
        out["zeus"] = d
    if gm.get("t"):
        out["garmin"] = pack(gm, ["shore_connected", "shore_w", "ac_input_w", "ac_load_w", "dc_load_w",
                                  "house_power_w", "house_v", "house_a", "shore_limit_a", "engine_rpm"],
                             ("shore_connected",))
        a, z = _win(gm, t0 - 60, t1)
        out["shore"] = [[s - t0, e - t0, None if v is None else int(v)]
                        for s, e, v in _segments(gm["t"], gm["shore_connected"], a, z)]
    if ce.get("t"):
        out["cerbo"] = pack(ce, [
            "relay1_state", "relay2_state", "vebus_state", "vebus_mode",
            "ac_in_p", "ac_out_p", "ac_in_v", "ac_out_v",
            "bms_cvl_v", "bms_ccl_a", "bms_dcl_a",
            "bms_allow_to_charge", "bms_allow_to_discharge",
            "vebus_alarm_active", "bms_alarm_active", "system_charge_disabled",
            "bms_soc_pct", "bms_v",
        ], ("relay1_state", "relay2_state", "vebus_state", "vebus_mode", "vebus_alarm_active",
            "bms_alarm_active", "bms_allow_to_charge"))
    if cl.get("t"):
        out["climate"] = pack(cl, ["inside_temp_f", "setpoint_f", "call_cool", "call_heat",
                                   "timberline_zone1", "timberline_hot_water", "maxxair_on"])
        a, z = _win(cl, t0 - 60, t1)
        out["climate_modes"] = {
            key: [[s0 - t0, e0 - t0, v] for s0, e0, v in _text_segments(cl["t"], cl[key], a, z)]
            for key in ("hvac_mode", "timberline_mode", "ac_fan_speed", "maxxair_speed")
        }
        out["climate_markers"] = climate_markers(cl, t0, t1)
    if we.get("t"):
        # The Climate chart displays only temperature and (in its tooltip) humidity.
        weather_fields = (["outside_temp_f", "outside_humidity_pct"] if tab == "climate"
                          else ["outside_temp_f", "outside_humidity_pct", "cloud_cover_pct", "weather_code"])
        out["weather"] = pack(we, weather_fields, cursor=weather_since)
    loc_lat, loc_lon, _loc_src = local_tz.resolve_location()
    samples = local_tz.load_history(tz=tz)
    if loc_lat is None and samples:
        loc_lat, loc_lon = samples[-1][1], samples[-1][2]
    out["sky"] = [[s - t0, e - t0, k] for s, e, k in sky_bands(t0, t1, tz, loc_lat, loc_lon, samples)]
    out["display_tz"] = disp

    # ---- events -------------------------------------------------------
    ev = []

    def add(t, kind, text):
        if t0 <= t <= t1:
            ev.append({"t": t - t0, "ts": t, "kind": kind, "label": _fmt(label_tz, t), "text": text})

    def bms_note(t):
        k = _nearest(bm, t) if bm.get("t") else None
        if k is None:
            return ""
        a_, w = bm["current_a"][k], bm["power_w"][k]
        s = []
        if w is not None:
            s.append(f"battery {w:+,.0f} W")
        if a_ is not None:
            s.append(f"{a_:+.1f} A")
        return ", ".join(s)

    shore_known_from = gm["t"][0] if gm.get("t") else None
    if gm.get("t"):
        v, t = gm["shore_connected"], gm["t"]
        for i in range(1, len(t)):
            if v[i] is None or v[i - 1] is None or v[i] == v[i - 1]:
                continue
            if v[i] == 1:
                w = gm["ac_input_w"][i] if gm["ac_input_w"][i] else gm["shore_w"][i]
                # use a reading a couple of minutes later once the charger ramps
                for j in range(i, min(i + 4, len(t))):
                    if gm["ac_input_w"][j]:
                        w = gm["ac_input_w"][j]
                        break
                note = bms_note(t[i] + 120)
                add(t[i], "shore_on", f"Shore connected ({w:,.0f} W charger input" + (f"; {note}" if note else "") + ")")
            else:
                add(t[i], "shore_off", "Shore disconnected")
    if bm.get("t"):
        pw, t = bm["power_w"], bm["t"]
        state = None
        for i in range(len(t)):
            if pw[i] is None:
                continue
            ch = pw[i] > 300
            if state is None:
                state = ch
                continue
            if ch != state and (shore_known_from is None or t[i] < shore_known_from):
                add(t[i], "bms_charge_start" if ch else "bms_charge_stop",
                    ("Battery started charging" if ch else "Battery stopped charging")
                    + f" ({pw[i]:+,.0f} W, {bm['current_a'][i]:+.1f} A)")
            state = ch
    if rv.get("t"):
        st, t, pv = rv["state_name"], rv["t"], rv["pv_v"]
        for i in range(1, len(t)):
            if st[i] != st[i - 1] and t[i] - t[i - 1] <= GAP_S:
                add(t[i], "mode", f"Rover {st[i - 1]} → {st[i]} (PV {pv[i]:.1f} V)")
            a_, b_ = pv[i - 1], pv[i]
            if a_ is not None and b_ is not None and t[i] - t[i - 1] <= GAP_S:
                if a_ >= 5 and b_ < 1:
                    add(t[i], "pv_drop", f"PV dropped to {b_:.1f} V (from {a_:.1f} V)")
                elif a_ < 1 and b_ >= 5:
                    add(t[i], "pv_back", f"PV back to {b_:.1f} V")
    if ce.get("t"):
        t = ce["t"]
        def _lab(i, key, fallback):
            v = ce.get(key, [None] * len(t))[i]
            return v if v else fallback
        r1 = ce["relay1_state"]
        for i in range(1, len(t)):
            if r1[i] is None or r1[i - 1] is None or r1[i] == r1[i - 1]:
                continue
            if t[i] - t[i - 1] > GAP_S * 4:
                continue
            add(t[i], "relay1_closed" if r1[i] == 1 else "relay1_open",
                "Cerbo Relay 1 closed" if r1[i] == 1 else "Cerbo Relay 1 opened")
        for key, kind, title in (
            ("vebus_state", "vebus_state", "MultiPlus-II state"),
            ("vebus_mode", "vebus_mode", "MultiPlus-II mode"),
        ):
            v = ce[key]
            namek = "vebus_state_name" if key == "vebus_state" else "vebus_mode_name"
            for i in range(1, len(t)):
                if v[i] is None or v[i - 1] is None or v[i] == v[i - 1]:
                    continue
                if t[i] - t[i - 1] > GAP_S * 4:
                    continue
                prev = _lab(i - 1, namek, str(int(v[i - 1])))
                cur = _lab(i, namek, str(int(v[i])))
                add(t[i], kind, f"{title} {prev} → {cur}")
        for key, namek, kind, title in (
            ("vebus_alarm_active", "vebus_alarms", "vebus_alarm", "MultiPlus-II alarm"),
            ("bms_alarm_active", "bms_alarms", "bms_alarm", "Cerbo BMS alarm"),
        ):
            v = ce[key]
            for i in range(1, len(t)):
                if v[i] is None or v[i - 1] is None or v[i] == v[i - 1]:
                    continue
                if t[i] - t[i - 1] > GAP_S * 4:
                    continue
                if v[i] == 1:
                    detail = _lab(i, namek, "")
                    add(t[i], kind, f"{title} active" + (f" ({detail})" if detail else ""))
                else:
                    add(t[i], kind + "_clear", f"{title} cleared")
        ac = ce["bms_allow_to_charge"]
        for i in range(1, len(t)):
            if ac[i] is None or ac[i - 1] is None or ac[i] == ac[i - 1]:
                continue
            if t[i] - t[i - 1] > GAP_S * 4:
                continue
            add(t[i], "allow_charge", "BMS Allow-to-Charge " + ("yes" if ac[i] == 1 else "no"))

    if cl.get("t"):
        t = cl["t"]
        labels = {
            "hvac_mode": ("hvac", {"off": "off", "cool": "Cool", "heat": "Heat", "dry": "Dry", "fan": "Fan only"}),
            "timberline_mode": ("timberline", {"off": "off", "diesel": "Diesel", "electric": "Electric", "both": "Diesel + Electric"}),
            "maxxair_speed": ("maxxair", {"off": "off", "low": "Low", "medium": "Medium", "high": "High"}),
            "ac_fan_speed": ("ac_fan", {"off": "off", "low": "Low", "high": "High", "auto": "Auto"}),
        }
        titles = {"hvac_mode": "A/C", "timberline_mode": "Timberline", "maxxair_speed": "MaxxAir fan", "ac_fan_speed": "A/C fan"}
        for key, (kind, names) in labels.items():
            v = cl[key]
            for i in range(1, len(t)):
                if not v[i] or not v[i - 1] or v[i] == v[i - 1]:
                    continue
                if t[i] - t[i - 1] > GAP_S * 4:
                    continue
                prev = names.get(v[i - 1], v[i - 1])
                cur = names.get(v[i], v[i])
                add(t[i], kind, f"{titles[key]} {prev} → {cur}")
        for key, title in (("timberline_zone1", "Heater"), ("timberline_hot_water", "Hot water priority")):
            v = cl[key]
            for i in range(1, len(t)):
                if v[i] is None or v[i - 1] is None or v[i] == v[i - 1]:
                    continue
                if t[i] - t[i - 1] > GAP_S * 4:
                    continue
                add(t[i], "timberline", f"{title} " + ("on" if v[i] == 1 else "off"))

    # Logger / Pi restarts recorded in logger-restarts.csv (see restart_log.py).
    restarts = []
    if paths.get("restarts"):
        try:
            with csv_durable.open_csv_text(paths["restarts"]) as f:
                for raw in csv_durable.safe_rows(csv.DictReader(f)):
                    try:
                        t = int(datetime.strptime((raw.get("timestamp_et") or "").strip(),
                                                  "%Y-%m-%d %H:%M:%S").replace(tzinfo=tz).timestamp())
                    except ValueError:
                        continue
                    reason = (raw.get("reason") or "").strip()
                    source = (raw.get("source") or "").strip()
                    if reason == "pi_reboot":
                        text = "Logger restarted (Pi reboot" + (", approx.)" if source == "seed_gap" else ")")
                    elif reason == "api_restart":
                        text = "Logger API restarted"
                    elif reason == "graceful_shutdown":
                        text = "Pi shut down (planned)"
                    else:
                        text = "Logger restarted"
                    if t0 <= t <= max(t1, now):
                        restarts.append({"t": t - t0, "reason": reason or "restart",
                                         "approx": source == "seed_gap", "label": _fmt(label_tz, t), "text": text})
                        ev.append({"t": t - t0, "ts": t,
                                   "kind": "logger_shutdown" if reason == "graceful_shutdown" else "logger_restart",
                                   "label": _fmt(label_tz, t), "text": text})
        except OSError:
            pass
    restarts.sort(key=lambda e: e["t"])
    out["restarts"] = restarts
    ev.sort(key=lambda e: e["ts"])
    for e in ev:
        e.pop("ts")
    out["events"] = ev

    # ---- live summary --------------------------------------------------
    live = {}
    if rv.get("t"):
        i = len(rv["t"]) - 1
        live["rover"] = {"ts": rv["ts_et"][i], "age_s": max(0, now - rv["t"][i]),
                         "pv_v": rv["pv_v"][i], "pv_w": rv["pv_w"][i], "pv_a": None,
                         "mode": rv["state_name"][i], "battery_v": rv["battery_v"][i],
                         "charge_a": rv["charge_a"][i]}
    if bm.get("t"):
        i = len(bm["t"]) - 1
        live["bms"] = {"ts": bm["ts_et"][i], "age_s": max(0, now - bm["t"][i]),
                       "soc": bm["soc_pct"][i], "pack_v": bm["pack_v"][i], "a": bm["current_a"][i],
                       "w": bm["power_w"][i], "spread_mv": bm["spread_mv"][i], "status": bm["status_hex"][i],
                       "cell_min_v": bm["cell_min_v"][i], "cell_max_v": bm["cell_max_v"][i],
                       }
    if gm.get("t"):
        i = len(gm["t"]) - 1
        live["garmin"] = {"ts": gm["ts_et"][i], "age_s": max(0, now - gm["t"][i]),
                          "shore": gm["shore_connected"][i], "shore_w": gm["shore_w"][i],
                          "shore_v": gm["shore_v"][i], "shore_a": gm["shore_a"][i],
                          "ac_in_w": gm["ac_input_w"][i], "ac_load_w": gm["ac_load_w"][i],
                          "dc_load_w": gm["dc_load_w"][i], "limit_a": gm["shore_limit_a"][i],
                          "inverting": gm["inverting"][i]}
    if ce.get("t"):
        i = len(ce["t"]) - 1
        def cv(name):
            arr = ce.get(name)
            return None if not arr else arr[i]
        live["cerbo"] = {
            "ts": ce["ts_et"][i], "age_s": max(0, now - ce["t"][i]),
            "relay1_state": cv("relay1_state"), "relay1_label": cv("relay1_label"),
            "relay2_state": cv("relay2_state"), "relay2_label": cv("relay2_label"),
            "relay2_function": cv("relay2_function"),
            "relay2_function_name": cv("relay2_function_name"),
            "vebus_state": cv("vebus_state"), "vebus_state_name": cv("vebus_state_name"),
            "vebus_mode": cv("vebus_mode"), "vebus_mode_name": cv("vebus_mode_name"),
            "ac_in_p": cv("ac_in_p"), "ac_out_p": cv("ac_out_p"),
            "ac_in_v": cv("ac_in_v"), "ac_out_v": cv("ac_out_v"),
            "bms_cvl_v": cv("bms_cvl_v"), "bms_ccl_a": cv("bms_ccl_a"), "bms_dcl_a": cv("bms_dcl_a"),
            "bms_allow_to_charge": cv("bms_allow_to_charge"),
            "bms_allow_to_discharge": cv("bms_allow_to_discharge"),
            "vebus_alarm_active": cv("vebus_alarm_active"), "vebus_alarms": cv("vebus_alarms"),
            "bms_alarm_active": cv("bms_alarm_active"), "bms_alarms": cv("bms_alarms"),
            "system_charge_disabled": cv("system_charge_disabled"),
            "bms_soc_pct": cv("bms_soc_pct"), "bms_v": cv("bms_v"), "bms_a": cv("bms_a"),
            "system_state_name": cv("system_state_name"),
        }
    if cl.get("t"):
        i = len(cl["t"]) - 1
        live["climate"] = {"ts": cl["ts_et"][i], "age_s": max(0, now - cl["t"][i]),
                           "inside_temp_f": cl["inside_temp_f"][i], "setpoint_f": cl["setpoint_f"][i],
                           "hvac_mode": cl["hvac_mode"][i], "ac_fan_speed": cl["ac_fan_speed"][i],
                           "timberline_mode": cl["timberline_mode"][i],
                           "timberline_zone1": cl["timberline_zone1"][i],
                           "maxxair_on": cl["maxxair_on"][i], "maxxair_speed": cl["maxxair_speed"][i],
                           "call_cool": cl["call_cool"][i], "call_heat": cl["call_heat"][i]}
    if we.get("t"):
        i = len(we["t"]) - 1
        live["weather"] = {"ts": we["ts_et"][i], "age_s": max(0, now - we["t"][i]),
                           "outside_temp_f": _round("outside_temp_f", we["outside_temp_f"][i]),
                           "outside_humidity_pct": _round("outside_humidity_pct", we["outside_humidity_pct"][i]),
                           "cloud_cover_pct": _round("cloud_cover_pct", we["cloud_cover_pct"][i]),
                           "weather_code": _round("weather_code", we["weather_code"][i])}
    out["live"] = live
    out["alternator"] = alternator_summary(gm, bm, ze, now, label_tz)
    if tab and tab in TAB_SECTIONS:
        keep = TAB_SECTIONS[tab]
        for key in ("rover", "bms", "garmin", "zeus", "cerbo", "modes", "shore", "climate",
                    "weather", "climate_modes", "climate_markers"):
            if key in ("climate_modes", "climate_markers"):
                if "climate" not in keep:
                    out.pop(key, None)
                continue
            if key not in keep:
                out.pop(key, None)
        out["tab"] = tab
        out["partial"] = True
    if since is not None:
        out["delta"] = True
        out["since"] = since
    out["coverage"] = {k: ([s["ts_et"][0], s["ts_et"][-1]] if s.get("t") else None)
                       for k, s in (("rover", rv), ("bms", bm), ("garmin", gm), ("zeus", ze),
                                    ("cerbo", ce), ("climate", cl), ("weather", we))}
    return out
