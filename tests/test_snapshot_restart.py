"""Tests for the offline snapshot export and logger/Pi restart records (stdlib only)."""
import json
import os
import re
import shutil
import sys
import tempfile
import threading
import unittest
import urllib.request
from datetime import datetime
from zoneinfo import ZoneInfo

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

import dashboard_data  # noqa: E402
import restart_log  # noqa: E402
import rover_api  # noqa: E402

TZ = ZoneInfo("America/New_York")


def w(path, text):
    with open(path, "w", encoding="utf-8") as f:
        f.write(text)


class RestartSeedTests(unittest.TestCase):
    def setUp(self):
        self.d = tempfile.mkdtemp()
        self.path = os.path.join(self.d, "logger-restarts.csv")
        # api.log: normal starts, then a boot whose start line carries the unsynced Dec 10 clock.
        w(os.path.join(self.d, "api.log"), "\n".join([
            "[2026-12-19 07:23:45] rover_api listening on http://0.0.0.0:8582 (csv=x)",
            "[2026-12-20 15:58:40] rover_api listening on http://0.0.0.0:8582 (csv=x)",
            "[2026-12-22 17:09:17] 127.0.0.1 \"GET /rover/latest HTTP/1.1\" 200 -",
            "[2026-12-10 22:08:38] rover_api listening on http://0.0.0.0:8582 (csv=x)",
            "[2026-12-23 14:30:52] 127.0.0.1 \"GET /rover/latest HTTP/1.1\" 200 -",
            "[2026-12-23 14:48:00] rover_api listening on http://0.0.0.0:8582 (csv=x)",
        ]) + "\n")
        rows = ["timestamp_et,battery_v"]
        for hhmm in ["17:40:10", "17:42:10", "17:44:12"]:
            rows.append(f"2026-12-22 {hhmm},53.1")
        for hhmm in ["14:19:06", "14:20:06"]:
            rows.append(f"2026-12-23 {hhmm},53.1")
        w(os.path.join(self.d, "rover-1min.csv"), "\n".join(rows) + "\n")

    def tearDown(self):
        shutil.rmtree(self.d)

    def seed(self, boot):
        return restart_log.seed_history(self.path, TZ, os.path.join(self.d, "api.log"),
                                        [os.path.join(self.d, "rover-1min.csv")], boot, "boot-x")

    def test_seed_recovers_api_starts_and_boot_gap(self):
        rows = self.seed(None)
        got = [(r["timestamp_et"], r["reason"], r["source"]) for r in rows]
        self.assertEqual(got, [
            ("2026-12-19 07:23:45", "api_restart", "seed_api_log"),
            ("2026-12-20 15:58:40", "api_restart", "seed_api_log"),
            ("2026-12-23 14:19:06", "pi_reboot", "seed_gap"),
            ("2026-12-23 14:48:00", "api_restart", "seed_api_log"),
        ])

    def test_seed_adds_current_boot_and_runs_once(self):
        boot = int(datetime(2026, 12, 25, 12, 44, 36, tzinfo=TZ).timestamp())
        rows = self.seed(boot)
        self.assertEqual(rows[-1]["timestamp_et"], "2026-12-25 12:44:36")
        self.assertEqual(rows[-1]["source"], "seed_boot")
        self.assertEqual(rows[-1]["boot_id"], "boot-x")
        self.assertEqual(self.seed(boot), [])  # file exists: untouched

    def test_gap_estimate_matching_current_boot_is_dropped(self):
        boot = int(datetime(2026, 12, 23, 14, 15, 0, tzinfo=TZ).timestamp())
        rows = self.seed(boot)
        self.assertFalse([r for r in rows if r["source"] == "seed_gap"])


class RestartRecordTests(unittest.TestCase):
    def setUp(self):
        self.d = tempfile.mkdtemp()
        self.path = os.path.join(self.d, "logger-restarts.csv")
        w(self.path, ",".join(restart_log.HEADER) + "\n")

    def tearDown(self):
        shutil.rmtree(self.d)

    def test_boot_start_recorded_at_boot_time_once_per_boot(self):
        boot = int(datetime(2026, 12, 25, 12, 44, 36, tzinfo=TZ).timestamp())
        row = restart_log.record_start(self.path, TZ, boot + 13, 13.0, "b1", boot)
        self.assertEqual((row["timestamp_et"], row["reason"]), ("2026-12-25 12:44:36", "pi_reboot"))
        self.assertIsNone(restart_log.record_start(self.path, TZ, boot + 200, 200.0, "b1", boot))
        self.assertEqual(len(restart_log.read_rows(self.path)), 1)

    def test_later_start_is_api_restart(self):
        t = int(datetime(2026, 12, 25, 15, 45, 0, tzinfo=TZ).timestamp())
        row = restart_log.record_start(self.path, TZ, t, 10800.0, "b1", t - 10800)
        self.assertEqual((row["timestamp_et"], row["reason"]), ("2026-12-25 15:45:00", "api_restart"))
        self.assertIsNone(restart_log.record_start(self.path, TZ, t + 5, 10805.0, "b1", t - 10800))

    def test_clock_check_uses_newest_csv_when_ntp_unknown(self):
        csvp = os.path.join(self.d, "rover-1min.csv")
        w(csvp, "timestamp_et,battery_v\n2026-12-25 15:30:00,53.1\n")
        orig = restart_log.ntp_synchronized
        restart_log.ntp_synchronized = lambda: None
        try:
            synced = datetime(2026, 12, 25, 15, 31, tzinfo=TZ).timestamp()
            unsynced = datetime(2026, 12, 10, 22, 8, tzinfo=TZ).timestamp()
            self.assertTrue(restart_log.clock_ok([csvp], TZ, synced))
            self.assertFalse(restart_log.clock_ok([csvp], TZ, unsynced))
            restart_log.ntp_synchronized = lambda: True
            self.assertTrue(restart_log.clock_ok([csvp], TZ, unsynced))
        finally:
            restart_log.ntp_synchronized = orig


class DashboardRestartEventTests(unittest.TestCase):
    def test_restarts_in_events_and_array(self):
        d = tempfile.mkdtemp()
        try:
            now = datetime.now(TZ).replace(microsecond=0)
            ts = now.strftime("%Y-%m-%d %H:%M:%S")
            rover = os.path.join(d, "rover-1min.csv")
            w(rover, "timestamp_et,pv_v,pv_w,battery_v,charge_a,state_code,state_name\n"
                     f"{ts},14.1,0,52.5,0,0,Not Charging\n")
            rp = os.path.join(d, "logger-restarts.csv")
            w(rp, "timestamp_et,reason,boot_id,uptime_s,source\n"
                  f"{ts},pi_reboot,,,seed_gap\n"
                  "2020-01-01 00:00:00,api_restart,,,seed_api_log\n"
                  "garbage,pi_reboot,,,\n")
            out = dashboard_data.build({"rover": rover, "bms": os.path.join(d, "none"),
                                        "garmin": os.path.join(d, "none"), "restarts": rp}, "48", TZ)
            self.assertEqual(len(out["restarts"]), 1)
            self.assertTrue(out["restarts"][0]["approx"])
            ev = [e for e in out["events"] if e["kind"] == "logger_restart"]
            self.assertEqual([e["text"] for e in ev], ["Logger restarted (Pi reboot, approx.)"])
            self.assertNotIn("ts", ev[0])
        finally:
            shutil.rmtree(d)


class SnapshotEndpointTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.d = tempfile.mkdtemp()
        cls.saved = {k: getattr(rover_api, k) for k in
                     ("CSV_PATH", "BMS_CSV_PATH", "GARMIN_CSV_PATH", "ZEUS_CSV_PATH", "RESTARTS_CSV_PATH")}
        ts = datetime.now(TZ).strftime("%Y-%m-%d %H:%M:%S")
        rover_api.CSV_PATH = os.path.join(cls.d, "rover-1min.csv")
        w(rover_api.CSV_PATH, "timestamp_et,pv_v,pv_w,battery_v,charge_a,state_code,state_name,note\n"
                              f"{ts},14.1,0,52.5,0,0,</script><script>alert(1)</script>,x\n")
        rover_api.BMS_CSV_PATH = os.path.join(cls.d, "missing-bms.csv")
        rover_api.GARMIN_CSV_PATH = os.path.join(cls.d, "missing-garmin.csv")
        rover_api.ZEUS_CSV_PATH = os.path.join(cls.d, "missing-zeus.csv")
        rover_api.RESTARTS_CSV_PATH = os.path.join(cls.d, "logger-restarts.csv")
        w(rover_api.RESTARTS_CSV_PATH, f"timestamp_et,reason,boot_id,uptime_s,source\n{ts},api_restart,,,startup\n")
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

    def get(self, path, gzip=False):
        req = urllib.request.Request(f"http://127.0.0.1:{self.port}{path}")
        if gzip:
            req.add_header("Accept-Encoding", "gzip")
        with urllib.request.urlopen(req) as r:
            return r.status, dict(r.headers), r.read()

    def test_snapshot_download_headers(self):
        st, h, body = self.get("/snapshot.html?hours=168")
        self.assertEqual(st, 200)
        self.assertIn("text/html", h["Content-Type"])
        self.assertRegex(h["Content-Disposition"],
                         r'^attachment; filename="rv-power-snapshot-\d{4}-\d\d-\d\d-\d{4}-ET\.html"$')
        st, h, gz = self.get("/snapshot.html?hours=168", gzip=True)
        self.assertEqual(h.get("Content-Encoding"), "gzip")
        self.assertLess(len(gz), len(body))

    def test_snapshot_payload_and_safe_escaping(self):
        _, _, body = self.get("/snapshot.html?hours=24")
        html = body.decode("utf-8")
        m = re.search(r"<script>window\.__SNAPSHOT__=(.*?);</script>", html, re.S)
        self.assertIsNotNone(m)
        self.assertNotIn("<", m.group(1))
        snap = json.loads(m.group(1))
        self.assertEqual(snap["hours"], 24)
        self.assertEqual(snap["dashboard"]["hours"], 24)
        self.assertEqual(snap["raw"]["rover"]["rows"][0][6], "</script><script>alert(1)</script>")
        self.assertEqual(set(snap["raw"]), {"rover", "bms", "garmin", "zeus", "cerbo", "climate"})
        self.assertIn("captured_iso", snap)
        # Only the injected data script plus the dashboard script.
        self.assertEqual(html.count("</script>"), 2)
        self.assertIn("window.__SNAPSHOT__", html)
        self.assertEqual([e["text"] for e in snap["dashboard"]["events"] if e["kind"] == "logger_restart"],
                         ["Logger API restarted"])

    def test_dashboard_has_snapshot_button_and_offline_mode(self):
        _, _, body = self.get("/")
        html = body.decode("utf-8")
        self.assertIn('id="snap"', html)
        self.assertIn("Save Snapshot", html)
        self.assertIn("var SNAP=window.__SNAPSHOT__||null;", html)
        self.assertNotIn("window.__SNAPSHOT__=", html)
        self.assertNotIn("https://", html.split("<script>")[0].replace("http://www.w3.org", ""))


if __name__ == "__main__":
    unittest.main()
