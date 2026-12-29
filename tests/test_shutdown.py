import re
"""Tests for the graceful-shutdown endpoint and Shutdown dashboard markers (stdlib only).

The real power-off is always mocked: spawn_shutdown / subprocess are replaced, so no
test can power off the machine running it.
"""
import http.client
import json
import os
import shutil
import sys
import tempfile
import threading
import unittest
from datetime import datetime
from unittest import mock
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


class ShutdownEndpointTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.d = tempfile.mkdtemp()
        cls.saved = rover_api.RESTARTS_CSV_PATH
        rover_api.RESTARTS_CSV_PATH = os.path.join(cls.d, "logger-restarts.csv")
        w(rover_api.RESTARTS_CSV_PATH, "timestamp_et,reason,boot_id,uptime_s,source\n")
        cls.srv = rover_api.RoverHTTPServer(("127.0.0.1", 0), rover_api.RoverHandler)
        cls.port = cls.srv.server_address[1]
        threading.Thread(target=cls.srv.serve_forever, daemon=True).start()

    @classmethod
    def tearDownClass(cls):
        cls.srv.shutdown()
        cls.srv.server_close()
        rover_api.RESTARTS_CSV_PATH = cls.saved
        shutil.rmtree(cls.d)

    def setUp(self):
        rover_api._shutdown_pending = False
        w(rover_api.RESTARTS_CSV_PATH, "timestamp_et,reason,boot_id,uptime_s,source\n")
        self.env = mock.patch.dict(os.environ, {"SHUTDOWN_DRY_RUN": "1", "DRY_RUN": ""})
        self.env.start()
        self.spawn = mock.patch.object(rover_api, "spawn_shutdown")
        self.spawn_mock = self.spawn.start()
        # Hard guard: the real power-off commands must never run in tests.
        self.run = mock.patch.object(rover_api.subprocess, "run",
                                     side_effect=AssertionError("subprocess.run must not run in tests"))
        self.run.start()

    def tearDown(self):
        self.run.stop()
        self.spawn.stop()
        self.env.stop()
        rover_api._shutdown_pending = False

    def req(self, method, path, body=None):
        c = http.client.HTTPConnection("127.0.0.1", self.port, timeout=5)
        data = None if body is None else (body if isinstance(body, bytes) else json.dumps(body).encode())
        headers = {"Content-Type": "application/json"} if data is not None else {}
        c.request(method, path, body=data, headers=headers)
        r = c.getresponse()
        raw = r.read()
        c.close()
        return r.status, json.loads(raw) if raw else {}

    def rows(self):
        return restart_log.read_rows(rover_api.RESTARTS_CSV_PATH)

    def test_post_with_confirm_records_marker_and_schedules(self):
        st, j = self.req("POST", "/system/shutdown", {"confirm": "shutdown"})
        self.assertEqual(st, 202)
        self.assertTrue(j["ok"])
        self.assertEqual(j["status"], "shutting_down")
        self.assertTrue(j["dry_run"])
        rows = self.rows()
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["reason"], "graceful_shutdown")
        self.assertEqual(rows[0]["source"], "rv_remote")
        self.spawn_mock.assert_called_once_with(True)

    def test_get_is_rejected(self):
        st, j = self.req("GET", "/system/shutdown")
        self.assertEqual(st, 405)
        self.assertFalse(j["ok"])
        self.assertEqual(self.rows(), [])
        self.spawn_mock.assert_not_called()

    def test_missing_or_wrong_confirm_rejected(self):
        for body in (None, b"", {}, {"confirm": "yes"}, {"confirm": True}, [1], b"not json",
                     {"shutdown": "shutdown"}):
            st, j = self.req("POST", "/system/shutdown", body)
            self.assertEqual(st, 400, body)
            self.assertFalse(j["ok"])
        self.assertEqual(self.rows(), [])
        self.spawn_mock.assert_not_called()

    def test_post_other_paths_still_405(self):
        st, _ = self.req("POST", "/rover/latest", {"confirm": "shutdown"})
        self.assertEqual(st, 405)
        self.spawn_mock.assert_not_called()

    def test_repeat_request_does_not_schedule_twice(self):
        self.assertEqual(self.req("POST", "/system/shutdown", {"confirm": "shutdown"})[0], 202)
        st, j = self.req("POST", "/system/shutdown", {"confirm": "shutdown"})
        self.assertEqual(st, 202)
        self.assertTrue(j.get("already_pending"))
        self.assertEqual(len(self.rows()), 1)
        self.assertEqual(self.spawn_mock.call_count, 1)

    def test_not_permitted_without_sudoers_and_not_dry_run(self):
        with mock.patch.dict(os.environ, {"SHUTDOWN_DRY_RUN": "", "DRY_RUN": ""}), \
                mock.patch.object(rover_api, "shutdown_permitted", return_value=False):
            st, j = self.req("POST", "/system/shutdown", {"confirm": "shutdown"})
        self.assertEqual(st, 503)
        self.assertFalse(j["ok"])
        self.assertEqual(self.rows(), [])
        self.spawn_mock.assert_not_called()

    def test_status(self):
        st, j = self.req("GET", "/system/status")
        self.assertEqual(st, 200)
        self.assertTrue(j["ok"])
        self.assertIn("uptime_s", j)
        self.assertFalse(j["shutdown_pending"])
        self.assertTrue(j["shutdown_available"])  # dry run


class ShutdownWorkerTests(unittest.TestCase):
    def test_dry_run_never_calls_sudo(self):
        calls = []
        with mock.patch.object(rover_api.subprocess, "run", side_effect=lambda *a, **k: calls.append(a[0])):
            self.assertTrue(rover_api.run_shutdown(True, delay_s=0, log=lambda m: None))
        self.assertEqual(calls, [["sync"]])

    def test_real_run_uses_sudo_shutdown(self):
        calls = []

        class R:
            returncode = 0
            stderr = ""

        def fake(cmd, *a, **k):
            calls.append(list(cmd))
            return R()

        with mock.patch.object(rover_api.subprocess, "run", side_effect=fake):
            self.assertTrue(rover_api.run_shutdown(False, delay_s=0, log=lambda m: None))
        self.assertEqual(calls, [["sync"], ["sudo", "-n", "/usr/sbin/shutdown", "-h", "now"]])

    def test_spawn_is_detached_worker(self):
        with mock.patch.object(rover_api.subprocess, "Popen") as p:
            rover_api.spawn_shutdown(True)
        args, kw = p.call_args
        self.assertEqual(args[0][2:], ["--shutdown-worker", "1", "2"])
        self.assertTrue(kw["start_new_session"])

    def test_dry_run_env(self):
        with mock.patch.dict(os.environ, {"SHUTDOWN_DRY_RUN": "", "DRY_RUN": "1"}):
            self.assertTrue(rover_api.shutdown_dry_run())
        with mock.patch.dict(os.environ, {"SHUTDOWN_DRY_RUN": "", "DRY_RUN": ""}):
            self.assertFalse(rover_api.shutdown_dry_run())


class ShutdownMarkerTests(unittest.TestCase):
    def test_record_and_dashboard(self):
        d = tempfile.mkdtemp()
        try:
            rp = os.path.join(d, "logger-restarts.csv")
            now = datetime.now(TZ).replace(microsecond=0)
            ts = now.strftime("%Y-%m-%d %H:%M:%S")
            w(rp, "timestamp_et,reason,boot_id,uptime_s,source\n" f"{ts},pi_reboot,,,startup\n")
            row = restart_log.record_graceful_shutdown(rp, TZ, now=now.timestamp())
            self.assertEqual(row["reason"], "graceful_shutdown")
            rover = os.path.join(d, "rover-1min.csv")
            w(rover, "timestamp_et,pv_v,pv_w,battery_v,charge_a,state_code,state_name\n"
                     f"{ts},14.1,0,52.5,0,0,Not Charging\n")
            out = dashboard_data.build({"rover": rover, "bms": os.path.join(d, "none"),
                                        "garmin": os.path.join(d, "none"), "restarts": rp}, "48", TZ)
            reasons = [r["reason"] for r in out["restarts"]]
            self.assertEqual(reasons, ["pi_reboot", "graceful_shutdown"])
            texts = {e["kind"]: e["text"] for e in out["events"]
                     if e["kind"] in ("logger_restart", "logger_shutdown")}
            self.assertEqual(texts["logger_shutdown"], "Pi shut down (planned)")
            self.assertEqual(texts["logger_restart"], "Logger restarted (Pi reboot)")
        finally:
            shutil.rmtree(d)

    def test_dashboard_html_draws_shutdown_marker(self):
        with open(os.path.join(ROOT, "dashboard.html"), encoding="utf-8") as f:
            html = f.read()
        self.assertIn("graceful_shutdown", html)
        self.assertIn("'Shutdown'", html)
        self.assertIn("logger_shutdown:SD", html)


class DashboardHiddenApiRestartTests(unittest.TestCase):
    def test_dashboard_hides_api_restarts_only(self):
        with open(os.path.join(ROOT, "dashboard.html"), encoding="utf-8") as f:
            html = f.read()
        self.assertIn("D.restarts.filter(function(e){return e.reason!=='api_restart'})", html)
        self.assertIn("!(e.kind==='logger_restart'&&e.text==='Logger API restarted')", html)
        self.assertNotIn("'API restart'", html)
        self.assertIn("'Pi reboot'", html)
        self.assertIn('<i class="vm"></i>Pi reboot', html)
        self.assertIn("var RS='#c026d3',SD='#475569';", html)


class DashboardPiMarkersEverywhereTests(unittest.TestCase):
    def html(self):
        with open(os.path.join(ROOT, "dashboard.html"), encoding="utf-8") as f:
            return f.read()

    def test_every_chart_draws_pi_markers(self):
        html = self.html()
        calls = re.findall(r"draw\(cv,panels,\{[^}]*\}\)", html)
        self.assertEqual(len(calls), 8)  # solar, batt, shore, quad, alt, cerbo, climate (+ climate redraw)
        for call in calls:
            self.assertIn("piMarks:true", call)
        self.assertIn("if(p.restartMarks||opt.piMarks)", html)
        # Labels only on the top panel of each chart, so small lower panels stay readable.
        self.assertIn("if(pi!==0)return;", html)

    def test_api_restart_markers_stay_hidden(self):
        self.assertIn("e.reason!=='api_restart'", self.html())


class DashboardClimateHeaderRemovedTests(unittest.TestCase):
    def test_climate_card_has_no_summary_strips_or_subtitle(self):
        with open(os.path.join(ROOT, "dashboard.html"), encoding="utf-8") as f:
            html = f.read()
        for gone in ("climinfo", "strips:strips", "Inside temperature & setpoint", "Strips show"):
            self.assertNotIn(gone, html)
        self.assertIn("<h3>Climate</h3>", html)
        self.assertIn("climateMarks:true", html)
        self.assertIn("Dashed markers show when a climate accessory changes state.", html)


if __name__ == "__main__":
    unittest.main()
