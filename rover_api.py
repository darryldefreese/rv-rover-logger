#!/usr/bin/env python3
"""Strictly read-only HTTP JSON API for Renogy Rover Boost 1-minute CSV telemetry.

Also serves the Lithionics BMS log: GET /bms/latest and GET /bms/csv, and the
Garmin EmpirBus power log: GET /garmin/latest and GET /garmin/csv.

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
"""

from __future__ import annotations

import csv
import json
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from datetime import datetime, timedelta
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlparse
from zoneinfo import ZoneInfo

from rover_logger import load_config_env  # shared config.env loader (stdlib only)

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
    with open(CSV_PATH, "r", encoding="utf-8", newline="") as f:
        reader = csv.DictReader(f)
        for raw in reader:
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
    with open(BMS_CSV_PATH, "r", encoding="utf-8", newline="") as f:
        for raw in csv.DictReader(f):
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
    with open(GARMIN_CSV_PATH, "r", encoding="utf-8", newline="") as f:
        for raw in csv.DictReader(f):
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


class RoverHandler(BaseHTTPRequestHandler):
    def log_message(self, format: str, *args) -> None:
        # Compact timestamped stdout logging
        now = datetime.now(ET).strftime("%Y-%m-%d %H:%M:%S")
        sys.stdout.write(f"[{now}] {self.address_string()} {format % args}\n")
        sys.stdout.flush()

    def _send_common_headers(self, content_type: str, extra: dict[str, str] | None = None) -> None:
        self.send_header("Content-Type", content_type)
        self.send_header("Access-Control-Allow-Origin", "*")
        self.send_header("Access-Control-Allow-Methods", "GET, OPTIONS")
        self.send_header("Access-Control-Allow-Headers", "Content-Type")
        self.send_header("Cache-Control", "no-store")
        if extra:
            for k, v in extra.items():
                self.send_header(k, v)

    def _send_json(self, status: int, payload: dict) -> None:
        body = (json.dumps(payload, separators=(",", ":")) + "\n").encode("utf-8")
        self.send_response(status)
        self._send_common_headers("application/json; charset=utf-8", {"Content-Length": str(len(body))})
        self.end_headers()
        self.wfile.write(body)

    def do_OPTIONS(self) -> None:
        self.send_response(204)
        self._send_common_headers("text/plain; charset=utf-8", {"Content-Length": "0"})
        self.end_headers()

    def do_GET(self) -> None:
        parsed = urlparse(self.path)
        path = parsed.path.rstrip("/") or "/"

        if path == "/health":
            self._send_json(200, {"ok": True})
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
            size = os.path.getsize(CSV_PATH)
            self.send_response(200)
            self._send_common_headers(
                "text/csv; charset=utf-8",
                {
                    "Content-Disposition": 'attachment; filename="rover-1min.csv"',
                    "Content-Length": str(size),
                },
            )
            self.end_headers()
            with open(CSV_PATH, "rb") as f:
                while True:
                    chunk = f.read(65536)
                    if not chunk:
                        break
                    self.wfile.write(chunk)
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
            size = os.path.getsize(BMS_CSV_PATH)
            self.send_response(200)
            self._send_common_headers(
                "text/csv; charset=utf-8",
                {
                    "Content-Disposition": 'attachment; filename="bms-1min.csv"',
                    "Content-Length": str(size),
                },
            )
            self.end_headers()
            with open(BMS_CSV_PATH, "rb") as f:
                while True:
                    chunk = f.read(65536)
                    if not chunk:
                        break
                    self.wfile.write(chunk)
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
            size = os.path.getsize(GARMIN_CSV_PATH)
            self.send_response(200)
            self._send_common_headers(
                "text/csv; charset=utf-8",
                {
                    "Content-Disposition": 'attachment; filename="garmin-1min.csv"',
                    "Content-Length": str(size),
                },
            )
            self.end_headers()
            with open(GARMIN_CSV_PATH, "rb") as f:
                while True:
                    chunk = f.read(65536)
                    if not chunk:
                        break
                    self.wfile.write(chunk)
            return

        self._send_json(404, {"ok": False, "error": "not found"})

    def _method_not_allowed(self) -> None:
        self._send_json(405, {"ok": False, "error": "method not allowed"})

    do_POST = _method_not_allowed
    do_PUT = _method_not_allowed
    do_PATCH = _method_not_allowed
    do_DELETE = _method_not_allowed


def main() -> None:
    server = RoverHTTPServer((HOST, PORT), RoverHandler)
    now = datetime.now(ET).strftime("%Y-%m-%d %H:%M:%S")
    print(f"[{now}] rover_api listening on http://{HOST}:{PORT} (csv={CSV_PATH})", flush=True)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()


if __name__ == "__main__":
    main()
