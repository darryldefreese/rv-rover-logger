#!/usr/bin/env python3
"""Strictly read-only hourly Mercedes-Benz (North America) telemetry logger.

Takes one brief WebSocket snapshot (full_update=True), sends the protobuf
acknowledgement, and disconnects immediately. Never sends vehicle commands.

Rate-limit safety:
  Mercedes-Benz blocks a session's WebSocket with HTTP 429 once it opens
  WebSocket connections in 18 different UTC hours. By default this logger
  only connects during 06:00-22:59 local ET (17 distinct hours/day), leaving
  a 7-hour overnight quiet window (23:00-05:59 ET) so the count resets daily.
  On HTTP 429, it backs off cleanly without retrying.

OAuth tokens live outside this repository (default: ~/mb-connect/tokens.json,
chmod 600 inside a mode 700 directory) and are refreshed atomically under an
exclusive file lock (/tmp/mb-connect.lock) when < 300s remain.

Protocol follows ReneNulschDE/mbapi2020 v0.50.0 (MIT).
"""
from __future__ import annotations

import asyncio
import fcntl
import json
import logging
import os
import sys
import tempfile
import time
import uuid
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


def _mb_connect_dir() -> str:
    return os.path.abspath(os.path.expanduser(
        os.environ.get("MB_CONNECT_DIR") or os.path.join(os.path.expanduser("~"), "mb-connect")
    ))


ET = ZoneInfo(os.environ.get("ROVER_TZ") or "America/New_York")
TOKEN_FILE = os.path.abspath(os.path.expanduser(
    os.environ.get("MB_TOKEN_FILE") or os.path.join(_mb_connect_dir(), "tokens.json")
))
LOCK_FILE = os.environ.get("MB_LOCK_FILE") or "/tmp/mb-connect.lock"
CSV_PATH = os.path.abspath(os.path.expanduser(
    os.environ.get("MERCEDES_CSV_PATH") or os.path.join(_data_dir(), "mercedes-1hr.csv")
))
LATEST_PATH = os.path.abspath(os.path.expanduser(
    os.environ.get("MERCEDES_LATEST_PATH") or os.path.join(_data_dir(), "mercedes-latest.json")
))

ACTIVE_HOUR_START = int(os.environ.get("MB_ACTIVE_HOUR_START") or "6")   # 06:00 ET
ACTIVE_HOUR_END = int(os.environ.get("MB_ACTIVE_HOUR_END") or "22")      # 22:59 ET (17 hrs/day)
TOKEN_REFRESH_MARGIN_S = 300

BFF = "https://bff.amap-prod.mobilesdk.mercedes-benz.com"
WS_URL = "wss://websocket.amap-prod.mobilesdk.mercedes-benz.com/v2/ws"
LOGIN_TOKEN_URL = "https://id.mercedes-benz.com/as/token.oauth2"
UA = "Mercedes-Benz/3044 CFNetwork/3860.400.22 Darwin/25.3.0"
WS_UA = "mycar-store-us v3.71.0, ios 26.3, SDK 4.20.1"
KM_TO_MI = 0.621371

CSV_HEADER = [
    "timestamp_et", "vin_last4",
    "gps_lat", "gps_lon", "gps_heading", "gps_timestamp_et",
    "fuel_pct", "fuel_range_mi", "adblue_pct", "adblue_range_mi",
    "odometer_mi", "starter_battery_state",
    "door_lock_overall", "doors_closed", "windows_closed",
    "service_interval_days",
    "tire_warning_lamp", "tire_warning_rdk", "tire_sensor_available",
    "tire_marker_fl", "tire_marker_fr", "tire_marker_rl", "tire_marker_rr",
    "tpms_any_warning", "tpms_timestamp_et",
]

# TPMS enum suffixes that explicitly mean "no warning".
_TPMS_LAMP_OK = {"NO_COMBI_MESSAGE", "INACTIVE", "NO_WARNING", "OFF"}
_TPMS_RDK_OK = {"NO_WARNING", "INACTIVE", "OFF"}
_TPMS_MARKER_OK = {"NO_WARNING", "INACTIVE", "OFF"}


def _log(msg: str) -> None:
    now = datetime.now(ET).strftime("%Y-%m-%d %H:%M:%S")
    print(f"[{now}] {msg}", flush=True)


def atomic_write_json(path: str | Path, payload: dict[str, Any], mode: int = 0o600) -> None:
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


def is_active_hour(dt: datetime | None = None,
                   start: int = ACTIVE_HOUR_START,
                   end: int = ACTIVE_HOUR_END) -> bool:
    """Return True if *dt* (default: now in ET) falls inside the active polling window."""
    dt = dt or datetime.now(ET)
    if start <= end:
        return start <= dt.hour <= end
    return dt.hour >= start or dt.hour <= end


def fmt_et(ts: Any, tz=ET) -> str | None:
    """Format an ISO string or unix timestamp (s or ms) as '%Y-%m-%d %H:%M:%S' in *tz*."""
    if ts is None or ts == "":
        return None
    try:
        if isinstance(ts, str) and "T" in ts:
            return datetime.fromisoformat(ts.replace("Z", "+00:00")).astimezone(tz).strftime("%Y-%m-%d %H:%M:%S")
        n = float(ts)
        if n <= 0:
            return None
        if n > 1e11:
            n /= 1000.0
        return datetime.fromtimestamp(n, tz).strftime("%Y-%m-%d %H:%M:%S")
    except Exception:
        return None


def _strip_prefix(val: Any, prefix: str) -> str | None:
    if val is None:
        return None
    s = str(val).strip()
    if not s:
        return None
    if s.startswith(prefix):
        s = s[len(prefix):]
    return s


def _valid_attr(attrs: dict[str, Any], key: str) -> dict[str, Any] | None:
    item = attrs.get(key)
    if not isinstance(item, dict):
        return None
    status = item.get("status")
    if status and status != "VALUE_VALID":
        return None
    return item


def _num_val(item: dict[str, Any] | None, use_display: bool = False,
             convert_km_to_mi: bool = False) -> float | None:
    if not item:
        return None
    if use_display and item.get("display_value") not in (None, ""):
        try:
            return float(item["display_value"])
        except (TypeError, ValueError):
            pass
    v = item.get("value")
    if v is None or v == "":
        return None
    try:
        num = float(v)
    except (TypeError, ValueError):
        return None
    if convert_km_to_mi:
        # Mercedes VSU sends raw value in km even when unit is MILES (display_value is miles).
        return round(num * KM_TO_MI, 1)
    return num


def _int_or_none(v: float | None) -> int | None:
    return None if v is None else int(round(v))


def evaluate_tpms(attrs: dict[str, Any], tz=ET) -> dict[str, Any]:
    """Extract all TPMS warning fields and compute tpms_any_warning."""
    lamp_item = _valid_attr(attrs, "tirewarninglamp")
    rdk_item = _valid_attr(attrs, "tirewarningsrdk")
    sensor_item = _valid_attr(attrs, "tire_sensor_available")
    fl_item = _valid_attr(attrs, "tire_marker_front_left")
    fr_item = _valid_attr(attrs, "tire_marker_front_right")
    rl_item = _valid_attr(attrs, "tire_marker_rear_left")
    rr_item = _valid_attr(attrs, "tire_marker_rear_right")
    meas_item = _valid_attr(attrs, "tire_press_meas_timestamp")

    lamp = _strip_prefix(lamp_item.get("value") if lamp_item else None, "TIREWARNINGLAMP_")
    rdk = _strip_prefix(rdk_item.get("value") if rdk_item else None, "TIREWARNINGSRDK_")
    sensor = _strip_prefix(sensor_item.get("value") if sensor_item else None, "TIRE_SENSOR_AVAILABLE_")
    fl = _strip_prefix(fl_item.get("value") if fl_item else None, "TIRE_MARKER_")
    fr = _strip_prefix(fr_item.get("value") if fr_item else None, "TIRE_MARKER_")
    rl = _strip_prefix(rl_item.get("value") if rl_item else None, "TIRE_MARKER_")
    rr = _strip_prefix(rr_item.get("value") if rr_item else None, "TIRE_MARKER_")

    any_warning = False
    if lamp and lamp.upper() not in _TPMS_LAMP_OK:
        any_warning = True
    if rdk and rdk.upper() not in _TPMS_RDK_OK:
        any_warning = True
    for marker in (fl, fr, rl, rr):
        if marker and marker.upper() not in _TPMS_MARKER_OK:
            any_warning = True

    ts = None
    if meas_item and meas_item.get("value"):
        ts = fmt_et(meas_item["value"], tz)
    if not ts:
        for it in (lamp_item, rdk_item, fl_item, fr_item, rl_item, rr_item):
            if it and it.get("updated_et"):
                ts = fmt_et(it["updated_et"], tz)
                if ts:
                    break

    return {
        "any_warning": any_warning,
        "warning_lamp": lamp,
        "warning_rdk": rdk,
        "sensor_available": sensor,
        "marker_fl": fl,
        "marker_fr": fr,
        "marker_rl": rl,
        "marker_rr": rr,
        "timestamp_et": ts,
    }


def parse_vsu_snapshot(
    attrs: dict[str, Any],
    read_at_et: str,
    vin_last4: str | None = None,
    model: str | None = None,
    tz=ET,
) -> dict[str, Any]:
    """Build a sanitized telemetry snapshot dict from compacted VSU attributes."""
    lat_item = _valid_attr(attrs, "position_lat")
    lon_item = _valid_attr(attrs, "position_long")
    hdg_item = _valid_attr(attrs, "position_heading")
    lat = _num_val(lat_item)
    lon = _num_val(lon_item)
    hdg = _num_val(hdg_item)
    gps_ts = fmt_et((lat_item or lon_item or {}).get("updated_et"), tz)

    fuel_pct_item = _valid_attr(attrs, "tanklevelpercent")
    fuel_rng_item = _valid_attr(attrs, "rangeliquid") or _valid_attr(attrs, "overall_range")
    adblue_pct_item = _valid_attr(attrs, "tank_level_ad_blue")
    adblue_rng_item = _valid_attr(attrs, "range_ad_blue")

    odo_item = _valid_attr(attrs, "odo")
    batt_item = _valid_attr(attrs, "starter_battery_state")
    svc_item = _valid_attr(attrs, "serviceintervaldays")

    lock_item = _valid_attr(attrs, "doorlockstatusvehicle")
    door_item = _valid_attr(attrs, "door_status_overall")
    win_item = _valid_attr(attrs, "window_status_overall")

    lock_overall = _strip_prefix(lock_item.get("value") if lock_item else None, "DOORLOCKSTATUSVEHICLE_")
    door_overall = _strip_prefix(door_item.get("value") if door_item else None, "DOOR_STATUS_OVERALL_")
    win_overall = _strip_prefix(win_item.get("value") if win_item else None, "WINDOW_STATUS_OVERALL_")

    doors_locked: bool | None = None
    if lock_overall:
        u = lock_overall.upper()
        if "UNLOCKED" in u:
            doors_locked = False
        elif "LOCKED" in u:
            doors_locked = True

    doors_closed: bool | None = None
    if door_overall:
        u = door_overall.upper()
        if "OPEN" in u:
            doors_closed = False
        elif "CLOSED" in u:
            doors_closed = True

    windows_closed: bool | None = None
    if win_overall:
        u = win_overall.upper()
        if "OPEN" in u:
            windows_closed = False
        elif "CLOSED" in u:
            windows_closed = True

    locks_ts = fmt_et((lock_item or door_item or {}).get("updated_et"), tz)
    tpms = evaluate_tpms(attrs, tz=tz)

    fuel_pct = _int_or_none(_num_val(fuel_pct_item))
    fuel_range_mi = _int_or_none(_num_val(fuel_rng_item, use_display=True, convert_km_to_mi=True))
    adblue_pct = _int_or_none(_num_val(adblue_pct_item))
    adblue_range_mi = _int_or_none(_num_val(adblue_rng_item, use_display=True, convert_km_to_mi=True))
    odometer_mi = _int_or_none(_num_val(odo_item, use_display=True, convert_km_to_mi=True))
    service_days = _int_or_none(_num_val(svc_item))
    starter_state = _strip_prefix(batt_item.get("value") if batt_item else None, "STARTER_BATTERY_STATE_")

    return {
        "timestamp_et": read_at_et,
        "vin_last4": (vin_last4 or "")[-4:] or None,
        "model": model,
        "gps": {
            "lat": round(lat, 6) if lat is not None else None,
            "lon": round(lon, 6) if lon is not None else None,
            "heading": round(hdg, 1) if hdg is not None else None,
            "timestamp_et": gps_ts,
        },
        "fuel": {
            "pct": fuel_pct,
            "range_mi": fuel_range_mi,
            "adblue_pct": adblue_pct,
            "adblue_range_mi": adblue_range_mi,
            "timestamp_et": fmt_et((fuel_pct_item or fuel_rng_item or {}).get("updated_et"), tz),
        },
        "odometer_mi": odometer_mi,
        "odometer_timestamp_et": fmt_et((odo_item or {}).get("updated_et"), tz),
        "starter_battery_state": starter_state,
        "starter_battery_timestamp_et": fmt_et((batt_item or {}).get("updated_et"), tz),
        "service_interval_days": service_days,
        "doors": {
            "lock_overall": lock_overall,
            "locked": doors_locked,
            "status_overall": door_overall,
            "closed": doors_closed,
            "windows_overall": win_overall,
            "windows_closed": windows_closed,
            "timestamp_et": locks_ts,
        },
        "tpms": tpms,
    }


def snapshot_to_csv_row(snap: dict[str, Any]) -> list[Any]:
    gps = snap.get("gps") or {}
    fuel = snap.get("fuel") or {}
    doors = snap.get("doors") or {}
    tpms = snap.get("tpms") or {}

    def _b(v: bool | None) -> str:
        if v is None:
            return ""
        return "1" if v else "0"

    def _v(v: Any) -> Any:
        return "" if v is None else v

    return [
        snap["timestamp_et"],
        _v(snap.get("vin_last4")),
        _v(gps.get("lat")),
        _v(gps.get("lon")),
        _v(gps.get("heading")),
        _v(gps.get("timestamp_et")),
        _v(fuel.get("pct")),
        _v(fuel.get("range_mi")),
        _v(fuel.get("adblue_pct")),
        _v(fuel.get("adblue_range_mi")),
        _v(snap.get("odometer_mi")),
        _v(snap.get("starter_battery_state")),
        _v(doors.get("lock_overall")),
        _b(doors.get("closed")),
        _b(doors.get("windows_closed")),
        _v(snap.get("service_interval_days")),
        _v(tpms.get("warning_lamp")),
        _v(tpms.get("warning_rdk")),
        _v(tpms.get("sensor_available")),
        _v(tpms.get("marker_fl")),
        _v(tpms.get("marker_fr")),
        _v(tpms.get("marker_rl")),
        _v(tpms.get("marker_rr")),
        _b(tpms.get("any_warning")),
        _v(tpms.get("timestamp_et")),
    ]


def compact_vsu_proto(msg) -> dict[str, Any]:
    """Convert a VehicleStatusUpdate protobuf message into a plain dict."""
    from google.protobuf.json_format import MessageToDict

    d = MessageToDict(msg, preserving_proto_field_name=True)
    out: dict[str, Any] = {}
    for f in msg.DESCRIPTOR.fields:
        if f.name in ("fin_or_vin", "full_update") or f.name not in d:
            continue
        item = d[f.name]
        if not isinstance(item, dict) or not f.message_type or "metadata" not in f.message_type.fields_by_name:
            out[f.name] = item
            continue
        sub = getattr(msg, f.name)
        meta = sub.metadata
        res: dict[str, Any] = {}
        for sf in sub.DESCRIPTOR.fields:
            if sf.name == "metadata":
                continue
            if sf.name in item:
                res[sf.name] = item[sf.name]
            elif sf.name == "value" and not sf.message_type:
                val = getattr(sub, sf.name)
                if sf.enum_type:
                    ev = sf.enum_type.values_by_number.get(val)
                    val = ev.name if ev else val
                res[sf.name] = val
        st_field = meta.DESCRIPTOR.fields_by_name["status"]
        ev = st_field.enum_type.values_by_number.get(meta.status)
        res["status"] = ev.name if ev else str(meta.status)
        md = item.get("metadata", {})
        if "timestamp" in md:
            res["updated_et"] = md["timestamp"]
        out[f.name] = res
    return out


class RateLimitError(RuntimeError):
    """Raised when Mercedes-Benz returns HTTP 429."""


async def _ensure_fresh_token(session, token_path: str = TOKEN_FILE,
                              lock_path: str = LOCK_FILE) -> dict[str, Any]:
    """Load token JSON, refreshing atomically under flock if < 300s remain."""
    import aiohttp

    with open(lock_path, "a+") as lf:
        fcntl.flock(lf.fileno(), fcntl.LOCK_EX)
        try:
            tok = json.loads(Path(token_path).read_text(encoding="utf-8"))
            if tok["expires_at"] - time.time() >= TOKEN_REFRESH_MARGIN_S:
                return tok

            session_id = str(uuid.uuid4()).upper()
            h = {
                "Ris-Os-Name": "ios",
                "Ris-Os-Version": "26.3",
                "Ris-Sdk-Version": "4.20.1",
                "X-Locale": "en-GB",
                "X-Trackingid": str(uuid.uuid4()),
                "X-Sessionid": session_id,
                "User-Agent": UA,
                "Content-Type": "application/json",
                "Accept-Language": "en-GB",
                "X-Applicationname": "mycar-store-us",
                "Ris-Application-Version": "3.71.0",
            }
            async with session.get(BFF + "/v1/config", headers=h,
                                   timeout=aiohttp.ClientTimeout(total=20)) as r:
                if r.status == 429:
                    raise RateLimitError("HTTP 429 on /v1/config preflight")
                if r.status >= 400:
                    raise RuntimeError(f"Refresh preflight HTTP {r.status}")
                await r.read()

            old_refresh = tok["refresh_token"]
            h2 = dict(h)
            h2.update({
                "Content-Type": "application/x-www-form-urlencoded",
                "X-Device-Id": tok["device_guid"],
                "X-Request-Id": str(uuid.uuid4()),
                "X-Trackingid": str(uuid.uuid4()),
            })
            async with session.post(
                LOGIN_TOKEN_URL,
                data="grant_type=refresh_token&refresh_token=" + old_refresh,
                headers=h2,
                timeout=aiohttp.ClientTimeout(total=20),
            ) as r:
                if r.status == 429:
                    raise RateLimitError("HTTP 429 on token refresh")
                if r.status != 200:
                    raise RuntimeError(f"Token refresh HTTP {r.status}")
                t = await r.json(content_type=None)

            new_tok = {
                "access_token": t["access_token"],
                "refresh_token": t.get("refresh_token") or old_refresh,
                "expires_in": t["expires_in"],
                "expires_at": int(time.time()) + int(t["expires_in"]),
                "device_guid": tok["device_guid"],
                "region": tok.get("region", "NA"),
                "saved_at_et": datetime.now(ET).isoformat(timespec="seconds"),
            }
            atomic_write_json(token_path, new_tok, mode=0o600)
            _log("OAuth token refreshed atomically.")
            return new_tok
        finally:
            fcntl.flock(lf.fileno(), fcntl.LOCK_UN)


async def fetch_live_snapshot(token_path: str = TOKEN_FILE,
                              lock_path: str = LOCK_FILE) -> dict[str, Any]:
    """Perform one read-only vehicle discovery + one-shot WebSocket snapshot."""
    import aiohttp

    mb_dir = _mb_connect_dir()
    if mb_dir not in sys.path:
        sys.path.insert(0, mb_dir)
    from custom_components.mbapi2020.proto import client_pb2, vehicle_events_pb2

    session_id = str(uuid.uuid4()).upper()
    async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=45)) as session:
        tok = await _ensure_fresh_token(session, token_path=token_path, lock_path=lock_path)

        rest_headers = {
            "Authorization": "Bearer " + tok["access_token"],
            "X-SessionId": session_id,
            "X-TrackingId": str(uuid.uuid4()).upper(),
            "ris-os-name": "ios",
            "ris-os-version": "26.3",
            "X-Locale": "de-DE",
            "Content-Type": "application/json; charset=UTF-8",
            "X-ApplicationName": "mycar-store-us",
            "ris-application-version": "3.71.0",
            "ris-sdk-version": "4.20.1",
            "User-Agent": UA,
        }
        async with session.get(BFF + "/v2/vehicles", headers=rest_headers, allow_redirects=False) as r:
            if r.status == 429:
                raise RateLimitError("HTTP 429 on /v2/vehicles")
            if r.status != 200:
                raise RuntimeError(f"GET /v2/vehicles HTTP {r.status}")
            vdata = await r.json(content_type=None)

        cars = list(vdata.get("assignedVehicles") or [])
        for fleet in vdata.get("fleets") or []:
            cars.extend(fleet.get("bookedVehicles") or [])
        if not cars:
            raise RuntimeError("No assigned vehicles found")

        car = next((c for c in cars if "sprinter" in json.dumps(c).lower()), cars[0])
        vin = car.get("vin") or car.get("fin")
        if not vin:
            raise RuntimeError("Vehicle missing VIN")
        model = (
            ((car.get("salesRelatedInformation") or {}).get("baumuster") or {})
            .get("baumusterDescription")
        )

        ws_headers = {
            "Authorization": tok["access_token"],
            "APP-SESSION-ID": session_id,
            "OUTPUT-FORMAT": "PROTO",
            "X-SessionId": session_id,
            "X-TrackingId": str(uuid.uuid4()).upper(),
            "ris-os-name": "ios",
            "ris-os-version": "26.3",
            "ris-sdk-version": "4.20.1",
            "X-Locale": "en-US",
            "User-Agent": WS_UA,
            "X-ApplicationName": "mycar-store-us",
            "ris-application-version": "3.71.0",
        }

        attrs: dict[str, Any] = {}
        got_full = False
        ws_timeout = aiohttp.ClientWSTimeout(ws_close=5) if hasattr(aiohttp, "ClientWSTimeout") else 30
        try:
            async with session.ws_connect(WS_URL, headers=ws_headers, compress=15, timeout=ws_timeout) as ws:
                async def _recv():
                    nonlocal got_full
                    async for m in ws:
                        if m.type == aiohttp.WSMsgType.BINARY:
                            push = vehicle_events_pb2.PushMessage()
                            push.ParseFromString(m.data)
                            kind = push.WhichOneof("msg")
                            if kind == "vehicle_status_updates":
                                container = push.vehicle_status_updates.vehicle_status_updates
                                if vin in container:
                                    u = container[vin]
                                    attrs.update(compact_vsu_proto(u))
                                    if u.full_update:
                                        got_full = True
                                ack = client_pb2.ClientMessage()
                                ack.acknowledge_vehicle_status_updates.sequence_number = (
                                    push.vehicle_status_updates.sequence_number
                                )
                                await ws.send_bytes(ack.SerializeToString())
                                if got_full:
                                    break
                            elif kind == "assigned_vehicles":
                                await ws.send_bytes(bytes.fromhex("ba0100"))
                            elif kind in (
                                "service_status_updates", "user_data_update",
                                "user_vehicle_auth_changed_update", "user_picture_update",
                                "user_pin_update", "vehicle_updated",
                                "preferred_dealer_change", "data_change_event",
                            ):
                                sub = getattr(push, kind)
                                ack_map = {
                                    "service_status_updates": "acknowledge_service_status_updates_by_vin",
                                    "user_data_update": "acknowledge_user_data_update",
                                    "user_vehicle_auth_changed_update": "acknowledge_user_vehicle_auth_changed_update",
                                    "user_picture_update": "acknowledge_user_picture_update",
                                    "user_pin_update": "acknowledge_user_pin_update",
                                    "vehicle_updated": "acknowledge_vehicle_updated",
                                    "preferred_dealer_change": "acknowledge_preferred_dealer_change",
                                    "data_change_event": "acknowledge_data_change_event",
                                }
                                if "sequence_number" in sub.DESCRIPTOR.fields_by_name:
                                    ack = client_pb2.ClientMessage()
                                    getattr(ack, ack_map[kind]).sequence_number = sub.sequence_number
                                    await ws.send_bytes(ack.SerializeToString())
                        elif m.type in (aiohttp.WSMsgType.CLOSE, aiohttp.WSMsgType.CLOSED, aiohttp.WSMsgType.ERROR):
                            break

                try:
                    await asyncio.wait_for(_recv(), timeout=30)
                finally:
                    await ws.close()
        except aiohttp.WSServerHandshakeError as exc:
            if exc.status == 429:
                raise RateLimitError("HTTP 429 on WebSocket handshake") from None
            raise RuntimeError(f"WebSocket handshake HTTP {exc.status}") from None

        if not attrs:
            raise RuntimeError("No vehicle status attributes received from WebSocket")

        read_at_et = datetime.now(ET).strftime("%Y-%m-%d %H:%M:%S")
        return parse_vsu_snapshot(attrs, read_at_et, vin_last4=vin[-4:], model=model, tz=ET)


def run_once(force: bool = False) -> int:
    os.umask(0o077)
    logging.disable(logging.CRITICAL)
    if not force and not is_active_hour():
        _log("Quiet window (23:00-05:59 ET): skipping WebSocket poll to stay under 18-hour limit.")
        return 0
    if not os.path.exists(TOKEN_FILE):
        _log(f"Token file missing ({TOKEN_FILE}); skipping.")
        return 1
    try:
        snap = asyncio.run(fetch_live_snapshot())
    except RateLimitError as exc:
        _log(f"Rate limited ({exc}); backing off cleanly until next scheduled hour.")
        return 0
    except Exception as exc:
        _log(f"Poll failed: {type(exc).__name__}: {exc}")
        return 1

    created = csv_durable.append_rows(CSV_PATH, [snapshot_to_csv_row(snap)], header=CSV_HEADER, log=_log)
    if created:
        try:
            os.chmod(CSV_PATH, 0o600)
        except OSError:
            pass
    atomic_write_json(LATEST_PATH, snap, mode=0o600)

    gps = snap["gps"]
    fuel = snap["fuel"]
    tpms = snap["tpms"]
    _log(
        f"Logged Mercedes snapshot: fuel={fuel['pct']}% ({fuel['range_mi']} mi) "
        f"odo={snap['odometer_mi']} mi batt={snap['starter_battery_state']} "
        f"tpms_warn={tpms['any_warning']} gps={'ok' if gps['lat'] is not None else 'none'}"
    )
    return 0


if __name__ == "__main__":
    sys.exit(run_once(force="--force" in sys.argv[1:]))
