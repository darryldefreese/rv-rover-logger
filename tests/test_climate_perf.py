"""Tests for the Garmin climate log, incremental CSV cache, downsampling, lazy tabs and delta refresh."""
import csv
import json
import os
import shutil
import sys
import tempfile
import threading
import time
import unittest
import urllib.request
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

import dashboard_data  # noqa: E402
import garmin_logger  # noqa: E402
import rover_api  # noqa: E402

TZ = ZoneInfo("America/New_York")


def toggle(cid, on, unavailable=False):
    flags = (1 if on else 0) | (0x80 if unavailable else 0)
    return (0, flags, 1 if on else 0, None)


def scalar(cid, raw):
    return (5, 0, raw, 22)


def climate_state(over=None):
    st = {
        94: scalar(94, 287444),   # 14.294 C = 57.7 F
        71: scalar(71, 72000),    # 72 F
        68: toggle(68, True), 63: toggle(63, False), 74: toggle(74, False),
        64: toggle(64, False), 65: toggle(65, False),
        184: toggle(184, False), 185: toggle(185, False),
        76: scalar(76, 0),
        73: toggle(73, False, True), 66: toggle(66, False, True), 69: toggle(69, False, True),
        81: toggle(81, True), 82: toggle(82, False), 83: toggle(83, False), 84: toggle(84, False),
        86: scalar(86, 0), 87: toggle(87, False), 95: toggle(95, False),
        24: toggle(24, False),
        54: toggle(54, False), 51: toggle(51, False, True), 52: toggle(52, False, True),
        53: toggle(53, False, True),
    }
    st.update(over or {})
    return st


class ClimateParseTests(unittest.TestCase):
    def row(self, state):
        r = garmin_logger.build_climate_row(state, "2026-12-28 14:00:00")
        return dict(zip(garmin_logger.CLIMATE_HEADER, r))

    def test_live_like_off_state(self):
        r = self.row(climate_state())
        self.assertEqual(r["inside_temp_f"], "57.7")
        self.assertEqual(r["inside_temp_c"], "14.3")
        self.assertEqual(r["setpoint_f"], "72.0")
        self.assertEqual(r["hvac_mode"], "off")
        self.assertEqual(r["ac_fan_speed"], "off")
        self.assertEqual(r["timberline_mode"], "off")
        self.assertEqual(r["maxxair_speed"], "off")
        self.assertEqual(r["maxxair_on"], "0")
        self.assertEqual(r["call_cool"], "0")

    def test_cool_with_fan_auto_and_timberline_diesel(self):
        st = climate_state({
            68: toggle(68, False), 63: toggle(63, True),
            76: scalar(76, 3000),
            81: toggle(81, False), 82: toggle(82, True), 86: scalar(86, 1000),
            87: toggle(87, True),
            24: toggle(24, True),
            54: toggle(54, False, True), 52: toggle(52, True),
            184: toggle(184, True),
        })
        r = self.row(st)
        self.assertEqual(r["hvac_mode"], "cool")
        self.assertEqual(r["hvac_cool"], "1")
        self.assertEqual(r["ac_fan_speed"], "auto")
        self.assertEqual(r["timberline_mode"], "diesel")
        self.assertEqual(r["timberline_zone1"], "1")
        self.assertEqual(r["maxxair_on"], "1")
        self.assertEqual(r["maxxair_speed"], "medium")
        self.assertEqual(r["call_cool"], "1")

    def test_heat_and_electric_modes(self):
        st = climate_state({
            68: toggle(68, False), 74: toggle(74, True), 76: scalar(76, 2000),
            81: toggle(81, False), 84: toggle(84, True),
        })
        r = self.row(st)
        self.assertEqual(r["hvac_mode"], "heat")
        self.assertEqual(r["ac_fan_speed"], "high")
        self.assertEqual(r["timberline_mode"], "both")

    def test_placeholder_inside_temp_is_blank(self):
        r = self.row(climate_state({94: scalar(94, 3732)}))
        self.assertEqual(r["inside_temp_f"], "")

    def test_no_burner_column(self):
        self.assertFalse(any("burner" in c for c in garmin_logger.CLIMATE_HEADER))
        self.assertNotIn(115, garmin_logger.CL.values())

    def test_climate_channels_are_subscribed(self):
        self.assertTrue(set(garmin_logger.CL.values()) <= garmin_logger.WANTED)
        self.assertTrue(set(garmin_logger.CH.values()) <= garmin_logger.WANTED)


def _write(path, header, rows):
    with open(path, "w", newline="") as f:
        w = csv.writer(f)
        w.writerow(header)
        w.writerows(rows)


class CacheTests(unittest.TestCase):
    def setUp(self):
        self.d = tempfile.mkdtemp()
        self.path = os.path.join(self.d, "rover-1min.csv")
        dashboard_data._cache.clear()

    def tearDown(self):
        shutil.rmtree(self.d)

    def test_incremental_append_matches_full_reload(self):
        header = ["timestamp_et", "pv_v", "pv_w", "battery_v", "charge_a", "state_code"]
        base = datetime(2026, 12, 28, 10, 0, 0)
        rows = [[(base + timedelta(minutes=i)).strftime("%Y-%m-%d %H:%M:%S"), 14 + i * 0.1, i, 53, 0, 2]
                for i in range(5)]
        _write(self.path, header, rows)
        first = dashboard_data.load(self.path, dashboard_data.ROVER_COLS, TZ)
        self.assertEqual(len(first["t"]), 5)
        offset_before = dashboard_data._cache[self.path]["offset"]
        with open(self.path, "a", newline="") as f:
            csv.writer(f).writerow([(base + timedelta(minutes=5)).strftime("%Y-%m-%d %H:%M:%S"), 15, 9, 53, 0, 4])
            # partial line should not be consumed yet
            f.write("2026-12-28 10:06:00,16")
        second = dashboard_data.load(self.path, dashboard_data.ROVER_COLS, TZ)
        self.assertEqual(len(second["t"]), 6)
        self.assertGreaterEqual(dashboard_data._cache[self.path]["offset"], offset_before)
        with open(self.path, "a") as f:
            f.write(",3,53,0,2\n")
        third = dashboard_data.load(self.path, dashboard_data.ROVER_COLS, TZ)
        self.assertEqual(len(third["t"]), 7)
        dashboard_data._cache.clear()
        fresh = dashboard_data.load(self.path, dashboard_data.ROVER_COLS, TZ)
        self.assertEqual(third["t"], fresh["t"])
        self.assertEqual(third["pv_v"], fresh["pv_v"])
        self.assertEqual(third["state_name"], fresh["state_name"])

    def test_truncation_reloads(self):
        header = ["timestamp_et", "pv_v", "pv_w", "battery_v", "charge_a", "state_code"]
        _write(self.path, header, [["2026-12-28 10:00:00", 14, 0, 53, 0, 2],
                                   ["2026-12-28 10:01:00", 15, 0, 53, 0, 2]])
        dashboard_data.load(self.path, dashboard_data.ROVER_COLS, TZ)
        _write(self.path, header, [["2026-12-28 11:00:00", 16, 0, 53, 0, 2]])
        out = dashboard_data.load(self.path, dashboard_data.ROVER_COLS, TZ)
        self.assertEqual(len(out["t"]), 1)
        self.assertEqual(out["pv_v"], [16.0])


class DashboardApiTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.d = tempfile.mkdtemp()
        cls.saved = {}
        names = ["CSV_PATH", "BMS_CSV_PATH", "GARMIN_CSV_PATH", "ZEUS_CSV_PATH", "CERBO_CSV_PATH",
                 "CLIMATE_CSV_PATH", "RESTARTS_CSV_PATH"]
        for n in names:
            cls.saved[n] = getattr(rover_api, n)
        now = datetime.now(TZ).replace(second=0, microsecond=0)
        rover = os.path.join(cls.d, "rover-1min.csv")
        with open(rover, "w", newline="") as f:
            w = csv.writer(f)
            w.writerow(["timestamp_et", "battery_v", "rover_soc_pct", "charge_a", "pv_v", "pv_a", "pv_w",
                        "state_code", "state_name", "controller_temp_c", "battery_temp_c", "today_min_v",
                        "today_max_v", "today_max_a", "today_max_w", "today_ah", "today_wh", "faults_hex",
                        "connect_s"])
            for i in range(60 * 50):
                ts = (now - timedelta(minutes=60 * 50 - i)).strftime("%Y-%m-%d %H:%M:%S")
                w.writerow([ts, 53.1, 100, 0, 14 + (i % 7), 0, i % 20, 2, "MPPT", 26, 25, 53, 53, 0, 0, 0, 0,
                            "00000000", 3])
        climate = os.path.join(cls.d, "climate-1min.csv")
        with open(climate, "w", newline="") as f:
            w = csv.writer(f)
            w.writerow(garmin_logger.CLIMATE_HEADER)
            for i in range(180):
                ts = (now - timedelta(minutes=180 - i)).strftime("%Y-%m-%d %H:%M:%S")
                mode = "cool" if 60 <= i < 120 else "off"
                w.writerow([ts, 68 + (i % 5) * 0.1, 20, 72, mode, 0 if mode == "cool" else 1,
                            1 if mode == "cool" else 0, 0, 0, 0, 0, 0, "auto" if mode == "cool" else "off",
                            "diesel" if i > 150 else "off", 1 if i > 150 else 0, 1 if i > 150 else 0, 0,
                            0, "off", 25])
        rover_api.CSV_PATH = rover
        rover_api.CLIMATE_CSV_PATH = climate
        for n, fn in (("BMS_CSV_PATH", "bms"), ("GARMIN_CSV_PATH", "garmin"), ("ZEUS_CSV_PATH", "zeus"),
                      ("CERBO_CSV_PATH", "cerbo"), ("RESTARTS_CSV_PATH", "restarts")):
            setattr(rover_api, n, os.path.join(cls.d, "missing-" + fn))
        cls.now = now
        cls.srv = rover_api.RoverHTTPServer(("127.0.0.1", 0), rover_api.RoverHandler)
        cls.port = cls.srv.server_address[1]
        threading.Thread(target=cls.srv.serve_forever, daemon=True).start()

    @classmethod
    def tearDownClass(cls):
        cls.srv.shutdown()
        cls.srv.server_close()
        for k, v in cls.saved.items():
            setattr(rover_api, k, v)
        shutil.rmtree(cls.d)

    def get(self, path):
        with urllib.request.urlopen(f"http://127.0.0.1:{self.port}{path}") as r:
            return r.status, json.loads(r.read().decode())

    def test_full_payload_includes_climate(self):
        st, j = self.get("/api/dashboard?hours=24")
        self.assertEqual(st, 200)
        self.assertIn("climate", j)
        self.assertIn("climate_modes", j)
        self.assertEqual(j["live"]["climate"]["setpoint_f"], 72)
        self.assertFalse(j.get("partial"))
        kinds = {e["kind"] for e in j["events"]}
        self.assertIn("hvac", kinds)
        self.assertIn("timberline", kinds)
        self.assertNotIn("weather", j)
        self.assertNotIn("location", j)

    def test_downsample_after_24h(self):
        _, day = self.get("/api/dashboard?hours=24")
        _, two = self.get("/api/dashboard?hours=48")
        self.assertFalse(day["downsampled"])
        self.assertGreater(len(day["rover"]["t"]), 1000)
        self.assertTrue(two["downsampled"])
        self.assertLessEqual(len(two["rover"]["t"]), 800)
        self.assertGreater(len(two["rover"]["t"]), 100)

    def test_lazy_tab_omits_other_series(self):
        _, solar = self.get("/api/dashboard?hours=24&tab=solar")
        self.assertTrue(solar["partial"])
        self.assertEqual(solar["tab"], "solar")
        self.assertIn("rover", solar)
        self.assertNotIn("climate", solar)
        self.assertNotIn("cerbo", solar)
        self.assertIn("live", solar)
        _, clim = self.get("/api/dashboard?hours=24&tab=climate")
        self.assertIn("climate", clim)
        self.assertNotIn("rover", clim)
        self.assertIn("live", clim)

    def test_delta_returns_only_newer_rows(self):
        _, full = self.get("/api/dashboard?hours=24&tab=solar")
        last = full["t0"] + full["rover"]["t"][-1]
        _, delta = self.get(f"/api/dashboard?hours=24&tab=solar&since={last - 180}")
        self.assertTrue(delta["delta"])
        self.assertLess(len(delta["rover"]["t"]), len(full["rover"]["t"]))
        self.assertTrue(all(delta["t0"] + t > last - 180 for t in delta["rover"]["t"]))
        self.assertIn("events", delta)

    def test_delta_keeps_downsampled_flag_for_long_ranges(self):
        # Refresh asks for rows newer than the last one. The slice is tiny, but the
        # 48 h range it belongs to is downsampled, and the page uses the flag to
        # decide how far apart points may be before a line is broken.
        _, full = self.get("/api/dashboard?hours=48&tab=solar")
        self.assertTrue(full["downsampled"])
        last = full["t0"] + full["rover"]["t"][-1]
        _, delta = self.get(f"/api/dashboard?hours=48&tab=solar&since={last - 60}")
        self.assertTrue(delta["delta"])
        self.assertLess(len(delta["rover"]["t"]), 10)
        self.assertTrue(delta["downsampled"])
        _, day = self.get("/api/dashboard?hours=24&tab=solar")
        last = day["t0"] + day["rover"]["t"][-1]
        _, dday = self.get(f"/api/dashboard?hours=24&tab=solar&since={last - 60}")
        self.assertFalse(dday["downsampled"])

    def test_snapshot_still_full(self):
        with urllib.request.urlopen(f"http://127.0.0.1:{self.port}/snapshot.html?hours=48") as r:
            html = r.read().decode()
        self.assertEqual(r.status, 200)
        self.assertIn("window.__SNAPSHOT__", html)
        self.assertIn("Climate", html)

    def test_raw_climate(self):
        st, j = self.get("/api/raw?source=climate&limit=3")
        self.assertEqual(st, 200)
        self.assertEqual(j["source"], "climate")
        self.assertEqual(len(j["rows"]), 3)


class ClimateMarkerTests(unittest.TestCase):
    def series(self):
        base = 1_000_000
        t = [base + 60 * i for i in range(8)]
        return {
            "t": t,
            "hvac_mode": ["off", "cool", "cool", "heat", "off", "off", "off", "off"],
            "timberline_mode": ["off", "off", "diesel", "diesel", "both", "off", "off", "off"],
            "timberline_zone1": [0, 0, 1, 1, 1, 0, 0, 0],
            "timberline_hot_water": [0, 0, 0, 1, 1, 1, 0, 0],
            "ac_fan_speed": ["off", "auto", "low", "low", "off", "off", "off", "off"],
            "maxxair_on": [0, 0, 0, 0, 1, 1, 0, 0],
            "maxxair_speed": ["off", "off", "off", "off", "low", "high", "off", "off"],
        }

    def test_marker_labels_and_groups(self):
        cl = self.series()
        marks = dashboard_data.climate_markers(cl, cl["t"][0], cl["t"][-1])
        got = [(m[0] // 60, m[1], m[2]) for m in marks]
        self.assertIn((1, "ac", "A/C Cool"), got)
        self.assertIn((1, "ac_fan", "A/C Fan Auto"), got)
        self.assertIn((2, "ac_fan", "A/C Fan Low"), got)
        self.assertIn((2, "timberline", "Timberline On (Diesel)"), got)
        self.assertIn((3, "heat", "Heat On"), got)
        self.assertIn((3, "timberline", "Hot Water On"), got)
        self.assertIn((4, "heat", "Heat Off"), got)
        self.assertIn((4, "timberline", "Timberline Diesel + Electric"), got)
        self.assertIn((4, "maxxair", "MaxxAir Low"), got)
        self.assertIn((5, "timberline", "Timberline Off"), got)
        # Zone 1 Heater changes continue to be logged but are not shown on the chart.
        self.assertFalse(any(m[2].lower().startswith(("heater", "zone heat")) for m in marks))
        self.assertIn((5, "maxxair", "MaxxAir High"), got)
        self.assertIn((6, "timberline", "Hot Water Off"), got)
        self.assertIn((6, "maxxair", "MaxxAir Off"), got)
        offsets = [m[0] for m in marks]
        self.assertEqual(offsets, sorted(offsets))

    def test_markers_respect_window_and_gaps(self):
        cl = self.series()
        marks = dashboard_data.climate_markers(cl, cl["t"][3], cl["t"][4])
        self.assertTrue(marks)
        self.assertTrue(all(0 <= m[0] <= cl["t"][4] - cl["t"][3] for m in marks))
        self.assertFalse(any(m[2] == "A/C Cool" for m in marks))
        gap = self.series()
        gap["t"] = [gap["t"][0] + i * 3600 for i in range(8)]  # hourly rows: gaps exceed limit
        self.assertEqual(dashboard_data.climate_markers(gap, 0, 10**12), [])

    def test_dashboard_html_draws_climate_markers(self):
        html = open(os.path.join(ROOT, "dashboard.html"), encoding="utf-8").read()
        self.assertIn("p.climateMarks", html)
        self.assertIn("climateMarks:true", html)
        self.assertIn("D.climate_markers", html)


class LabelTests(unittest.TestCase):
    def test_rover_mode_label_drawn_on_mobile_and_margin_fits(self):
        html = open(os.path.join(ROOT, "dashboard.html"), encoding="utf-8").read()
        self.assertNotIn("if(!mob)c.fillText('Rover mode'", html)
        self.assertIn("c.fillText('Rover mode',L-4,y+mh/2)", html)
        self.assertIn("stripLabs", html)
        self.assertIn('data-t="climate"', html)
        self.assertNotIn('data-t="weather"', html.lower())
        self.assertIn("outside_temp_f", html)


if __name__ == "__main__":
    unittest.main()
