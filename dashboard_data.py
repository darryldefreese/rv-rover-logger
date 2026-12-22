"""Read-only dashboard data builder for rover_api.py.

Reads the 1-minute CSV logs written by rover_logger.py, bms_logger.py and
garmin_logger.py and builds the compact columnar JSON served at
/api/dashboard. Never writes anything and never talks to any device.
"""
from __future__ import annotations

import bisect
import csv
import math
import os
from datetime import datetime, timedelta, timezone

LAT, LON = 33.9562, -83.9880  # Lawrenceville, GA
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
STATE_NAMES = {0: "Not Charging", 1: "Constant Current", 2: "MPPT", 3: "Equalize", 4: "Boost",
               5: "Float", 6: "Overcharge", 7: "Constant Voltage"}
DECIMALS = {"soc_pct": 0, "house_soc_pct": 0, "pv_w": 0, "power_w": 0, "shore_w": 0, "ac_input_w": 0,
            "ac_load_w": 0, "dc_load_w": 0, "house_power_w": 0, "state_code": 0, "shore_connected": 0,
            "inverting": 0, "engine_rpm": 0}


def _f(v):
    v = (v or "").strip()
    if not v:
        return None
    try:
        return float(v)
    except ValueError:
        return None


_cache: dict[str, tuple] = {}


def load(path: str, cols: dict[str, str], tz) -> dict:
    """Return {'t': [...unix], 'name': [...values]} sorted by time, cached by mtime/size."""
    try:
        st = os.stat(path)
    except OSError:
        return {"t": []}
    key = (st.st_mtime_ns, st.st_size)
    hit = _cache.get(path)
    if hit and hit[0] == key:
        return hit[1]
    recs = []
    try:
        with open(path, "r", encoding="utf-8", newline="") as f:
            for raw in csv.DictReader(f):
                try:
                    dt = datetime.strptime((raw.get("timestamp_et") or "").strip(),
                                           "%Y-%m-%d %H:%M:%S").replace(tzinfo=tz)
                except ValueError:
                    continue
                recs.append((int(dt.timestamp()), raw))
    except OSError:
        return {"t": []}
    # Drop clock-glitch rows: a row stamped > 1 day earlier than the latest
    # timestamp seen before it in file order (e.g. two 2026-12-10 rows on Dec 19).
    kept, max_t = [], None
    for t, raw in recs:
        if max_t is not None and t < max_t - 86400:
            continue
        kept.append((t, raw))
        max_t = t if max_t is None else max(max_t, t)
    recs = sorted(kept, key=lambda r: r[0])
    out: dict = {"t": [], "ts_et": []}
    for name in cols:
        out[name] = []
    last_t = None
    for t, raw in recs:
        if t == last_t:
            continue  # duplicate timestamp: keep first
        last_t = t
        out["t"].append(t)
        out["ts_et"].append(datetime.fromtimestamp(t, tz).strftime("%Y-%m-%d %H:%M:%S"))
        for name, col in cols.items():
            out[name].append((raw.get(col) or "").strip() or None if name == "status_hex"
                            else _f(raw.get(col)))
    if "state_code" in cols:
        out["state_name"] = [STATE_NAMES.get(int(c), "Unknown") if c is not None else None
                             for c in out["state_code"]]
    if "cell_min_v" in cols:
        # Filter single-sample garbled cell readings (e.g. 0.31 V / 24.43 V)
        lo, hi = [], []
        for a, b in zip(out["cell_min_v"], out["cell_max_v"]):
            ok = (a is not None and b is not None and CELL_OK[0] <= a <= CELL_OK[1]
                  and CELL_OK[0] <= b <= CELL_OK[1] and b >= a)
            lo.append(a if ok else None)
            hi.append(b if ok else None)
        out["cell_min_v"], out["cell_max_v"] = lo, hi
        out["spread_mv"] = [round((b - a) * 1000) if a is not None else None for a, b in zip(lo, hi)]
    _cache[path] = (key, out)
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


def sun_events(day, tz):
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
    noon=720-4*LON-eqt+off  # minutes local
    lat=math.radians(LAT)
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

def sky_bands(t0: int, t1: int, tz) -> list:
    # Build ordered list of (time, kind)
    evs = []
    end = datetime.fromtimestamp(t1, tz).date() + timedelta(days=1)
    d = datetime.fromtimestamp(t0, tz).date() - timedelta(days=1)
    while d <= end:
        dawn, rise, sset, dusk = sun_events(d, tz)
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


def build(paths: dict, hours_raw: str, tz) -> dict:
    now = int(datetime.now(tz).timestamp())
    rv = load(paths["rover"], ROVER_COLS, tz)
    bm = load(paths["bms"], BMS_COLS, tz)
    gm = load(paths["garmin"], GARMIN_COLS, tz)
    starts = [s["t"][0] for s in (rv, bm, gm) if s.get("t")]
    ends = [s["t"][-1] for s in (rv, bm, gm) if s.get("t")]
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
    full = hours is None or hours > 48
    out = {"ok": True, "hours": "all" if hours is None else hours, "tz": str(tz), "now": now,
           "t0": t0, "t1": t1, "downsampled": False}

    def pack(s, names, extra_keep=()):
        a, z = _win(s, t0 - 60, t1) if s.get("t") else (0, 0)
        idx = list(range(a, z))
        if full and len(idx) > TARGET_POINTS:
            # state transitions always kept
            trans = set()
            for k in extra_keep:
                v = s[k]
                for i in idx[1:]:
                    if v[i] != v[i - 1]:
                        trans.update((i - 1, i))
            idx = sorted(set(_minmax_pick(s["t"], [s[n] for n in names if n not in extra_keep], idx,
                                          TARGET_POINTS // 3)) | trans)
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
    if gm.get("t"):
        out["garmin"] = pack(gm, ["shore_connected", "shore_w", "ac_input_w", "ac_load_w", "dc_load_w",
                                  "house_power_w", "house_v", "house_a", "shore_limit_a", "engine_rpm"],
                             ("shore_connected",))
        a, z = _win(gm, t0 - 60, t1)
        out["shore"] = [[s - t0, e - t0, None if v is None else int(v)]
                        for s, e, v in _segments(gm["t"], gm["shore_connected"], a, z)]
    out["sky"] = [[s - t0, e - t0, k] for s, e, k in sky_bands(t0, t1, tz)]

    # ---- events -------------------------------------------------------
    ev = []

    def add(t, kind, text):
        if t0 <= t <= t1:
            ev.append({"t": t - t0, "ts": t, "kind": kind, "label": _fmt(tz, t), "text": text})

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
    live["zeus"] = {"connected": False}
    out["live"] = live
    out["coverage"] = {k: ([s["ts_et"][0], s["ts_et"][-1]] if s.get("t") else None)
                       for k, s in (("rover", rv), ("bms", bm), ("garmin", gm))}
    return out
