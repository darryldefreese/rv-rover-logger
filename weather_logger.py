#!/usr/bin/env python3
"""GPS-based local weather logger using Open-Meteo (free, no API key).

Reads the latest valid GPS coordinates from mercedes-latest.json and logs
current outside temperature (°F), relative humidity (%), cloud cover (%),
and WMO weather code to weather-1hr.csv + weather-latest.json.
The original weather-1hr.csv file name retains the earlier hourly history.

Runs 24/7 every 10 minutes (even during Mercedes' overnight WebSocket quiet
window) using the last known GPS position so Outside Temp plots smoothly
all day on the Climate chart. Standard library only.
"""
from __future__ import annotations

import json
import os
import sys
import tempfile
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import csv_durable
from rover_logger import load_config_env

BASE = os.path.dirname(os.path.abspath(__file__))
load_config_env(os.path.join(BASE, "config.env"))


def _data_dir() -> str:
    return os.path.abspath(os.path.expanduser(os.environ.get("ROVER_DATA_DIR") or BASE))


ET = ZoneInfo(os.environ.get("ROVER_TZ") or "America/New_York")
MERCEDES_LATEST_PATH = os.path.abspath(os.path.expanduser(
    os.environ.get("MERCEDES_LATEST_PATH") or os.path.join(_data_dir(), "mercedes-latest.json")
))
WEATHER_CSV_PATH = os.path.abspath(os.path.expanduser(
    os.environ.get("WEATHER_CSV_PATH") or os.path.join(_data_dir(), "weather-1hr.csv")
))
WEATHER_LATEST_PATH = os.path.abspath(os.path.expanduser(
    os.environ.get("WEATHER_LATEST_PATH") or os.path.join(_data_dir(), "weather-latest.json")
))
OPEN_METEO_URL = "https://api.open-meteo.com/v1/forecast"

CSV_HEADER = [
    "timestamp_et", "lat_round", "lon_round",
    "outside_temp_f", "outside_humidity_pct", "cloud_cover_pct", "weather_code",
]


def _log(msg: str) -> None:
    now = datetime.now(ET).strftime("%Y-%m-%d %H:%M:%S")
    print(f"[{now}] {msg}", flush=True)


def _atomic_write_json(path: str | Path, payload: dict[str, Any], mode: int = 0o600) -> None:
    p = Path(path)
    p.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(prefix="." + p.name + ".", dir=str(p.parent))
    try:
        os.fchmod(fd, mode)
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(json.dumps(payload, indent=2, ensure_ascii=False) + "\n")
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, p)
        dfd = os.open(str(p.parent), os.O_RDONLY)
        try:
            os.fsync(dfd)
        finally:
            os.close(dfd)
    finally:
        try:
            os.unlink(tmp)
        except FileNotFoundError:
            pass


def read_latest_gps(path: str = MERCEDES_LATEST_PATH) -> tuple[float, float] | None:
    """Return (lat, lon) from mercedes-latest.json, or None if unavailable/invalid."""
    if not os.path.exists(path):
        return None
    try:
        data = json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    gps = data.get("gps") if isinstance(data, dict) else None
    if not isinstance(gps, dict):
        return None
    lat, lon = gps.get("lat"), gps.get("lon")
    try:
        lat_f, lon_f = float(lat), float(lon)
    except (TypeError, ValueError):
        return None
    if not (-90.0 <= lat_f <= 90.0 and -180.0 <= lon_f <= 180.0):
        return None
    return lat_f, lon_f


def fetch_open_meteo(lat: float, lon: float, timeout: float = 15.0) -> dict[str, Any]:
    """Fetch current outside weather from Open-Meteo for (lat, lon)."""
    params = urllib.parse.urlencode({
        "latitude": f"{lat:.4f}",
        "longitude": f"{lon:.4f}",
        "current": "temperature_2m,relative_humidity_2m,cloud_cover,weather_code",
        "temperature_unit": "fahrenheit",
    })
    url = f"{OPEN_METEO_URL}?{params}"
    req = urllib.request.Request(url, headers={"User-Agent": "rv-rover-logger/1.0"})
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        if resp.status != 200:
            raise RuntimeError(f"Open-Meteo HTTP {resp.status}")
        payload = json.loads(resp.read().decode("utf-8"))
    return parse_open_meteo_response(payload, lat, lon)


def parse_open_meteo_response(payload: dict[str, Any], lat: float, lon: float,
                              ts_et: str | None = None) -> dict[str, Any]:
    cur = payload.get("current") if isinstance(payload, dict) else None
    if not isinstance(cur, dict) or cur.get("temperature_2m") is None:
        raise ValueError("Open-Meteo response missing current.temperature_2m")

    def _f(k: str, ndigits: int | None = None):
        v = cur.get(k)
        if v is None:
            return None
        f = float(v)
        return round(f, ndigits) if ndigits is not None else f

    def _i(k: str):
        v = cur.get(k)
        return None if v is None else int(round(float(v)))

    return {
        "timestamp_et": ts_et or datetime.now(ET).strftime("%Y-%m-%d %H:%M:%S"),
        "lat_round": round(lat, 2),
        "lon_round": round(lon, 2),
        "outside_temp_f": _f("temperature_2m", 1),
        "outside_humidity_pct": _i("relative_humidity_2m"),
        "cloud_cover_pct": _i("cloud_cover"),
        "weather_code": _i("weather_code"),
    }


def weather_to_csv_row(rec: dict[str, Any]) -> list[Any]:
    return [
        rec["timestamp_et"],
        rec["lat_round"],
        rec["lon_round"],
        "" if rec["outside_temp_f"] is None else rec["outside_temp_f"],
        "" if rec["outside_humidity_pct"] is None else rec["outside_humidity_pct"],
        "" if rec["cloud_cover_pct"] is None else rec["cloud_cover_pct"],
        "" if rec["weather_code"] is None else rec["weather_code"],
    ]


def run_once(
    mercedes_latest_path: str = MERCEDES_LATEST_PATH,
    csv_path: str = WEATHER_CSV_PATH,
    latest_path: str = WEATHER_LATEST_PATH,
    fetcher=fetch_open_meteo,
) -> int:
    os.umask(0o077)
    coords = read_latest_gps(mercedes_latest_path)
    if coords is None:
        _log("No valid GPS coordinates in mercedes-latest.json yet; skipping weather poll.")
        return 0
    lat, lon = coords
    try:
        rec = fetcher(lat, lon)
    except (urllib.error.URLError, TimeoutError, ValueError, RuntimeError) as exc:
        _log(f"Weather fetch failed: {type(exc).__name__}: {exc}")
        return 1

    created = csv_durable.append_rows(csv_path, [weather_to_csv_row(rec)], header=CSV_HEADER, log=_log)
    if created:
        try:
            os.chmod(csv_path, 0o600)
        except OSError:
            pass
    _atomic_write_json(latest_path, rec, mode=0o600)
    _log(
        f"Logged weather: outside={rec['outside_temp_f']} F "
        f"rh={rec['outside_humidity_pct']}% cloud={rec['cloud_cover_pct']}% "
        f"wmo={rec['weather_code']}"
    )
    return 0


if __name__ == "__main__":
    sys.exit(run_once())
