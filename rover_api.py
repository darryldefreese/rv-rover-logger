#!/usr/bin/env python3
"""Strictly read-only HTTP JSON API for Renogy Rover Boost 1-minute CSV telemetry.

Also serves the Lithionics BMS log: GET /bms/latest and GET /bms/csv, and the
Garmin EmpirBus power log: GET /garmin/latest and GET /garmin/csv, and the
ARCO Zeus alternator log: GET /zeus/latest and GET /zeus/csv, and the
Victron Cerbo GX log: GET /cerbo/latest and GET /cerbo/csv.

Dashboard (added for the lightweight web front end):
  GET /                      single-file HTML dashboard (dashboard.html)
  GET /api/dashboard?hours=  compact columnar JSON (12|24|48|168|all, default 48)
  GET /api/raw?source=&limit=  newest rows of one log (rover|bms|garmin|zeus|cerbo), limit 1-1000
  GET /snapshot.html?hours=    self-contained offline copy of the dashboard (download)
Graceful shutdown (RV Remote): POST /system/shutdown, GET /system/status.
Responses are gzip-compressed when the client sends Accept-Encoding: gzip.

Serves the CSV written by rover_logger.py; it never talks to Bluetooth itself.

Configuration (environment variables; optional config.env next to this script is
auto-loaded, real environment variables take precedence):

  ROVER_TZ         default America/New_York
  ROVER_DATA_DIR   default: this script's directory
  ROVER_CSV_PATH   default: <ROVER_DATA_DIR>/rover-1min.csv
  ROVER_API_HOST   default 0.0.0.0
  ROVER_API_PORT   default 8582
  BMS_CSV_PATH     default: <ROVER_DATA_DIR>/bms-1min.csv
  GARMIN_CSV_PATH  default: <ROVER_DATA_DIR>/garmin-1min.csv
  ZEUS_CSV_PATH    default: <ROVER_DATA_DIR>/zeus-1min.csv
  CERBO_CSV_PATH   default: <ROVER_DATA_DIR>/cerbo-1min.csv
"""

from __future__ import annotations

import csv
import gzip
import subprocess
import threading
import json
import os
import re
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from datetime import datetime, timedelta
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlparse
from zoneinfo import ZoneInfo

from rover_logger import load_config_env
import dashboard_data  # shared config.env loader (stdlib only)
import restart_log
import csv_durable  # tolerant CSV reading (NUL bytes / bad lines)

BASE = os.path.dirname(os.path.abspath(__file__))
load_config_env(os.path.join(BASE, "config.env"))


def _data_dir() -> str:
    return os.path.abspath(os.path.expanduser(os.environ.get("ROVER_DATA_DIR") or BASE))


HOST = os.environ.get("ROVER_API_HOST") or "0.0.0.0"
PORT = int(os.environ.get("ROVER_API_PORT") or "8582")
CSV_PATH = os.path.abspath(os.path.expanduser(
    os.environ.get("ROVER_CSV_PATH") or os.path.join(_data_dir(), "rover-1min.csv")))
ET = ZoneInfo(os.environ.get("ROVER_TZ") or "America/New_York")
STALE_THRESHOLD_SECONDS = 300
MAX_HISTORY_POINTS = 360


def parse_row(row: dict[str, str]) -> dict | None:
    try:
        ts_str = (row.get("timestamp_et") or "").strip()
        if not ts_str:
            return None
        dt = datetime.strptime(ts_str, "%Y-%m-%d %H:%M:%S").replace(tzinfo=ET)
        return {
            "dt": dt,
            "timestamp_et": ts_str,
            "timestamp_iso": dt.isoformat(),
            "battery_v": float(row["battery_v"]),
            "rover_soc_pct": int(float(row["rover_soc_pct"])),
            "charge_a": float(row["charge_a"]),
            "pv_v": float(row["pv_v"]),
            "pv_a": float(row["pv_a"]),
            "pv_w": int(float(row["pv_w"])),
            "state_code": int(float(row["state_code"])),
            "state_name": (row.get("state_name") or "").strip() or "Unknown",
            "controller_temp_c": int(float(row["controller_temp_c"])),
            "battery_temp_c": int(float(row["battery_temp_c"])),
            "today_min_v": float(row["today_min_v"]),
            "today_max_v": float(row["today_max_v"]),
            "today_max_a": float(row["today_max_a"]),
            "today_max_w": int(float(row["today_max_w"])),
            "today_ah": int(float(row["today_ah"])),
            "today_wh": int(float(row["today_wh"])),
            "faults_hex": (row.get("faults_hex") or "00000000").strip(),
            "connect_s": float(row["connect_s"]),
        }
    except (KeyError, ValueError, TypeError):
        return None


def read_all_rows() -> list[dict]:
    if not os.path.exists(CSV_PATH):
        return []
    rows: list[dict] = []
    with csv_durable.open_csv_text(CSV_PATH) as f:
        reader = csv.DictReader(f)
        for raw in csv_durable.safe_rows(reader):
            parsed = parse_row(raw)
            if parsed is not None:
                rows.append(parsed)
    return rows


def downsample(points: list[dict], max_points: int) -> list[dict]:
    n = len(points)
    if n <= max_points or max_points < 2:
        return points
    step = (n - 1) / (max_points - 1)
    indices = [round(i * step) for i in range(max_points)]
    # Deduplicate while preserving order
    seen: set[int] = set()
    out: list[dict] = []
    for idx in indices:
        if idx not in seen:
            seen.add(idx)
            out.append(points[idx])
    return out


class RoverHTTPServer(ThreadingHTTPServer):
    allow_reuse_address = True
    daemon_threads = True

BMS_CSV_PATH = os.path.abspath(os.path.expanduser(
    os.environ.get("BMS_CSV_PATH") or os.path.join(_data_dir(), "bms-1min.csv")))


GARMIN_CSV_PATH = os.path.abspath(os.path.expanduser(
    os.environ.get("GARMIN_CSV_PATH") or os.path.join(_data_dir(), "garmin-1min.csv")))

RESTARTS_CSV_PATH = restart_log.restarts_path(_data_dir())

ZEUS_CSV_PATH = os.path.abspath(os.path.expanduser(
    os.environ.get("ZEUS_CSV_PATH") or os.path.join(_data_dir(), "zeus-1min.csv")))
CERBO_CSV_PATH = os.path.abspath(os.path.expanduser(
    os.environ.get("CERBO_CSV_PATH") or os.path.join(_data_dir(), "cerbo-1min.csv")))
CLIMATE_CSV_PATH = os.path.abspath(os.path.expanduser(
    os.environ.get("CLIMATE_CSV_PATH") or os.path.join(_data_dir(), "climate-1min.csv")))
MERCEDES_CSV_PATH = os.path.abspath(os.path.expanduser(
    os.environ.get("MERCEDES_CSV_PATH") or os.path.join(_data_dir(), "mercedes-1hr.csv")))
MERCEDES_LATEST_PATH = os.path.abspath(os.path.expanduser(
    os.environ.get("MERCEDES_LATEST_PATH") or os.path.join(_data_dir(), "mercedes-latest.json")))
WEATHER_CSV_PATH = os.path.abspath(os.path.expanduser(
    os.environ.get("WEATHER_CSV_PATH") or os.path.join(_data_dir(), "weather-1hr.csv")))
WEATHER_LATEST_PATH = os.path.abspath(os.path.expanduser(
    os.environ.get("WEATHER_LATEST_PATH") or os.path.join(_data_dir(), "weather-latest.json")))
MERCEDES_STALE_SECONDS = 9 * 3600  # allows 7-hour overnight quiet window + buffer


def _num(v: str):
    v = (v or "").strip()
    if v == "":
        return None
    try:
        f = float(v)
        return int(f) if f.is_integer() and "." not in v else f
    except ValueError:
        return v


def read_bms_latest() -> dict | None:
    """Last row of bms-1min.csv (written by bms_logger.py); never touches Bluetooth."""
    if not os.path.exists(BMS_CSV_PATH):
        return None
    last = None
    with csv_durable.open_csv_text(BMS_CSV_PATH) as f:
        for raw in csv_durable.safe_rows(csv.DictReader(f)):
            if (raw.get("timestamp_et") or "").strip():
                last = raw
    if last is None:
        return None
    out: dict = {}
    for k, v in last.items():
        if k is None:
            continue
        if k in ("mod1_cells_v", "mod2_cells_v"):
            out[k] = [float(x) for x in (v or "").split()] if v else []
        elif k in ("timestamp_et", "direction", "status_hex", "status_flags", "summary_hex",
                   "summary_raw", "modules_raw", "primary_raw", "mod1_id", "mod2_id",
                   "mod1_temps_raw", "mod2_temps_raw"):
            out[k] = v
        else:
            out[k] = _num(v)
    try:
        dt = datetime.strptime(out["timestamp_et"], "%Y-%m-%d %H:%M:%S").replace(tzinfo=ET)
        out["timestamp_iso"] = dt.isoformat()
        out["age_seconds"] = max(0, int((datetime.now(ET) - dt).total_seconds()))
        out["stale"] = out["age_seconds"] > STALE_THRESHOLD_SECONDS
    except (KeyError, ValueError):
        pass
    flags = out.get("status_flags") or ""
    out["status_flags"] = [x.strip() for x in flags.split(";") if x.strip()]
    return out


def read_garmin_latest() -> dict | None:
    """Last row of garmin-1min.csv (written by garmin_logger.py); never touches the Garmin controller."""
    if not os.path.exists(GARMIN_CSV_PATH):
        return None
    last = None
    with csv_durable.open_csv_text(GARMIN_CSV_PATH) as f:
        for raw in csv_durable.safe_rows(csv.DictReader(f)):
            if (raw.get("timestamp_et") or "").strip():
                last = raw
    if last is None:
        return None
    out: dict = {k: (v if k == "timestamp_et" else _num(v)) for k, v in last.items() if k is not None}
    try:
        dt = datetime.strptime(out["timestamp_et"], "%Y-%m-%d %H:%M:%S").replace(tzinfo=ET)
        out["timestamp_iso"] = dt.isoformat()
        out["age_seconds"] = max(0, int((datetime.now(ET) - dt).total_seconds()))
        out["stale"] = out["age_seconds"] > STALE_THRESHOLD_SECONDS
    except (KeyError, ValueError):
        pass
    return out


ZEUS_TEXT_COLS = ("timestamp_et", "raw_state_b3", "d000_hex", "d002_hex", "d003_hex")


def read_zeus_latest() -> dict | None:
    """Last row of zeus-1min.csv (written by zeus_logger.py); never touches Bluetooth."""
    if not os.path.exists(ZEUS_CSV_PATH):
        return None
    last = None
    with csv_durable.open_csv_text(ZEUS_CSV_PATH) as f:
        for raw in csv_durable.safe_rows(csv.DictReader(f)):
            if (raw.get("timestamp_et") or "").strip():
                last = raw
    if last is None:
        return None
    out: dict = {k: (v if k in ZEUS_TEXT_COLS else _num(v)) for k, v in last.items() if k is not None}
    try:
        dt = datetime.strptime(out["timestamp_et"], "%Y-%m-%d %H:%M:%S").replace(tzinfo=ET)
        out["timestamp_iso"] = dt.isoformat()
        out["age_seconds"] = max(0, int((datetime.now(ET) - dt).total_seconds()))
        out["stale"] = out["age_seconds"] > STALE_THRESHOLD_SECONDS
    except (KeyError, ValueError):
        pass
    return out



CERBO_TEXT_COLS = (
    "timestamp_et", "relay1_label", "relay2_label", "relay2_function_name",
    "vebus_state_name", "vebus_mode_name", "vebus_alarms", "bms_alarms", "system_state_name",
)


def read_cerbo_latest() -> dict | None:
    """Last row of cerbo-1min.csv (written by cerbo_logger.py); never talks to the Cerbo."""
    if not os.path.exists(CERBO_CSV_PATH):
        return None
    last = None
    with csv_durable.open_csv_text(CERBO_CSV_PATH) as f:
        for raw in csv_durable.safe_rows(csv.DictReader(f)):
            if (raw.get("timestamp_et") or "").strip():
                last = raw
    if last is None:
        return None
    out: dict = {k: (v if k in CERBO_TEXT_COLS else _num(v)) for k, v in last.items() if k is not None}
    try:
        dt = datetime.strptime(out["timestamp_et"], "%Y-%m-%d %H:%M:%S").replace(tzinfo=ET)
        out["timestamp_iso"] = dt.isoformat()
        out["age_seconds"] = max(0, int((datetime.now(ET) - dt).total_seconds()))
        out["stale"] = out["age_seconds"] > STALE_THRESHOLD_SECONDS
    except (KeyError, ValueError):
        pass
    return out


DASHBOARD_HTML = os.path.join(BASE, "dashboard.html")
RAW_DEFAULT_LIMIT = 100
RAW_MAX_LIMIT = 1000


SNAPSHOT_RAW_ROWS = 250  # newest rows per source embedded for the offline Raw Data tab


def _paths() -> dict:
    return {"rover": CSV_PATH, "bms": BMS_CSV_PATH, "garmin": GARMIN_CSV_PATH, "zeus": ZEUS_CSV_PATH,
            "cerbo": CERBO_CSV_PATH, "restarts": RESTARTS_CSV_PATH,
            "climate": CLIMATE_CSV_PATH, "weather": WEATHER_CSV_PATH}


_FORBIDDEN_MB_KEYS = {"access_token", "refresh_token", "token", "vin", "fin", "device_guid", "password"}


def _sanitize_mercedes(obj):
    if isinstance(obj, dict):
        return {k: _sanitize_mercedes(v) for k, v in obj.items() if k.lower() not in _FORBIDDEN_MB_KEYS}
    if isinstance(obj, list):
        return [_sanitize_mercedes(x) for x in obj]
    return obj


def _age_seconds(ts_str: str | None) -> int | None:
    if not ts_str:
        return None
    try:
        dt = datetime.strptime(ts_str.strip(), "%Y-%m-%d %H:%M:%S").replace(tzinfo=ET)
        return max(0, int((datetime.now(ET) - dt).total_seconds()))
    except ValueError:
        return None


def read_weather_latest() -> dict | None:
    if os.path.exists(WEATHER_LATEST_PATH):
        try:
            with open(WEATHER_LATEST_PATH, "r", encoding="utf-8") as f:
                data = json.load(f)
            if isinstance(data, dict) and data.get("timestamp_et"):
                return {
                    "timestamp_et": data.get("timestamp_et"),
                    "age_s": _age_seconds(data.get("timestamp_et")),
                    "outside_temp_f": data.get("outside_temp_f"),
                    "outside_humidity_pct": data.get("outside_humidity_pct"),
                    "cloud_cover_pct": data.get("cloud_cover_pct"),
                    "weather_code": data.get("weather_code"),
                }
        except (OSError, ValueError):
            pass
    if not os.path.exists(WEATHER_CSV_PATH):
        return None
    last = None
    with csv_durable.open_csv_text(WEATHER_CSV_PATH) as f:
        for row in csv_durable.safe_rows(csv.DictReader(f)):
            if (row.get("timestamp_et") or "").strip():
                last = row
    if not last:
        return None
    ts = last["timestamp_et"].strip()
    return {
        "timestamp_et": ts,
        "age_s": _age_seconds(ts),
        "outside_temp_f": _num(last.get("outside_temp_f")),
        "outside_humidity_pct": _num(last.get("outside_humidity_pct")),
        "cloud_cover_pct": _num(last.get("cloud_cover_pct")),
        "weather_code": _num(last.get("weather_code")),
    }


def read_mercedes_latest() -> dict | None:
    mb = None
    if os.path.exists(MERCEDES_LATEST_PATH):
        try:
            with open(MERCEDES_LATEST_PATH, "r", encoding="utf-8") as f:
                raw = json.load(f)
            if isinstance(raw, dict):
                mb = _sanitize_mercedes(raw)
        except (OSError, ValueError):
            mb = None
    weather = read_weather_latest()
    if mb is None and weather is None:
        return None
    payload: dict = {}
    if mb is not None:
        payload.update(mb)
        age = _age_seconds(mb.get("timestamp_et"))
        payload["age_s"] = age
        payload["stale"] = (age is None) or (age > MERCEDES_STALE_SECONDS)
    if weather is not None:
        payload["weather"] = weather
    return payload


def build_snapshot(hours_raw: str) -> tuple[bytes, str]:
    """dashboard.html with the dashboard JSON (and raw rows) inlined; works offline via file://."""
    with open(DASHBOARD_HTML, "r", encoding="utf-8") as f:
        html = f.read()
    data = dashboard_data.build(_paths(), hours_raw, ET)
    raw = {}
    for src in ("rover", "bms", "garmin", "zeus", "cerbo", "climate"):
        r = read_raw(src, SNAPSHOT_RAW_ROWS)
        raw[src] = r if r is not None else {"ok": False, "error": "csv not found"}
    now = datetime.now(ET)
    snap = {"captured_et": now.strftime("%Y-%m-%d %H:%M:%S"),
            "captured_iso": now.isoformat(timespec="seconds"),
            "hours": data.get("hours"), "dashboard": data, "raw": raw}
    payload = json.dumps(snap, separators=(",", ":"), ensure_ascii=False)
    # Never let embedded text close the <script> element or start an HTML comment.
    payload = payload.replace("<", "\\u003c").replace("\u2028", "\\u2028").replace("\u2029", "\\u2029")
    tag = "<script>window.__SNAPSHOT__=" + payload + ";</script>\n"
    marker = "<script>\n(function(){"
    if marker in html:
        html = html.replace(marker, tag + marker, 1)
    else:
        html = html.replace("</body>", tag + "</body>", 1)
    name = "rv-power-snapshot-" + now.strftime("%Y-%m-%d-%H%M") + "-ET.html"
    return html.encode("utf-8"), name


def read_raw(source: str, limit: int) -> dict | None:
    paths = {"rover": CSV_PATH, "bms": BMS_CSV_PATH, "garmin": GARMIN_CSV_PATH, "zeus": ZEUS_CSV_PATH,
             "cerbo": CERBO_CSV_PATH, "climate": CLIMATE_CSV_PATH,
             "mercedes": MERCEDES_CSV_PATH, "weather": WEATHER_CSV_PATH}
    path = paths.get(source)
    if path is None:
        return None
    if not os.path.exists(path):
        return {"ok": False, "error": "csv not found"}
    with csv_durable.open_csv_text(path) as f:
        rows = [r for r in csv_durable.safe_rows(csv.reader(f)) if r and any(x.strip() for x in r)]
    if not rows:
        return {"ok": True, "source": source, "columns": [], "rows": [], "total": 0}
    header, body = rows[0], rows[1:]
    body = [r for r in body if r[0] != header[0]]
    # Newest first by timestamp string (the format sorts chronologically); stable for ties.
    order = sorted(range(len(body)), key=lambda i: (body[i][0], i), reverse=True)
    picked = [body[i] for i in order[:limit]]
    width = len(header)
    picked = [(r + [""] * width)[:width] for r in picked]
    return {"ok": True, "source": source, "limit": limit, "total": len(body),
            "columns": header, "rows": picked}



# ---------------------------------------------------------------------------
# Graceful shutdown (RV Remote "Shut down Pi")
#
# POST /system/shutdown with JSON body {"confirm": "shutdown"} records a
# graceful_shutdown row in logger-restarts.csv, answers 202, and about
# SHUTDOWN_DELAY_S later runs sync + a passwordless sudo power-off in a detached
# process. GET /system/status reports uptime and whether shutdown is permitted.
# SHUTDOWN_DRY_RUN=1 (or DRY_RUN=1) records the row and logs, but never powers off.
# This only powers off the Pi itself; it never talks to any RV device.
# ---------------------------------------------------------------------------

SHUTDOWN_DELAY_S = float(os.environ.get("SHUTDOWN_DELAY_S") or "2")
SHUTDOWN_COMMANDS = (
    ["sudo", "-n", "/usr/sbin/shutdown", "-h", "now"],
    ["sudo", "-n", "/usr/bin/systemctl", "poweroff"],
)
MAX_SHUTDOWN_BODY = 1024
_shutdown_lock = threading.Lock()
_shutdown_pending = False


def shutdown_dry_run() -> bool:
    for key in ("SHUTDOWN_DRY_RUN", "DRY_RUN"):
        if (os.environ.get(key) or "").strip().lower() in ("1", "true", "yes", "on"):
            return True
    return False


def _api_log(msg: str) -> None:
    print(f"[{datetime.now(ET).strftime('%Y-%m-%d %H:%M:%S')}] {msg}", flush=True)


def shutdown_permitted() -> bool:
    """True if sudo would allow the power-off without a password (checked, never run)."""
    for cmd in SHUTDOWN_COMMANDS:
        try:
            r = subprocess.run(["sudo", "-n", "-l", *cmd[2:]], capture_output=True, text=True, timeout=5)
        except (OSError, subprocess.SubprocessError):
            continue
        if r.returncode == 0:
            return True
    return False


def run_shutdown(dry_run: bool, delay_s: float = SHUTDOWN_DELAY_S, log=_api_log) -> bool:
    """Runs in the detached child: wait, sync, then power off (unless dry run)."""
    import time
    time.sleep(max(0.0, delay_s))
    try:
        subprocess.run(["sync"], timeout=30)
    except (OSError, subprocess.SubprocessError):
        pass
    if dry_run:
        log("shutdown: DRY RUN, power-off skipped")
        return True
    for cmd in SHUTDOWN_COMMANDS:
        try:
            r = subprocess.run(cmd, capture_output=True, text=True, timeout=60)
        except (OSError, subprocess.SubprocessError) as exc:
            log(f"shutdown: {' '.join(cmd)} failed: {exc}")
            continue
        if r.returncode == 0:
            log(f"shutdown: requested via {' '.join(cmd)}")
            return True
        log(f"shutdown: {' '.join(cmd)} exited {r.returncode}: {(r.stderr or '').strip()[:200]}")
    log("shutdown: could not power off (sudoers rule missing?)")
    return False


def spawn_shutdown(dry_run: bool) -> None:
    """Start the delayed power-off in its own session so it survives this request."""
    args = [sys.executable, os.path.abspath(__file__), "--shutdown-worker",
            "1" if dry_run else "0", f"{SHUTDOWN_DELAY_S:g}"]
    subprocess.Popen(args, stdin=subprocess.DEVNULL, stdout=None, stderr=None,
                     start_new_session=True, close_fds=True, cwd=BASE)


def request_shutdown(source: str = "rv_remote") -> tuple[int, dict]:
    """Record the marker, schedule the power-off, return (status, payload)."""
    global _shutdown_pending
    dry = shutdown_dry_run()
    with _shutdown_lock:
        if _shutdown_pending:
            return 202, {"ok": True, "status": "shutting_down", "already_pending": True}
        if not dry and not shutdown_permitted():
            return 503, {"ok": False, "error": "shutdown not permitted on the Pi"}
        marker = True
        try:
            row = restart_log.record_graceful_shutdown(RESTARTS_CSV_PATH, ET, source=source)
            _api_log(f"shutdown: recorded graceful_shutdown at {row['timestamp_et']} ET"
                     + (" (dry run)" if dry else ""))
        except Exception as exc:
            marker = False
            _api_log(f"shutdown: could not record marker: {exc}")
        try:
            spawn_shutdown(dry)
        except OSError as exc:
            _api_log(f"shutdown: could not start shutdown worker: {exc}")
            return 500, {"ok": False, "error": "could not start shutdown"}
        _shutdown_pending = True
    payload = {"ok": True, "status": "shutting_down", "marker": marker}
    if dry:
        payload["dry_run"] = True
    return 202, payload


class RoverHandler(BaseHTTPRequestHandler):
    def log_message(self, format: str, *args) -> None:
        # Compact timestamped stdout logging
        now = datetime.now(ET).strftime("%Y-%m-%d %H:%M:%S")
        sys.stdout.write(f"[{now}] {self.address_string()} {format % args}\n")
        sys.stdout.flush()

    def _wants_gzip(self) -> bool:
        ae = (self.headers.get("Accept-Encoding") or "").lower()
        for part in ae.split(","):
            bits = [x.strip() for x in part.split(";")]
            if bits[0] in ("gzip", "*") and not any(b.replace(" ", "") == "q=0" for b in bits[1:]):
                return True
        return False

    def _send_common_headers(self, content_type: str, extra: dict[str, str] | None = None) -> None:
        self.send_header("Content-Type", content_type)
        self.send_header("Access-Control-Allow-Origin", "*")
        self.send_header("Access-Control-Allow-Methods", "GET, OPTIONS")
        self.send_header("Access-Control-Allow-Headers", "Content-Type")
        self.send_header("Cache-Control", "no-store")
        if extra:
            for k, v in extra.items():
                self.send_header(k, v)

    def _send_body(self, status: int, content_type: str, body: bytes,
                   extra: dict[str, str] | None = None) -> None:
        headers = dict(extra or {})
        headers["Vary"] = "Accept-Encoding"
        if len(body) >= 512 and self._wants_gzip():
            body = gzip.compress(body, compresslevel=6, mtime=0)
            headers["Content-Encoding"] = "gzip"
        headers["Content-Length"] = str(len(body))
        self.send_response(status)
        self._send_common_headers(content_type, headers)
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(body)

    def _send_json(self, status: int, payload: dict) -> None:
        body = (json.dumps(payload, separators=(",", ":")) + "\n").encode("utf-8")
        self._send_body(status, "application/json; charset=utf-8", body)

    def _send_file(self, path: str, content_type: str, extra: dict[str, str] | None = None) -> None:
        with open(path, "rb") as f:
            body = f.read()
        self._send_body(200, content_type, body, extra)

    def do_OPTIONS(self) -> None:
        self.send_response(204)
        self._send_common_headers("text/plain; charset=utf-8", {"Content-Length": "0"})
        self.end_headers()

    def do_GET(self) -> None:
        parsed = urlparse(self.path)
        path = parsed.path.rstrip("/") or "/"

        if path == "/":
            if not os.path.exists(DASHBOARD_HTML):
                self._send_json(404, {"ok": False, "error": "dashboard not installed"})
                return
            self._send_file(DASHBOARD_HTML, "text/html; charset=utf-8")
            return

        if path == "/snapshot.html":
            qs = parse_qs(parsed.query)
            hours_raw = (qs.get("hours") or ["48"])[0]
            try:
                body, name = build_snapshot(hours_raw)
            except Exception as exc:
                self._send_json(500, {"ok": False, "error": f"snapshot error: {exc}"})
                return
            self._send_body(200, "text/html; charset=utf-8", body,
                            {"Content-Disposition": f'attachment; filename="{name}"'})
            return

        if path == "/api/dashboard":
            qs = parse_qs(parsed.query)
            hours_raw = (qs.get("hours") or ["48"])[0]
            tab = (qs.get("tab") or [""])[0].strip().lower() or None
            if tab in ("all", "full"):
                tab = None
            since = None
            since_raw = (qs.get("since") or [""])[0].strip()
            if since_raw:
                try:
                    since = int(float(since_raw))
                except ValueError:
                    since = None
            weather_since = None
            weather_raw = (qs.get("wsince") or [""])[0].strip()
            if weather_raw:
                try:
                    weather_since = int(weather_raw)
                except ValueError:
                    weather_since = None
            try:
                payload = dashboard_data.build(_paths(), hours_raw, ET, tab=tab, since=since,
                                               weather_since=weather_since)
            except Exception as exc:  # never take the API down over a dashboard error
                self._send_json(500, {"ok": False, "error": f"dashboard error: {exc}"})
                return
            self._send_json(200, payload)
            return

        if path == "/api/raw":
            qs = parse_qs(parsed.query)
            source = (qs.get("source") or ["rover"])[0].strip().lower()
            try:
                limit = int((qs.get("limit") or [str(RAW_DEFAULT_LIMIT)])[0])
            except ValueError:
                limit = RAW_DEFAULT_LIMIT
            limit = max(1, min(RAW_MAX_LIMIT, limit))
            payload = read_raw(source, limit)
            if payload is None:
                self._send_json(400, {"ok": False, "error": "source must be rover, bms, garmin, zeus, cerbo or climate"})
                return
            self._send_json(200 if payload.get("ok") else 404, payload)
            return

        if path == "/api/mercedes":
            latest = read_mercedes_latest()
            if latest is None:
                self._send_json(503, {"ok": False, "error": "no Mercedes readings yet"})
                return
            self._send_json(200, {"ok": True, **latest})
            return

        if path == "/health":
            self._send_json(200, {"ok": True})
            return

        if path == "/system/status":
            up = restart_log.uptime_s()
            self._send_json(200, {"ok": True, "uptime_s": None if up is None else int(up),
                                  "shutdown_pending": _shutdown_pending,
                                  "shutdown_available": shutdown_dry_run() or shutdown_permitted()})
            return

        if path == "/system/shutdown":
            self._send_json(405, {"ok": False, "error": "use POST"})
            return

        if path == "/rover/latest":
            rows = read_all_rows()
            if not rows:
                self._send_json(503, {"ok": False, "error": "no readings yet"})
                return
            latest = rows[-1]
            now = datetime.now(ET)
            age_seconds = max(0, int((now - latest["dt"]).total_seconds()))
            payload = {
                "ok": True,
                "timestamp_et": latest["timestamp_et"],
                "timestamp_iso": latest["timestamp_iso"],
                "age_seconds": age_seconds,
                "stale": age_seconds > STALE_THRESHOLD_SECONDS,
                "battery_v": latest["battery_v"],
                "rover_soc_pct": latest["rover_soc_pct"],
                "charge_a": latest["charge_a"],
                "pv_v": latest["pv_v"],
                "pv_a": latest["pv_a"],
                "pv_w": latest["pv_w"],
                "state_code": latest["state_code"],
                "state_name": latest["state_name"],
                "controller_temp_c": latest["controller_temp_c"],
                "battery_temp_c": latest["battery_temp_c"],
                "today_min_v": latest["today_min_v"],
                "today_max_v": latest["today_max_v"],
                "today_max_a": latest["today_max_a"],
                "today_max_w": latest["today_max_w"],
                "today_ah": latest["today_ah"],
                "today_wh": latest["today_wh"],
                "faults_hex": latest["faults_hex"],
                "connect_s": latest["connect_s"],
            }
            self._send_json(200, payload)
            return

        if path == "/rover/history":
            qs = parse_qs(parsed.query)
            hours_raw = (qs.get("hours") or ["24"])[0]
            try:
                hours = int(float(hours_raw))
            except ValueError:
                hours = 24
            hours = max(1, min(168, hours))

            rows = read_all_rows()
            cutoff = datetime.now(ET) - timedelta(hours=hours)
            points = [
                {
                    "t": r["timestamp_iso"],
                    "pv_w": r["pv_w"],
                    "pv_v": r["pv_v"],
                    "battery_v": r["battery_v"],
                    "charge_a": r["charge_a"],
                    "state_code": r["state_code"],
                    "today_wh": r["today_wh"],
                }
                for r in rows
                if r["dt"] >= cutoff
            ]
            points = downsample(points, MAX_HISTORY_POINTS)
            self._send_json(
                200,
                {
                    "ok": True,
                    "hours": hours,
                    "count": len(points),
                    "points": points,
                },
            )
            return

        if path == "/rover/csv":
            if not os.path.exists(CSV_PATH):
                self._send_json(404, {"ok": False, "error": "csv not found"})
                return
            self._send_file(CSV_PATH, "text/csv; charset=utf-8",
                            {"Content-Disposition": 'attachment; filename="rover-1min.csv"'})
            return

        if path == "/bms/latest":
            latest = read_bms_latest()
            if latest is None:
                self._send_json(503, {"ok": False, "error": "no BMS readings yet"})
                return
            self._send_json(200, {"ok": True, **latest})
            return

        if path == "/bms/csv":
            if not os.path.exists(BMS_CSV_PATH):
                self._send_json(404, {"ok": False, "error": "csv not found"})
                return
            self._send_file(BMS_CSV_PATH, "text/csv; charset=utf-8",
                            {"Content-Disposition": 'attachment; filename="bms-1min.csv"'})
            return

        if path == "/garmin/latest":
            latest = read_garmin_latest()
            if latest is None:
                self._send_json(503, {"ok": False, "error": "no Garmin readings yet"})
                return
            self._send_json(200, {"ok": True, **latest})
            return

        if path == "/garmin/csv":
            if not os.path.exists(GARMIN_CSV_PATH):
                self._send_json(404, {"ok": False, "error": "csv not found"})
                return
            self._send_file(GARMIN_CSV_PATH, "text/csv; charset=utf-8",
                            {"Content-Disposition": 'attachment; filename="garmin-1min.csv"'})
            return

        if path == "/zeus/latest":
            latest = read_zeus_latest()
            if latest is None:
                self._send_json(503, {"ok": False, "error": "no Zeus readings yet"})
                return
            self._send_json(200, {"ok": True, **latest})
            return

        if path == "/zeus/csv":
            if not os.path.exists(ZEUS_CSV_PATH):
                self._send_json(404, {"ok": False, "error": "csv not found"})
                return
            self._send_file(ZEUS_CSV_PATH, "text/csv; charset=utf-8",
                            {"Content-Disposition": 'attachment; filename="zeus-1min.csv"'})
            return


        if path == "/cerbo/latest":
            latest = read_cerbo_latest()
            if latest is None:
                self._send_json(503, {"ok": False, "error": "no Cerbo readings yet"})
                return
            self._send_json(200, {"ok": True, **latest})
            return

        if path == "/cerbo/csv":
            if not os.path.exists(CERBO_CSV_PATH):
                self._send_json(404, {"ok": False, "error": "csv not found"})
                return
            self._send_file(CERBO_CSV_PATH, "text/csv; charset=utf-8",
                            {"Content-Disposition": 'attachment; filename="cerbo-1min.csv"'})
            return

        self._send_json(404, {"ok": False, "error": "not found"})

    def _method_not_allowed(self) -> None:
        self._send_json(405, {"ok": False, "error": "method not allowed"})

    def do_POST(self) -> None:
        path = urlparse(self.path).path.rstrip("/") or "/"
        if path != "/system/shutdown":
            self._method_not_allowed()
            return
        try:
            length = int(self.headers.get("Content-Length") or "0")
        except ValueError:
            length = -1
        if length <= 0 or length > MAX_SHUTDOWN_BODY:
            self._send_json(400, {"ok": False, "error": 'JSON body {"confirm":"shutdown"} required'})
            return
        try:
            body = json.loads(self.rfile.read(length).decode("utf-8"))
        except (ValueError, UnicodeDecodeError):
            body = None
        if not isinstance(body, dict) or body.get("confirm") != "shutdown":
            self._send_json(400, {"ok": False, "error": 'JSON body {"confirm":"shutdown"} required'})
            return
        source = body.get("source")
        source = source if isinstance(source, str) and re.fullmatch(r"[a-z0-9_]{1,32}", source) else "rv_remote"
        status, payload = request_shutdown(source)
        self._send_json(status, payload)

    do_PUT = _method_not_allowed
    do_PATCH = _method_not_allowed
    do_DELETE = _method_not_allowed


def main() -> None:
    server = RoverHTTPServer((HOST, PORT), RoverHandler)
    def _log(msg: str) -> None:
        print(f"[{datetime.now(ET).strftime('%Y-%m-%d %H:%M:%S')}] {msg}", flush=True)

    try:
        restart_log.record_startup(_data_dir(), ET, os.path.join(BASE, "api.log"),
                                   [CSV_PATH, BMS_CSV_PATH, GARMIN_CSV_PATH], log=_log)
    except Exception as exc:
        _log(f"restart log: not started: {exc}")
    now = datetime.now(ET).strftime("%Y-%m-%d %H:%M:%S")
    print(f"[{now}] rover_api listening on http://{HOST}:{PORT} (csv={CSV_PATH})", flush=True)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()


if __name__ == "__main__":
    if len(sys.argv) >= 2 and sys.argv[1] == "--shutdown-worker":
        dry = len(sys.argv) > 2 and sys.argv[2] == "1"
        delay = float(sys.argv[3]) if len(sys.argv) > 3 else SHUTDOWN_DELAY_S
        sys.exit(0 if run_shutdown(dry, delay) else 1)
    main()
