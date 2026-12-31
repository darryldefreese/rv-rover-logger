"""Van-local time zone from GPS, looked up offline.

CSV logs stay stamped in America/New_York. This module only decides which
IANA zone the dashboard and push alerts should *display*, and which
coordinates the daylight bands should use.

Location order:
  1. latest valid GPS in mercedes-latest.json
  2. location.local.json next to the logs (gitignored, chmod 600)
  3. none -> display stays America/New_York and bands are omitted

The IANA zone comes from tzfpy (offline polygon lookup). The result is
cached in tz-cache.json and recomputed only when the position moves by
more than MOVE_KM.
"""
from __future__ import annotations

import json
import math
import os
import sys
from datetime import datetime
from zoneinfo import ZoneInfo

BASE = os.path.dirname(os.path.abspath(__file__))
ET_NAME = "America/New_York"
MOVE_KM = 25.0

_LIBS = os.path.join(BASE, ".tzlibs")
if os.path.isdir(_LIBS) and _LIBS not in sys.path:
    sys.path.insert(0, _LIBS)


def _data_dir():
    return os.environ.get("ROVER_DATA_DIR") or BASE


def latest_path():
    return os.path.abspath(os.path.expanduser(
        os.environ.get("MERCEDES_LATEST_PATH") or os.path.join(_data_dir(), "mercedes-latest.json")))


def config_path():
    return os.path.abspath(os.path.expanduser(
        os.environ.get("LOCATION_LOCAL_PATH") or os.path.join(_data_dir(), "location.local.json")))


def cache_path():
    return os.path.abspath(os.path.expanduser(
        os.environ.get("TZ_CACHE_PATH") or os.path.join(_data_dir(), "tz-cache.json")))


def history_path():
    return os.path.abspath(os.path.expanduser(
        os.environ.get("MERCEDES_CSV_PATH") or os.path.join(_data_dir(), "mercedes-1hr.csv")))


def valid_coord(lat, lon):
    try:
        lat_f, lon_f = float(lat), float(lon)
    except (TypeError, ValueError):
        return None
    if not (-90.0 <= lat_f <= 90.0 and -180.0 <= lon_f <= 180.0):
        return None
    if lat_f == 0.0 and lon_f == 0.0:
        return None
    return lat_f, lon_f


def _read_json(path):
    try:
        with open(path, "r", encoding="utf-8") as f:
            return json.load(f)
    except (OSError, ValueError):
        return None


def gps_from_latest(path=None):
    data = _read_json(path or latest_path())
    if not isinstance(data, dict):
        return None
    gps = data.get("gps")
    if not isinstance(gps, dict):
        return None
    return valid_coord(gps.get("lat"), gps.get("lon"))


def location_from_config(path=None):
    data = _read_json(path or config_path())
    if not isinstance(data, dict):
        return None
    if "lat" in data or "lon" in data:
        return valid_coord(data.get("lat"), data.get("lon"))
    gps = data.get("gps")
    if isinstance(gps, dict):
        return valid_coord(gps.get("lat"), gps.get("lon"))
    return None


def resolve_location(latest=None, config=None):
    """Return (lat, lon, source) or (None, None, None)."""
    gps = gps_from_latest(latest)
    if gps:
        return gps[0], gps[1], "gps"
    cfg = location_from_config(config)
    if cfg:
        return cfg[0], cfg[1], "config"
    return None, None, None


def haversine_km(lat1, lon1, lat2, lon2):
    r = 6371.0
    p1, p2 = math.radians(lat1), math.radians(lat2)
    dp = math.radians(lat2 - lat1)
    dl = math.radians(lon2 - lon1)
    a = math.sin(dp / 2) ** 2 + math.cos(p1) * math.cos(p2) * math.sin(dl / 2) ** 2
    return 2 * r * math.asin(min(1.0, math.sqrt(a)))


def lookup_zone(lat, lon):
    """Offline IANA lookup. Returns None if tzfpy is unavailable or the point has no zone."""
    try:
        import tzfpy
    except ImportError:
        return None
    try:
        name = tzfpy.get_tz(lng=float(lon), lat=float(lat))
    except Exception:
        return None
    if not name:
        return None
    try:
        ZoneInfo(name)
    except Exception:
        return None
    return name


def _zone_label(name, when=None):
    try:
        tz = ZoneInfo(name)
    except Exception:
        return "ET" if name == ET_NAME else name
    dt = when or datetime.now(tz)
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=tz)
    else:
        dt = dt.astimezone(tz)
    label = dt.tzname() or name
    if name == ET_NAME and label in ("EST", "EDT"):
        return label
    return label


def cached_zone(lat, lon, cache=None):
    path = cache or cache_path()
    prev = _read_json(path)
    if isinstance(prev, dict):
        old = valid_coord(prev.get("lat"), prev.get("lon"))
        name = prev.get("iana")
        if old and isinstance(name, str) and name:
            if haversine_km(old[0], old[1], lat, lon) <= MOVE_KM:
                try:
                    ZoneInfo(name)
                    return name, False
                except Exception:
                    pass
    name = lookup_zone(lat, lon)
    if not name:
        return None, False
    try:
        tmp = path + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump({"lat": lat, "lon": lon, "iana": name}, f)
        os.chmod(tmp, 0o600)
        os.replace(tmp, path)
    except OSError:
        pass
    return name, True


def display_zone(when=None):
    """Zone used for display. Never changes the system zone or CSV stamps.

    Returns dict: iana, label, source. source is gps, config, or default.
    """
    lat, lon, source = resolve_location()
    if lat is None:
        name = ET_NAME
        source = "default"
    else:
        name, _ = cached_zone(lat, lon)
        if not name:
            name = ET_NAME
            source = "default"
    return {"iana": name, "label": _zone_label(name, when), "source": source,
            "lat": lat, "lon": lon}


def public_display_zone(when=None):
    z = display_zone(when)
    return {"iana": z["iana"], "label": z["label"], "source": z["source"]}


def to_local(when, zone_name):
    """Convert an aware or naive-ET datetime to the display zone."""
    if when.tzinfo is None:
        when = when.replace(tzinfo=ZoneInfo(ET_NAME))
    return when.astimezone(ZoneInfo(zone_name))


def format_alert_stamp(when, zone=None):
    z = zone or display_zone(when if getattr(when, "tzinfo", None) else None)
    local = to_local(when, z["iana"])
    return local.strftime("%a %b %-d, %-I:%M %p") + " " + (local.tzname() or z["label"])


def load_history(path=None, tz=None):
    """GPS samples from mercedes-1hr.csv as [(unix, lat, lon)], oldest first."""
    import csv
    tz = tz or ZoneInfo(ET_NAME)
    path = path or history_path()
    out = []
    try:
        with open(path, "r", encoding="utf-8", newline="") as f:
            rows = csv.DictReader(f)
            for row in rows:
                coord = valid_coord(row.get("gps_lat"), row.get("gps_lon"))
                stamp = (row.get("timestamp_et") or "").strip()
                if not coord or not stamp:
                    continue
                try:
                    dt = datetime.strptime(stamp[:19], "%Y-%m-%d %H:%M:%S").replace(tzinfo=tz)
                except ValueError:
                    continue
                out.append((int(dt.timestamp()), coord[0], coord[1]))
    except OSError:
        return []
    out.sort()
    return out


def position_at(samples, t, fallback):
    """Position in effect at unix time t: last sample at or before t, else the first later sample."""
    if not samples:
        return fallback
    import bisect
    times = [s[0] for s in samples]
    i = bisect.bisect_right(times, t) - 1
    if i < 0:
        i = 0
    return samples[i][1], samples[i][2]
