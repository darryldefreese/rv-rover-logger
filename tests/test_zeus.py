"""Unit tests for the read-only ARCO Zeus logger, dashboard alternator data and
the power_alerts solar fallback (stdlib only, no Bluetooth needed)."""
import datetime as dt
import json
import os
import struct
import sys
import tempfile
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

import zeus_logger  # noqa: E402
import dashboard_data  # noqa: E402
import power_alerts  # noqa: E402

# Real frames captured passively from the Zeus on 2026-12-23 (engine running).
D000_A = "d000020f0d1391038e0141015eb3714219845542"   # 60.43 A, 53.38 V
D002_A = "d002040100000000000000007b47fe3b8081d739"
D003 = "d00300000000c842333363420000000000000000"     # limit 100.0, setpoint 56.8
D000_LAST = "d000020f0d15b90277014101d7555742a0495642"   # 53.83 A, 53.57 V


def frame(hexstr):
    return bytes.fromhex(hexstr)


class ParserTests(unittest.TestCase):
    def test_decode_first_burst(self):
        c = zeus_logger.Collector()
        for h in (D000_A, D002_A, D003):
            c.feed(frame(h))
        self.assertTrue(c.complete())
        d = zeus_logger.decode(c, -61)
        self.assertEqual(d["alt_current_a"], "60.43")
        self.assertEqual(d["alt_voltage_v"], "53.38")
        self.assertEqual(d["alt_power_w"], "3225.4")
        self.assertEqual(d["setpoint_v"], "56.80")
        self.assertEqual(d["limit_pct"], "100.0")
        self.assertEqual(d["raw_u16_a"], "913")
        self.assertEqual(d["raw_u16_b"], "398")
        self.assertEqual(d["raw_temp_b5"], "19")
        self.assertEqual(d["raw_state_b3"], "0x0f")
        self.assertEqual(d["rssi"], "-61")

    def test_decode_last_burst(self):
        c = zeus_logger.Collector()
        c.feed(frame(D000_LAST))
        d = zeus_logger.decode(c)
        self.assertEqual(d["alt_current_a"], "53.83")
        self.assertEqual(d["alt_voltage_v"], "53.57")
        self.assertEqual(d["setpoint_v"], "")  # no d0 03 frame yet

    def test_unknown_frames_ignored(self):
        c = zeus_logger.Collector()
        c.feed(b"\x01\x02")
        c.feed(bytes.fromhex("d005" + "00" * 18))
        self.assertEqual(c.total(), 0)
        self.assertEqual(c.other, 2)

    def test_parse_capture_counts(self):
        bursts = []
        for i in range(3):
            for h in (D000_A, D002_A, D003):
                bursts.append({"t": "2026-12-23T14:33:%02d" % i, "hex": h})
        with tempfile.NamedTemporaryFile("w", suffix=".json", delete=False) as f:
            json.dump({"packets": bursts}, f)
        try:
            rows, stats = zeus_logger.parse_capture(f.name)
        finally:
            os.unlink(f.name)
        self.assertEqual(stats["packets"], 9)
        self.assertEqual(len(rows), 3)

    def test_no_write_path(self):
        src = open(os.path.join(ROOT, "zeus_logger.py")).read()
        code = "\n".join(ln for ln in src.splitlines() if not ln.lstrip().startswith("#"))
        body = code.split('"""', 2)[-1]
        self.assertNotIn("write_gatt_char", body)
        self.assertNotIn("6e400002", body)
        self.assertEqual(zeus_logger.NOTIFY, "6e400003-b5a3-f393-e0a9-e50e24dcca9e")


class GateTests(unittest.TestCase):
    HDR = "timestamp_et,engine_rpm,engine_rpm_available\n"

    def gate(self, rows, now):
        with tempfile.NamedTemporaryFile("w", suffix=".csv", delete=False) as f:
            f.write(self.HDR + rows)
        try:
            return zeus_logger.garmin_engine_state(f.name, now)[0]
        finally:
            os.unlink(f.name)

    def test_engine_off_fresh(self):
        now = dt.datetime(2026, 12, 23, 14, 40, 30)
        self.assertEqual(self.gate("2026-12-23 14:40:03,,0\n", now), "off")
        self.assertEqual(self.gate("2026-12-23 14:40:03,0.0,1\n", now), "off")

    def test_engine_running_scaled(self):
        now = dt.datetime(2026, 12, 23, 14, 33, 30)
        self.assertEqual(self.gate("2026-12-23 14:33:04,649125,1\n", now), "running")

    def test_stale_is_unknown(self):
        now = dt.datetime(2026, 12, 23, 14, 50, 30)
        self.assertEqual(self.gate("2026-12-23 14:40:03,,0\n", now), "unknown")

    def test_missing_is_unknown(self):
        self.assertEqual(zeus_logger.garmin_engine_state("/nonexistent/garmin.csv")[0], "unknown")


class DashboardTests(unittest.TestCase):
    def test_alternator_summary(self):
        from zoneinfo import ZoneInfo
        tz = ZoneInfo("America/New_York")
        with tempfile.TemporaryDirectory() as d:
            g = os.path.join(d, "garmin-1min.csv")
            with open(g, "w") as f:
                f.write("timestamp_et,shore_connected,house_v,house_a,house_power_w,engine_rpm,engine_rpm_available\n")
                f.write("2026-12-23 14:32:03,0,52.4,-5.4,283.0,0.0,1\n")
                f.write("2026-12-23 14:33:04,0,52.7,24.3,-1280.6,649125,1\n")
                f.write("2026-12-23 14:34:02,0,53.5,36.3,-1942,734125,1\n")
                f.write("2026-12-23 14:37:03,0,53.0,-3.0,159.0,,0\n")
            z = os.path.join(d, "zeus-1min.csv")
            with open(z, "w") as f:
                f.write(",".join(zeus_logger.HEADER) + "\n")
                f.write("2026-12-23 14:33:44,60.43,53.38,3225.4,56.80,100.0,913,398,19,0x0f,,,,,,,\n")
                f.write("2026-12-23 14:34:40,53.83,53.57,2884.0,56.80,100.0,697,375,21,0x0f,,,,,,,\n")
            paths = {"rover": os.path.join(d, "none.csv"), "bms": os.path.join(d, "none.csv"),
                     "garmin": g, "zeus": z}
            out = dashboard_data.build(paths, "all", tz)
        self.assertEqual(out["garmin"]["engine_rpm"][1], 649)
        self.assertEqual(len(out["zeus"]["t"]), 2)
        lr = out["alternator"]["last_run"]
        self.assertEqual(lr["net_w_max"], 1942)
        self.assertEqual(lr["zeus"]["samples"], 2)
        self.assertEqual(lr["zeus"]["a_max"], 60.4)


class AlertFallbackTests(unittest.TestCase):
    def test_stale_rover_solar_defaults_to_zero(self):
        with tempfile.TemporaryDirectory() as d:
            now = dt.datetime.now().replace(microsecond=0)
            ts = lambda m: (now - dt.timedelta(minutes=m)).strftime("%Y-%m-%d %H:%M:%S")
            with open(os.path.join(d, "garmin-1min.csv"), "w") as f:
                f.write("timestamp_et,shore_connected,house_v,house_a,house_power_w,house_soc_pct,engine_rpm,engine_rpm_available\n")
                f.write(f"{ts(0)},0,52.7,24.3,-1280.6,64,649125,1\n")
            with open(os.path.join(d, "rover-1min.csv"), "w") as f:
                f.write("timestamp_et,charge_a,pv_w\n")
                f.write(f"{ts(30)},0.00,0\n")  # stale Rover row
            old = dict(power_alerts.LOGS)
            power_alerts.LOGS.update({k: os.path.join(d, k + "-1min.csv") for k in ("garmin", "bms", "rover")})
            try:
                s = power_alerts.Snap()
                self.assertIsNone(s.solar_a)
                self.assertAlmostEqual(s.net_a, 24.3)
            finally:
                power_alerts.LOGS.clear()
                power_alerts.LOGS.update(old)


if __name__ == "__main__":
    unittest.main()
