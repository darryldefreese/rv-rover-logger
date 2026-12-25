"""Tests for the read-only Cerbo GX logger and dashboard integration (stdlib only)."""
import json
import os
import sys
import tempfile
import unittest
from datetime import datetime
from zoneinfo import ZoneInfo

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

import cerbo_logger  # noqa: E402
import dashboard_data  # noqa: E402

TZ = ZoneInfo("America/New_York")


def sample_topics(portal="exampleportal"):
    p = f"N/{portal}/"
    vals = {
        "system/0/Relay/0/State": 1,
        "system/0/Relay/1/State": 0,
        "settings/0/Settings/Relay/1/Function": 2,
        "settings/0/Settings/Relay/1/Polarity": 0,
        "vebus/276/State": 3,
        "vebus/276/Mode": 3,
        "vebus/276/Ac/ActiveIn/L1/V": 112.46,
        "vebus/276/Ac/ActiveIn/L1/I": 14.08,
        "vebus/276/Ac/ActiveIn/L1/F": 60.3,
        "vebus/276/Ac/ActiveIn/L1/P": 1532,
        "vebus/276/Ac/ActiveIn/CurrentLimit": 15,
        "vebus/276/Ac/Out/L1/V": 112.46,
        "vebus/276/Ac/Out/L1/I": 0.69,
        "vebus/276/Ac/Out/L1/F": 59.9,
        "vebus/276/Ac/Out/L1/P": 77,
        "vebus/276/Dc/0/Voltage": 53.96,
        "vebus/276/Dc/0/Current": 24.7,
        "vebus/276/Dc/0/Power": 1480,
        "vebus/276/Alarms/LowBattery": 0,
        "vebus/276/Alarms/Overload": 0,
        "battery/1/Info/MaxChargeVoltage": 57.6,
        "battery/1/Info/MaxChargeCurrent": 330,
        "battery/1/Info/MaxDischargeCurrent": 330,
        "battery/1/Soc": 67,
        "battery/1/Dc/0/Voltage": 53.7,
        "battery/1/Dc/0/Current": 23.625,
        "battery/1/Dc/0/Temperature": 11,
        "battery/1/Alarms/LowVoltage": 0,
        "system/0/SystemState/State": 3,
        "system/0/SystemState/ChargeDisabled": 0,
        "system/0/Dc/Battery/Voltage": 53.7,
        "system/0/Dc/Battery/Current": 23.625,
        "system/0/Dc/Battery/Soc": 67,
    }
    return {p + k: v for k, v in vals.items()}


class ParseTests(unittest.TestCase):
    def test_snapshot_maps_relay_multiplus_and_bms(self):
        row = cerbo_logger.snapshot_from_topics(sample_topics(), "exampleportal")
        self.assertEqual(row["relay1_state"], "1")
        self.assertEqual(row["relay1_label"], "Closed")
        self.assertEqual(row["relay2_state"], "0")
        self.assertEqual(row["relay2_label"], "Open")
        self.assertEqual(row["relay2_function_name"], "Manual")
        self.assertEqual(row["vebus_state_name"], "Bulk")
        self.assertEqual(row["vebus_mode_name"], "On")
        self.assertEqual(row["ac_in_p"], "1532")
        self.assertEqual(row["ac_out_p"], "77")
        self.assertEqual(row["bms_cvl_v"], "57.60")
        self.assertEqual(row["bms_ccl_a"], "330")
        self.assertEqual(row["bms_dcl_a"], "330")
        self.assertEqual(row["bms_allow_to_charge"], "")
        self.assertEqual(row["vebus_alarm_active"], "0")
        self.assertEqual(row["bms_alarm_active"], "0")

    def test_payload_value(self):
        self.assertEqual(cerbo_logger.payload_value(b'{"value":0}'), 0)
        self.assertIsNone(cerbo_logger.payload_value(b'{"value":null}'))

    def test_mqtt_publish_allows_only_keepalive(self):
        pkt = cerbo_logger.mqtt_publish_readonly("R/exampleportal/keepalive")
        self.assertEqual(pkt[0] >> 4, 3)
        with self.assertRaises(RuntimeError):
            cerbo_logger.mqtt_publish_readonly("W/exampleportal/system/0/Relay/1/State")
        with self.assertRaises(RuntimeError):
            cerbo_logger.mqtt_publish_readonly("R/exampleportal/system/0/Relay/1/State")

    def test_subscribe_refuses_write_topic(self):
        with self.assertRaises(RuntimeError):
            cerbo_logger.mqtt_subscribe(1, "W/exampleportal/#")

    def test_source_has_no_write_publish(self):
        src = open(os.path.join(ROOT, "cerbo_logger.py"), encoding="utf-8").read()
        self.assertNotIn('mqtt_publish_readonly(f"W/', src)
        self.assertIn("R/{portal}/keepalive", src)
        # The only publish builder refuses anything except R/<id>/keepalive.
        self.assertIn("refusing MQTT publish", src)

    def test_example_config_has_placeholders_only(self):
        cfg = json.load(open(os.path.join(ROOT, "cerbo_config.example.json"), encoding="utf-8"))
        self.assertTrue(str(cfg["password"]).startswith("REPLACE_"))
        self.assertTrue(str(cfg["portal_id"]).startswith("REPLACE_"))


class DashboardCerboTests(unittest.TestCase):
    def test_cerbo_series_live_and_relay_event(self):
        d = tempfile.mkdtemp()
        path = os.path.join(d, "cerbo-1min.csv")
        now = datetime.now(TZ)
        t1 = now.strftime("%Y-%m-%d %H:%M:%S")
        header = cerbo_logger.HEADER
        def row(ts, relay1, label):
            vals = {h: "" for h in header}
            vals.update({
                "timestamp_et": ts,
                "relay1_state": str(relay1),
                "relay1_label": label,
                "relay2_state": "0",
                "relay2_label": "Open",
                "vebus_state": "3",
                "vebus_state_name": "Bulk",
                "vebus_mode": "3",
                "vebus_mode_name": "On",
                "ac_in_p": "1500",
                "ac_out_p": "80",
                "bms_cvl_v": "57.6",
                "bms_ccl_a": "330",
                "bms_dcl_a": "330",
                "vebus_alarm_active": "0",
                "bms_alarm_active": "0",
            })
            return ",".join(vals[h] for h in header)
        earlier = datetime.fromtimestamp(now.timestamp() - 60, TZ).strftime("%Y-%m-%d %H:%M:%S")
        with open(path, "w", encoding="utf-8") as f:
            f.write(",".join(header) + "\n")
            f.write(row(earlier, 1, "Closed") + "\n")
            f.write(row(t1, 0, "Open") + "\n")
        paths = {
            "rover": os.path.join(d, "missing-rover.csv"),
            "bms": os.path.join(d, "missing-bms.csv"),
            "garmin": os.path.join(d, "missing-garmin.csv"),
            "zeus": os.path.join(d, "missing-zeus.csv"),
            "cerbo": path,
        }
        out = dashboard_data.build(paths, "48", TZ)
        self.assertIn("cerbo", out)
        self.assertEqual(out["cerbo"]["relay1_state"], [1, 0])
        self.assertEqual(out["cerbo"]["relay2_state"], [0, 0])
        self.assertEqual(out["live"]["cerbo"]["relay1_label"], "Open")
        self.assertEqual(out["live"]["cerbo"]["relay2_label"], "Open")
        self.assertEqual(out["live"]["cerbo"]["vebus_state_name"], "Bulk")
        kinds = [e["kind"] for e in out["events"]]
        self.assertIn("relay1_open", kinds)
        self.assertNotIn("relay2_open", kinds)
        texts = [e["text"] for e in out["events"]]
        self.assertIn("Cerbo Relay 1 opened", texts)


if __name__ == "__main__":
    unittest.main()
