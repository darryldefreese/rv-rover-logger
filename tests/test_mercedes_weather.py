"""Unit tests for Mercedes poller parser, TPMS warnings, weather logger, /api/mercedes, and Climate outside temp."""
from __future__ import annotations

import csv
import json
import os
import stat
import sys
import tempfile
import threading
import unittest
import urllib.request
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import dashboard_data
import mercedes_logger
import rover_api
import weather_logger

ET = ZoneInfo("America/New_York")


def _sample_attrs() -> dict:
    return {
        "position_lat": {"value": 34.052235, "updated_et": "2026-12-23T15:47:00-05:00", "status": "VALUE_VALID"},
        "position_long": {"value": -118.243683, "updated_et": "2026-12-23T15:47:00-05:00", "status": "VALUE_VALID"},
        "position_heading": {"value": 92.4, "updated_et": "2026-12-23T15:47:00-05:00", "status": "VALUE_VALID"},
        "tanklevelpercent": {"value": "58", "unit": "PERCENT", "display_value": "58",
                             "updated_et": "2026-12-23T15:48:12-05:00", "status": "VALUE_VALID"},
        "rangeliquid": {"value": "450", "unit": "MILES", "display_value": "280",
                        "updated_et": "2026-12-23T15:48:12-05:00", "status": "VALUE_VALID"},
        "tank_level_ad_blue": {"value": "80", "unit": "PERCENT", "display_value": "80",
                               "updated_et": "2026-12-23T15:48:12-05:00", "status": "VALUE_VALID"},
        "range_ad_blue": {"value": "4800", "unit": "MILES", "display_value": "2900",
                          "updated_et": "2026-12-09T08:30:14-05:00", "status": "VALUE_VALID"},
        "odo": {"value": "5318", "unit": "MILES", "display_value": "3304",
                "updated_et": "2026-11-22T10:42:58-05:00", "status": "VALUE_VALID"},
        "starter_battery_state": {"value": "STARTER_BATTERY_STATE_GREEN",
                                  "updated_et": "2026-12-30T13:50:22-05:00", "status": "VALUE_VALID"},
        "serviceintervaldays": {"value": "283", "updated_et": "2026-12-23T14:32:09-05:00", "status": "VALUE_VALID"},
        "doorlockstatusvehicle": {"value": "DOORLOCKSTATUSVEHICLE_EXTERNAL_LOCKED",
                                  "updated_et": "2026-12-30T13:48:40-05:00", "status": "VALUE_VALID"},
        "door_status_overall": {"value": "DOOR_STATUS_OVERALL_ALL_DOORS_CLOSED",
                                "updated_et": "2026-12-30T13:48:37-05:00", "status": "VALUE_VALID"},
        "window_status_overall": {"value": "WINDOW_STATUS_OVERALL_CLOSED",
                                  "updated_et": "2026-11-22T08:37:35-05:00", "status": "VALUE_VALID"},
        "tirewarninglamp": {"value": "TIREWARNINGLAMP_NO_COMBI_MESSAGE",
                            "updated_et": "2026-12-23T15:48:12-05:00", "status": "VALUE_VALID"},
        "tirewarningsrdk": {"value": "TIREWARNINGSRDK_NO_WARNING",
                            "updated_et": "2026-12-23T15:48:12-05:00", "status": "VALUE_VALID"},
        "tire_sensor_available": {"value": "TIRE_SENSOR_AVAILABLE_ALL_LOCATED",
                                  "updated_et": "2026-11-22T10:43:54-05:00", "status": "VALUE_VALID"},
        "tire_marker_front_left": {"value": "TIRE_MARKER_NO_WARNING", "status": "VALUE_VALID"},
        "tire_marker_front_right": {"value": "TIRE_MARKER_NO_WARNING", "status": "VALUE_VALID"},
        "tire_marker_rear_left": {"value": "TIRE_MARKER_NO_WARNING", "status": "VALUE_VALID"},
        "tire_marker_rear_right": {"value": "TIRE_MARKER_NO_WARNING", "status": "VALUE_VALID"},
        "tire_press_meas_timestamp": {"value": "1798058892", "status": "VALUE_VALID"},
        # Unavailable field must be ignored
        "tirepressure_front_left": {"value": 0.0, "status": "VALUE_NOT_AVAILABLE"},
    }


class TestMercedesParser(unittest.TestCase):
    def test_parse_snapshot_and_csv_row(self):
        snap = mercedes_logger.parse_vsu_snapshot(
            _sample_attrs(),
            read_at_et="2026-12-30 19:45:00",
            vin_last4="W1Y8ED3Y9RT001234",
            model="3500XD Sprinter Cargo Van",
            tz=ET,
        )
        # Never leaks full VIN
        self.assertEqual(snap["vin_last4"], "1234")
        self.assertNotIn("W1Y8", json.dumps(snap))

        self.assertAlmostEqual(snap["gps"]["lat"], 34.052235)
        self.assertAlmostEqual(snap["gps"]["lon"], -118.243683)
        self.assertEqual(snap["gps"]["heading"], 92.4)
        self.assertEqual(snap["gps"]["timestamp_et"], "2026-12-23 15:47:00")

        self.assertEqual(snap["fuel"]["pct"], 58)
        self.assertEqual(snap["fuel"]["range_mi"], 280)
        self.assertEqual(snap["fuel"]["adblue_pct"], 80)
        self.assertEqual(snap["fuel"]["adblue_range_mi"], 2900)
        self.assertEqual(snap["odometer_mi"], 3304)
        self.assertEqual(snap["starter_battery_state"], "GREEN")
        self.assertEqual(snap["service_interval_days"], 283)

        self.assertTrue(snap["doors"]["locked"])
        self.assertTrue(snap["doors"]["closed"])
        self.assertTrue(snap["doors"]["windows_closed"])
        self.assertFalse(snap["tpms"]["any_warning"])
        self.assertEqual(snap["tpms"]["timestamp_et"], "2026-12-23 15:48:12")

        row = mercedes_logger.snapshot_to_csv_row(snap)
        self.assertEqual(len(row), len(mercedes_logger.CSV_HEADER))
        self.assertEqual(row[0], "2026-12-30 19:45:00")
        self.assertEqual(row[1], "1234")

    def test_ignores_unavailable_gps(self):
        attrs = _sample_attrs()
        attrs["position_lat"]["status"] = "VALUE_NOT_AVAILABLE"
        attrs["position_long"]["status"] = "VALUE_INVALID"
        snap = mercedes_logger.parse_vsu_snapshot(attrs, "2026-12-30 19:45:00", tz=ET)
        self.assertIsNone(snap["gps"]["lat"])
        self.assertIsNone(snap["gps"]["lon"])

    def test_active_hours_count_is_17(self):
        active = [
            h for h in range(24)
            if mercedes_logger.is_active_hour(datetime(2026, 12, 30, h, 5, tzinfo=ET))
        ]
        self.assertEqual(len(active), 17)
        self.assertEqual(active[0], 6)
        self.assertEqual(active[-1], 22)
        for quiet_h in (23, 0, 1, 2, 3, 4, 5):
            self.assertFalse(mercedes_logger.is_active_hour(datetime(2026, 12, 30, quiet_h, 5, tzinfo=ET)))

    def test_tpms_warning_aggregation(self):
        # All clear
        tpms_ok = mercedes_logger.evaluate_tpms(_sample_attrs(), tz=ET)
        self.assertFalse(tpms_ok["any_warning"])

        # Single corner soft warning
        a1 = _sample_attrs()
        a1["tire_marker_rear_left"] = {"value": "TIRE_MARKER_SOFT_WARNING", "status": "VALUE_VALID"}
        self.assertTrue(mercedes_logger.evaluate_tpms(a1, tz=ET)["any_warning"])

        # Lamp warning
        a2 = _sample_attrs()
        a2["tirewarninglamp"] = {"value": "TIREWARNINGLAMP_LOW_PRESSURE", "status": "VALUE_VALID"}
        self.assertTrue(mercedes_logger.evaluate_tpms(a2, tz=ET)["any_warning"])

        # RDK warning
        a3 = _sample_attrs()
        a3["tirewarningsrdk"] = {"value": "TIREWARNINGSRDK_DEFLATION", "status": "VALUE_VALID"}
        self.assertTrue(mercedes_logger.evaluate_tpms(a3, tz=ET)["any_warning"])


class TestWeatherLogger(unittest.TestCase):
    def test_skips_when_no_gps(self):
        with tempfile.TemporaryDirectory() as td:
            rc = weather_logger.run_once(
                mercedes_latest_path=os.path.join(td, "missing.json"),
                csv_path=os.path.join(td, "weather-1hr.csv"),
                latest_path=os.path.join(td, "weather-latest.json"),
            )
            self.assertEqual(rc, 0)
            self.assertFalse(os.path.exists(os.path.join(td, "weather-1hr.csv")))

    def test_logs_csv_and_latest_json(self):
        with tempfile.TemporaryDirectory() as td:
            mb_path = os.path.join(td, "mercedes-latest.json")
            csv_path = os.path.join(td, "weather-1hr.csv")
            latest_path = os.path.join(td, "weather-latest.json")
            Path(mb_path).write_text(json.dumps({"gps": {"lat": 34.052235, "lon": -118.243683}}))

            def fake_fetch(lat, lon):
                return weather_logger.parse_open_meteo_response(
                    {"current": {"temperature_2m": 46.84, "relative_humidity_2m": 61,
                                 "cloud_cover": 25, "weather_code": 2}},
                    lat, lon, ts_et="2026-12-30 19:07:00",
                )

            rc = weather_logger.run_once(mb_path, csv_path, latest_path, fetcher=fake_fetch)
            self.assertEqual(rc, 0)
            with open(csv_path, newline="") as f:
                rows = list(csv.DictReader(f))
            self.assertEqual(len(rows), 1)
            self.assertEqual(rows[0]["timestamp_et"], "2026-12-30 19:07:00")
            self.assertEqual(rows[0]["lat_round"], "34.05")
            self.assertEqual(rows[0]["lon_round"], "-118.24")
            self.assertEqual(rows[0]["outside_temp_f"], "46.8")
            self.assertEqual(rows[0]["outside_humidity_pct"], "61")
            self.assertEqual(rows[0]["cloud_cover_pct"], "25")
            self.assertEqual(rows[0]["weather_code"], "2")

            latest = json.loads(Path(latest_path).read_text())
            self.assertEqual(latest["outside_temp_f"], 46.8)
            self.assertEqual(stat.S_IMODE(os.stat(latest_path).st_mode), 0o600)


class TestApiAndDashboardWeather(unittest.TestCase):
    def test_api_mercedes_endpoint_sanitizes_and_serves(self):
        with tempfile.TemporaryDirectory() as td:
            orig_mb = rover_api.MERCEDES_LATEST_PATH
            orig_wl = rover_api.WEATHER_LATEST_PATH
            orig_wc = rover_api.WEATHER_CSV_PATH
            try:
                rover_api.MERCEDES_LATEST_PATH = os.path.join(td, "mercedes-latest.json")
                rover_api.WEATHER_LATEST_PATH = os.path.join(td, "weather-latest.json")
                rover_api.WEATHER_CSV_PATH = os.path.join(td, "weather-1hr.csv")

                server = rover_api.RoverHTTPServer(("127.0.0.1", 0), rover_api.RoverHandler)
                port = server.server_address[1]
                t = threading.Thread(target=server.serve_forever, daemon=True)
                t.start()
                try:
                    # 503 before data exists
                    with self.assertRaises(urllib.error.HTTPError) as ctx:
                        urllib.request.urlopen(f"http://127.0.0.1:{port}/api/mercedes", timeout=5)
                    self.assertEqual(ctx.exception.code, 503)

                    # Write Mercedes snapshot (with forbidden keys injected to verify stripping) + weather
                    now_str = datetime.now(ET).strftime("%Y-%m-%d %H:%M:%S")
                    Path(rover_api.MERCEDES_LATEST_PATH).write_text(json.dumps({
                        "timestamp_et": now_str,
                        "vin_last4": "1234",
                        "vin": "SHOULD_BE_STRIPPED",
                        "access_token": "SECRET_TOKEN",
                        "refresh_token": "SECRET_REFRESH",
                        "tpms": {"any_warning": False, "warning_lamp": "NO_COMBI_MESSAGE"},
                    }))
                    Path(rover_api.WEATHER_LATEST_PATH).write_text(json.dumps({
                        "timestamp_et": now_str,
                        "outside_temp_f": 48.2,
                        "outside_humidity_pct": 55,
                        "cloud_cover_pct": 10,
                        "weather_code": 1,
                    }))

                    with urllib.request.urlopen(f"http://127.0.0.1:{port}/api/mercedes", timeout=5) as resp:
                        self.assertEqual(resp.status, 200)
                        body = json.loads(resp.read().decode("utf-8"))
                    self.assertTrue(body["ok"])
                    self.assertEqual(body["vin_last4"], "1234")
                    self.assertFalse(body["stale"])
                    self.assertEqual(body["weather"]["outside_temp_f"], 48.2)
                    self.assertNotIn("vin", body)
                    self.assertNotIn("access_token", body)
                    self.assertNotIn("refresh_token", body)
                finally:
                    server.shutdown()
                    server.server_close()
            finally:
                rover_api.MERCEDES_LATEST_PATH = orig_mb
                rover_api.WEATHER_LATEST_PATH = orig_wl
                rover_api.WEATHER_CSV_PATH = orig_wc

    def test_dashboard_climate_includes_outside_temp(self):
        with tempfile.TemporaryDirectory() as td:
            now = datetime.now(ET)
            ts1 = (now.replace(second=0, microsecond=0)).strftime("%Y-%m-%d %H:%M:%S")
            empty_csv = os.path.join(td, "empty.csv")
            Path(empty_csv).write_text("timestamp_et\n")

            climate_csv = os.path.join(td, "climate-1min.csv")
            Path(climate_csv).write_text(
                "timestamp_et,inside_temp_f,setpoint_f,hvac_mode,call_cool,call_heat,"
                "ac_fan_speed,timberline_mode,timberline_zone1,timberline_hot_water,"
                "maxxair_on,maxxair_speed\n"
                f"{ts1},68.5,67.0,off,0,0,off,off,0,0,0,off\n"
            )
            weather_csv = os.path.join(td, "weather-1hr.csv")
            Path(weather_csv).write_text(
                "timestamp_et,lat_round,lon_round,outside_temp_f,outside_humidity_pct,cloud_cover_pct,weather_code\n"
                f"{ts1},34.05,-118.24,44.3,62,20,1\n"
            )
            paths = {
                "rover": empty_csv, "bms": empty_csv, "garmin": empty_csv,
                "climate": climate_csv, "weather": weather_csv,
            }

            d_climate = dashboard_data.build(paths, "24", ET, tab="climate")
            self.assertIn("weather", d_climate)
            self.assertEqual(d_climate["weather"]["outside_temp_f"], [44.3])
            self.assertEqual(d_climate["live"]["weather"]["outside_temp_f"], 44.3)
            self.assertIsNotNone(d_climate["coverage"]["weather"])

            d_solar = dashboard_data.build(paths, "24", ET, tab="solar")
            self.assertNotIn("weather", d_solar)
            self.assertIn("weather", d_solar["live"])


if __name__ == "__main__":
    unittest.main()
