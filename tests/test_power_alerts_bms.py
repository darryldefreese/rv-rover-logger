"""Unit tests for BMS and full-battery push alerts (stdlib only, no network)."""
import contextlib
import csv
import datetime as dt
import io
import json
import os
import sys
import tempfile
import unittest
from unittest import mock

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

import power_alerts  # noqa: E402


class BmsAlertTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        d = self.tmp.name
        self.now = dt.datetime(2026, 12, 30, 7, 0, 20)
        self.sent = []
        self.bms = {
            "soc_pct": "99", "pack_v": "53.0", "current_a": "-2.1",
            "charge_disabled": "0", "status_flags": "AUX Contacts State",
            "cell_max_v": "3.320", "cell_min_v": "3.310",
        }
        self.cerbo = {
            "bms_alarm_active": "0", "bms_alarms": "",
            "system_charge_disabled": "0", "bms_allow_to_charge": "",
            "bms_cvl_v": "54.40", "bms_ccl_a": "330.0",
            "bms_soc_pct": "99.0", "bms_v": "53.00", "bms_a": "-2.00",
        }
        self.garmin = {"shore_connected": "0"}
        logs = {k: os.path.join(d, k + "-1min.csv") for k in ("garmin", "bms", "rover", "cerbo")}
        for p in (
            mock.patch.dict(power_alerts.LOGS, logs, clear=True),
            mock.patch.object(power_alerts, "BASE", d),
            mock.patch.object(power_alerts, "STATE", os.path.join(d, "power_alerts_state.json")),
            mock.patch.object(power_alerts, "LOCK", os.path.join(d, ".power_alerts.lock")),
            mock.patch.object(power_alerts, "CONFIG", os.path.join(d, "ntfy_config.json")),
            mock.patch.object(power_alerts, "now_et", lambda: self.now),
            mock.patch.object(power_alerts, "send_ntfy", side_effect=self.capture),
        ):
            p.start()
            self.addCleanup(p.stop)
        self.old_state = {
            "shore_online": False, "alternator_online": False,
            "alt_on_count": 0, "alt_off_count": 0,
            "seeded_et": "2026-12-22 08:26:14",
        }
        self.write_state(self.old_state)

    def capture(self, cfg, title, body, tags, priority=None, dry=False):
        self.sent.append({"title": title, "body": body, "tags": tags,
                          "priority": priority, "dry": dry})
        return True

    def write_state(self, st):
        with open(power_alerts.STATE, "w") as f:
            json.dump(st, f)

    def state(self):
        with open(power_alerts.STATE) as f:
            return json.load(f)

    def write_csv(self, name, row, age_min=0):
        path = power_alerts.LOGS[name]
        if row is None:
            if os.path.exists(path):
                os.remove(path)
            return
        ts = (self.now - dt.timedelta(minutes=age_min)).strftime(power_alerts.TS_FMT)
        data = dict(timestamp_et=ts, **row)
        with open(path, "w", newline="") as f:
            w = csv.DictWriter(f, fieldnames=list(data))
            w.writeheader()
            w.writerow(data)

    def run_alerts(self, bms="fresh", cerbo="fresh", dry=False, missing_garmin=False):
        self.now += dt.timedelta(minutes=1)
        for name, row, mode in (("bms", self.bms, bms), ("cerbo", self.cerbo, cerbo)):
            if mode == "missing":
                self.write_csv(name, None)
            else:
                self.write_csv(name, row, age_min=10 if mode == "stale" else 0)
        self.write_csv("garmin", None if missing_garmin else self.garmin)
        self.sent.clear()
        with contextlib.redirect_stdout(io.StringIO()) as out:
            rc = power_alerts.evaluate({"url": "https://example.invalid"}, dry=dry)
        self.assertEqual(rc, 0)
        self.output = out.getvalue()
        return [a["title"] for a in self.sent]

    def seed(self):
        self.assertEqual(self.run_alerts(), [])

    def test_upgrade_seeds_existing_state_without_alerts(self):
        self.assertEqual(self.run_alerts(), [])
        st = self.state()
        self.assertIs(st["bms_charge_disabled"], False)
        self.assertIs(st["bms_alarm_active"], False)
        self.assertIs(st["battery_full_notified"], False)
        self.assertEqual(st["seeded_et"], self.old_state["seeded_et"])
        self.assertIs(st["shore_online"], False)
        self.assertEqual(self.run_alerts(), [])

    def test_upgrade_seeds_active_conditions_silently(self):
        self.bms.update(soc_pct="100", charge_disabled="1",
                        status_flags="AUX Contacts State; High Voltage State")
        self.cerbo.update(bms_alarm_active="1", bms_alarms="HighVoltage")
        self.assertEqual(self.run_alerts(), [])
        st = self.state()
        self.assertTrue(st["bms_charge_disabled"])
        self.assertTrue(st["bms_alarm_active"])
        self.assertTrue(st["battery_full_notified"])
        self.assertEqual(self.run_alerts(), [])

        self.bms.update(soc_pct="99", charge_disabled="0", status_flags="AUX Contacts State")
        self.cerbo.update(bms_alarm_active="0", bms_alarms="")
        self.assertCountEqual(self.run_alerts(), ["BMS Charging Resumed", "BMS Alarm Cleared"])

    def test_upgrade_waits_for_fresh_data_before_seeding(self):
        self.assertEqual(self.run_alerts(bms="stale", cerbo="missing"), [])
        for key in ("bms_charge_disabled", "bms_alarm_active", "battery_full_notified"):
            self.assertNotIn(key, self.state())
        self.bms.update(soc_pct="100", charge_disabled="1", status_flags="High Voltage State")
        self.assertEqual(self.run_alerts(), [])
        self.assertTrue(self.state()["battery_full_notified"])

    def test_first_ever_run_seeds_all_alerts(self):
        os.remove(power_alerts.STATE)
        self.bms["soc_pct"] = "100"
        self.assertEqual(self.run_alerts(), [])
        self.assertTrue(self.state()["battery_full_notified"])
        self.assertEqual(self.run_alerts(), [])

    def test_charge_disabled_and_resumed_for_each_source(self):
        cases = (
            (self.bms, "charge_disabled", "1", "0", "BMS charge_disabled=1"),
            (self.cerbo, "system_charge_disabled", "1", "0", "Cerbo system_charge_disabled=1"),
            (self.cerbo, "bms_allow_to_charge", "0", "1", "Cerbo bms_allow_to_charge=0"),
        )
        self.seed()
        for row, key, disabled, allowed, source in cases:
            with self.subTest(source=source):
                row[key] = disabled
                self.assertEqual(self.run_alerts(), ["BMS Charging Disabled"])
                alert = self.sent[0]
                self.assertEqual(alert["priority"], "high")
                self.assertIn("warning", alert["tags"])
                for detail in (source, "SOC 99%", "53.0 V", "-2.1 A", "3.320 V", "AUX Contacts State"):
                    self.assertIn(detail, alert["body"])
                self.assertEqual(self.run_alerts(), [])
                row[key] = allowed
                self.assertEqual(self.run_alerts(), ["BMS Charging Resumed"])
                self.assertIn(self.sent[0]["priority"], (None, "default", "normal"))
                self.assertIn("white_check_mark", self.sent[0]["tags"])
                self.assertIn("battery", self.sent[0]["tags"])
                self.assertEqual(self.run_alerts(), [])

    def test_blank_allow_to_charge_does_not_trigger(self):
        self.seed()
        for value in ("", " ", "1"):
            self.cerbo["bms_allow_to_charge"] = value
            self.assertEqual(self.run_alerts(), [])
            self.assertFalse(self.state()["bms_charge_disabled"])

    def test_charging_resumes_only_after_all_sources_clear(self):
        self.seed()
        self.bms.update(charge_disabled="1",
                        status_flags="AUX Contacts State; Charge Disable State")
        self.cerbo["system_charge_disabled"] = "1"
        self.assertEqual(self.run_alerts(), ["BMS Charging Disabled"])
        body = self.sent[0]["body"]
        self.assertIn("BMS charge_disabled=1", body)
        self.assertIn("Cerbo system_charge_disabled=1", body)
        self.assertIn("Charge Disable State", body)
        self.bms.update(charge_disabled="0", status_flags="AUX Contacts State")
        self.assertEqual(self.run_alerts(), [])
        self.cerbo["system_charge_disabled"] = "0"
        self.assertEqual(self.run_alerts(), ["BMS Charging Resumed"])

    def test_cerbo_alarm_active_and_cleared(self):
        self.seed()
        self.cerbo.update(bms_alarm_active="1", bms_alarms="HighVoltage;HighCellTemp")
        self.assertEqual(self.run_alerts(), ["BMS Alarm Active"])
        a = self.sent[0]
        self.assertEqual(a["priority"], "high")
        self.assertIn("warning", a["tags"])
        for detail in ("HighVoltage", "HighCellTemp", "SOC 99%", "53.0 V", "-2.1 A"):
            self.assertIn(detail, a["body"])
        self.assertEqual(self.run_alerts(), [])
        self.cerbo.update(bms_alarm_active="0", bms_alarms="")
        self.assertEqual(self.run_alerts(), ["BMS Alarm Cleared"])
        self.assertIn("HighVoltage", self.sent[0]["body"])
        self.assertEqual(self.run_alerts(), [])

    def test_cerbo_alarm_without_name(self):
        self.seed()
        self.cerbo["bms_alarm_active"] = "1"
        self.assertEqual(self.run_alerts(), ["BMS Alarm Active"])
        self.assertIn("Cerbo: BMS alarm", self.sent[0]["body"])

    def test_normal_bms_status_flags_do_not_trigger(self):
        self.seed()
        for flags in (
            "", "AUX Contacts State", "AUX Contacts State; Heater State",
            "Charge Source Detected; AC Power Present; TSM Charger Present",
            "NeverDie Reserve State; Reserve Voltage Range; Power Off State; AGSR State",
            "Auxiliary Input 1 State; charging; discharging; bit22",
        ):
            with self.subTest(flags=flags):
                self.bms["status_flags"] = flags
                self.assertEqual(self.run_alerts(), [])

    def test_each_bms_fault_flag_triggers_alarm(self):
        self.seed()
        faults = (
            "High Voltage State", "OptoLoop Cell Loop open", "Low Voltage State",
            "Battery Protection State", "AUX Contacts Error", "Pre-charge Error",
            "Contactor Flutter", "TSM Charger Error", "External Temp Sensor Error",
            "High Temperature State", "Low Temperature State", "Overcurrent State",
        )
        for fault in faults:
            with self.subTest(fault=fault):
                self.bms["status_flags"] = "AUX Contacts State; " + fault
                self.assertEqual(self.run_alerts(), ["BMS Alarm Active"])
                self.assertIn("BMS: " + fault, self.sent[0]["body"])
                self.bms["status_flags"] = "AUX Contacts State"
                self.assertEqual(self.run_alerts(), ["BMS Alarm Cleared"])

    def test_alarm_stays_active_until_both_sources_clear(self):
        self.seed()
        self.bms["status_flags"] = "AUX Contacts State; Overcurrent State"
        self.cerbo.update(bms_alarm_active="1", bms_alarms="HighDischargeCurrent")
        self.assertEqual(self.run_alerts(), ["BMS Alarm Active"])
        self.cerbo.update(bms_alarm_active="0", bms_alarms="")
        self.assertEqual(self.run_alerts(), [])
        self.bms["status_flags"] = "AUX Contacts State"
        self.assertEqual(self.run_alerts(), ["BMS Alarm Cleared"])

    def test_battery_full_hysteresis(self):
        self.seed()
        self.bms["soc_pct"] = "100"
        self.assertEqual(self.run_alerts(), ["Battery Full (100%)"])
        a = self.sent[0]
        self.assertIn(a["priority"], (None, "default", "normal"))
        self.assertEqual(a["tags"], "battery,white_check_mark")
        self.assertTrue(self.state()["battery_full_notified"])
        for soc in ("100", "99", "100", "96", "95.1", "100"):
            with self.subTest(soc=soc):
                self.bms["soc_pct"] = soc
                self.assertEqual(self.run_alerts(), [])
                self.assertTrue(self.state()["battery_full_notified"])
        self.bms["soc_pct"] = "95"
        self.assertEqual(self.run_alerts(), [])
        self.assertFalse(self.state()["battery_full_notified"])
        self.bms["soc_pct"] = "99"
        self.assertEqual(self.run_alerts(), [])
        self.bms["soc_pct"] = "100"
        self.assertEqual(self.run_alerts(), ["Battery Full (100%)"])

    def test_battery_full_prefers_fresh_bms(self):
        self.seed()
        self.cerbo["bms_soc_pct"] = "100"
        self.assertEqual(self.run_alerts(), [])
        self.bms["soc_pct"] = "100"
        self.assertEqual(self.run_alerts(), ["Battery Full (100%)"])

    def test_battery_full_falls_back_to_cerbo(self):
        for mode in ("stale", "missing"):
            with self.subTest(mode=mode):
                self.write_state(self.old_state)
                self.bms["soc_pct"] = "99"
                self.cerbo["bms_soc_pct"] = "99"
                self.seed()
                self.bms["soc_pct"] = "50"
                self.cerbo["bms_soc_pct"] = "100"
                self.assertEqual(self.run_alerts(bms=mode), ["Battery Full (100%)"])
                self.assertIn("Source: Cerbo", self.sent[0]["body"])

    def test_stale_or_missing_logs_do_not_trigger(self):
        self.seed()
        self.bms.update(soc_pct="100", charge_disabled="1", status_flags="High Voltage State")
        self.cerbo.update(system_charge_disabled="1", bms_allow_to_charge="0",
                          bms_alarm_active="1", bms_alarms="HighVoltage", bms_soc_pct="100")
        for bms, cerbo in (("stale", "stale"), ("missing", "missing"),
                           ("stale", "missing"), ("missing", "stale")):
            with self.subTest(bms=bms, cerbo=cerbo):
                self.assertEqual(self.run_alerts(bms=bms, cerbo=cerbo), [])
        # Restore each source only after clearing the other unavailable source.
        self.bms.update(charge_disabled="0", status_flags="AUX Contacts State", soc_pct="99")
        self.assertEqual(self.run_alerts(cerbo="stale"), [])
        self.cerbo.update(system_charge_disabled="0", bms_allow_to_charge="",
                          bms_alarm_active="0", bms_alarms="", bms_soc_pct="99")
        self.bms.update(charge_disabled="1", status_flags="High Voltage State", soc_pct="100")
        self.assertEqual(self.run_alerts(bms="stale"), [])

    def test_stale_or_missing_logs_do_not_clear_active_conditions(self):
        for source in ("bms", "cerbo"):
            for mode in ("stale", "missing"):
                with self.subTest(source=source, mode=mode):
                    self.bms.update(charge_disabled="0", status_flags="AUX Contacts State")
                    self.cerbo.update(system_charge_disabled="0", bms_allow_to_charge="",
                                      bms_alarm_active="0", bms_alarms="")
                    self.write_state(self.old_state)
                    self.seed()
                    if source == "bms":
                        self.bms.update(charge_disabled="1", status_flags="High Voltage State")
                    else:
                        self.cerbo.update(bms_allow_to_charge="0", bms_alarm_active="1",
                                          bms_alarms="HighVoltage")
                    modes = {source: "fresh"}
                    self.assertCountEqual(self.run_alerts(**modes),
                                          ["BMS Charging Disabled", "BMS Alarm Active"])
                    self.bms.update(charge_disabled="0", status_flags="AUX Contacts State")
                    self.cerbo.update(system_charge_disabled="0", bms_allow_to_charge="",
                                      bms_alarm_active="0", bms_alarms="")
                    self.assertEqual(self.run_alerts(**{source: mode}), [])
                    self.assertTrue(self.state()["bms_charge_disabled"])
                    self.assertTrue(self.state()["bms_alarm_active"])
                    self.assertEqual(self.run_alerts(bms="missing", cerbo="missing"), [])
                    self.assertCountEqual(self.run_alerts(),
                                          ["BMS Charging Resumed", "BMS Alarm Cleared"])

    def test_stale_soc_does_not_reset_full_hysteresis(self):
        self.seed()
        self.bms["soc_pct"] = "100"
        self.assertEqual(self.run_alerts(), ["Battery Full (100%)"])
        self.bms["soc_pct"] = "80"
        self.cerbo["bms_soc_pct"] = "80"
        self.assertEqual(self.run_alerts(bms="stale", cerbo="missing"), [])
        self.assertTrue(self.state()["battery_full_notified"])

    def test_blank_fields_do_not_clear_active_conditions(self):
        self.seed()
        self.bms.update(charge_disabled="1", status_flags="AUX Contacts State")
        self.cerbo.update(bms_alarm_active="1", bms_alarms="HighVoltage")
        self.assertCountEqual(self.run_alerts(), ["BMS Charging Disabled", "BMS Alarm Active"])
        self.bms.update(charge_disabled="", soc_pct="")
        self.cerbo.update(bms_alarm_active="", bms_soc_pct="invalid")
        self.assertEqual(self.run_alerts(), [])
        self.assertTrue(self.state()["bms_charge_disabled"])
        self.assertTrue(self.state()["bms_alarm_active"])

    def test_bms_alert_works_with_only_one_logger_available(self):
        self.assertEqual(self.run_alerts(cerbo="missing"), [])
        self.bms["charge_disabled"] = "1"
        del self.bms["cell_max_v"]
        self.assertEqual(self.run_alerts(cerbo="missing", missing_garmin=True),
                         ["BMS Charging Disabled"])
        self.assertNotIn("peak cell", self.sent[0]["body"])
        self.bms["charge_disabled"] = "0"
        self.assertEqual(self.run_alerts(cerbo="missing"), ["BMS Charging Resumed"])

    def test_empty_csv_files_are_handled(self):
        self.seed()
        for name in ("bms", "cerbo"):
            open(power_alerts.LOGS[name], "w").close()
        self.sent.clear()
        with contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(power_alerts.evaluate({"url": "https://example.invalid"}), 0)
        self.assertEqual(self.sent, [])
        self.assertFalse(self.state()["bms_charge_disabled"])

    def test_dry_run_neither_saves_nor_sends_live(self):
        with open(power_alerts.STATE, "rb") as f:
            before = f.read()
        self.assertEqual(self.run_alerts(dry=True), [])
        with open(power_alerts.STATE, "rb") as f:
            self.assertEqual(f.read(), before)

        self.seed()
        with open(power_alerts.STATE, "rb") as f:
            before = f.read()
        self.bms["soc_pct"] = "100"
        self.assertEqual(self.run_alerts(dry=True), ["Battery Full (100%)"])
        self.assertTrue(self.sent[0]["dry"])
        with open(power_alerts.STATE, "rb") as f:
            self.assertEqual(f.read(), before)

    def test_existing_shore_alerts_still_work_with_simultaneous_bms_alerts(self):
        self.seed()
        self.garmin["shore_connected"] = "1"
        self.bms.update(soc_pct="100", charge_disabled="1", status_flags="High Voltage State")
        self.assertCountEqual(self.run_alerts(), [
            "Shore Power Online", "BMS Charging Disabled",
            "BMS Alarm Active", "Battery Full (100%)",
        ])
        self.assertEqual(self.run_alerts(), [])

    def test_failed_delivery_returns_error(self):
        self.seed()
        self.bms.update(soc_pct="100", charge_disabled="1")
        self.write_csv("bms", self.bms)
        self.write_csv("cerbo", self.cerbo)
        with mock.patch.object(power_alerts, "send_ntfy", return_value=False):
            with contextlib.redirect_stdout(io.StringIO()):
                self.assertEqual(power_alerts.evaluate({"url": "https://example.invalid"}), 1)


if __name__ == "__main__":
    unittest.main()
