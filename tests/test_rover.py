"""Unit tests for the read-only Rover Boost logger and HTTP API (stdlib only)."""
import importlib
import json
import os
import subprocess
import sys
import tempfile
import threading
import unittest
import urllib.error
import urllib.request
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

import rover_logger  # noqa: E402
import rover_api  # noqa: E402

TZ = ZoneInfo("America/New_York")
HEADER = ",".join(rover_logger.HEADER)


def make_csv(path, rows):
    with open(path, "w", newline="") as f:
        f.write(HEADER + "\n")
        for r in rows:
            f.write(r + "\n")


def row(ts, pv_w=0, batt=53.1):
    return f"{ts},{batt},100,0.00,14.0,0.00,{pv_w},2,MPPT,11,25,53.0,53.1,0.00,0,0,0,00000000,3.10"


class CrcTests(unittest.TestCase):
    def test_known_check_value(self):
        # CRC-16/MODBUS check value for ASCII "123456789"
        self.assertEqual(rover_logger.crc16(b"123456789"), 0x4B37)

    def test_request_frames_are_read_only_and_crc_valid(self):
        for start, n in sorted(rover_logger.BLOCKS):
            frame = rover_logger.req(start, n)
            self.assertEqual(frame[1], 0x03)
            body, crc = frame[:-2], frame[-2] | (frame[-1] << 8)
            self.assertEqual(rover_logger.crc16(body), crc)

    def test_non_whitelisted_block_refused(self):
        with self.assertRaises(AssertionError):
            rover_logger.req(0xE004, 1)

    def test_response_decode_roundtrip(self):
        import asyncio
        regs = list(range(100, 118))
        payload = bytes([0xFF, 0x03, 36]) + b"".join(r.to_bytes(2, "big") for r in regs)
        c = rover_logger.crc16(payload)
        frame = payload + bytes([c & 0xFF, c >> 8])

        class FakeClient:
            async def write_gatt_char(self, uuid, data, response=False):
                self.data = data
                rover_logger.on_notify(None, frame[:10])
                rover_logger.on_notify(None, frame[10:])

        out = asyncio.run(rover_logger.read_regs(FakeClient(), 0x0100, 18))
        self.assertEqual(out, regs)

    def test_bad_crc_rejected(self):
        import asyncio
        payload = bytes([0xFF, 0x03, 36]) + bytes(36)
        frame = payload + b"\x00\x00"

        class FakeClient:
            async def write_gatt_char(self, uuid, data, response=False):
                rover_logger.on_notify(None, frame)

        with self.assertRaises(RuntimeError):
            asyncio.run(rover_logger.read_regs(FakeClient(), 0x0100, 18))


class RegisterParsingTests(unittest.TestCase):
    def setUp(self):
        self.b1 = [0] * 18
        self.b2 = [0] * 18
        b1 = self.b1
        b1[0x0100 - 0x0100] = 87       # SOC %
        b1[0x0101 - 0x0100] = 531      # battery 53.1 V
        b1[0x0102 - 0x0100] = 123      # 1.23 A
        b1[0x0103 - 0x0100] = (0x85 << 8) | 25   # controller -5 C, battery 25 C
        b1[0x0107 - 0x0100] = 146      # PV 14.6 V
        b1[0x0108 - 0x0100] = 50       # PV 0.50 A
        b1[0x0109 - 0x0100] = 7        # PV 7 W
        b1[0x010B - 0x0100] = 530
        b1[0x010C - 0x0100] = 541
        b1[0x010D - 0x0100] = 18
        b1[0x010F - 0x0100] = 9
        b1[0x0111 - 0x0100] = 3
        self.b2[0x0113 - 0x0112] = 4
        self.b2[0x0120 - 0x0112] = 2   # MPPT

    def test_row_from_registers(self):
        r = dict(zip(rover_logger.HEADER,
                     rover_logger.row_from(self.b1, self.b2, "2026-12-19 07:31:07", 3.25)))
        self.assertEqual(r["battery_v"], "53.1")
        self.assertEqual(r["rover_soc_pct"], 87)
        self.assertEqual(r["charge_a"], "1.23")
        self.assertEqual(r["pv_v"], "14.6")
        self.assertEqual(r["pv_a"], "0.50")
        self.assertEqual(r["pv_w"], 7)
        self.assertEqual(r["state_code"], 2)
        self.assertEqual(r["state_name"], "MPPT")
        self.assertEqual(r["controller_temp_c"], -5)
        self.assertEqual(r["battery_temp_c"], 25)
        self.assertEqual(r["today_min_v"], "53.0")
        self.assertEqual(r["today_max_v"], "54.1")
        self.assertEqual(r["today_max_a"], "0.18")
        self.assertEqual(r["today_max_w"], 9)
        self.assertEqual(r["today_ah"], 3)
        self.assertEqual(r["today_wh"], 4)
        self.assertEqual(r["faults_hex"], "00000000")
        self.assertEqual(r["connect_s"], "3.25")

    def test_fault_bytes(self):
        self.b2[0x0121 - 0x0112] = 0x0001
        self.b2[0x0122 - 0x0112] = 0x0203
        r = rover_logger.row_from(self.b1, self.b2, "x", 1.0)
        self.assertEqual(r[-2], "00010203")


class TempSignTests(unittest.TestCase):
    def test_sign_bit(self):
        self.assertEqual(rover_logger.signed_temp(0x00), 0)
        self.assertEqual(rover_logger.signed_temp(25), 25)
        self.assertEqual(rover_logger.signed_temp(0x7F), 127)
        self.assertEqual(rover_logger.signed_temp(0x80), 0)
        self.assertEqual(rover_logger.signed_temp(0x80 | 5), -5)
        self.assertEqual(rover_logger.signed_temp(0x80 | 40), -40)


class ConfigTests(unittest.TestCase):
    KEYS = ["ROVER_BT2_MAC", "ROVER_TZ", "ROVER_DATA_DIR", "ROVER_CSV_PATH",
            "ROVER_API_HOST", "ROVER_API_PORT", "ROVER_TEST_QUOTED"]

    def setUp(self):
        self.saved = {k: os.environ.pop(k) for k in self.KEYS if k in os.environ}
        self.tmp = tempfile.TemporaryDirectory()

    def tearDown(self):
        for k in self.KEYS:
            os.environ.pop(k, None)
        os.environ.update(self.saved)
        self.tmp.cleanup()

    def write_cfg(self, text):
        p = os.path.join(self.tmp.name, "config.env")
        with open(p, "w") as f:
            f.write(text)
        return p

    def test_loads_file(self):
        p = self.write_cfg("# comment\n\nexport ROVER_BT2_MAC=AA:BB:CC:DD:EE:FF\n"
                           'ROVER_TEST_QUOTED="hello world"\nROVER_API_PORT = 9000\n')
        rover_logger.load_config_env(p)
        self.assertEqual(os.environ["ROVER_BT2_MAC"], "AA:BB:CC:DD:EE:FF")
        self.assertEqual(os.environ["ROVER_TEST_QUOTED"], "hello world")
        self.assertEqual(os.environ["ROVER_API_PORT"], "9000")

    def test_environment_wins(self):
        os.environ["ROVER_API_PORT"] = "1234"
        rover_logger.load_config_env(self.write_cfg("ROVER_API_PORT=9000\n"))
        self.assertEqual(os.environ["ROVER_API_PORT"], "1234")

    def test_missing_file_ok(self):
        self.assertEqual(rover_logger.load_config_env(os.path.join(self.tmp.name, "nope.env")), {})

    def run_logger(self, env_extra):
        env = {k: v for k, v in os.environ.items() if k not in self.KEYS}
        env.update(env_extra)
        # run from a temp copy so the repo's own config.env (if any) is not read
        import shutil
        d = tempfile.mkdtemp(dir=self.tmp.name)
        shutil.copy(os.path.join(ROOT, "rover_logger.py"), d)
        shutil.copy(os.path.join(ROOT, "csv_durable.py"), d)  # companion module
        return subprocess.run([sys.executable, os.path.join(d, "rover_logger.py")],
                              env=env, capture_output=True, text=True, timeout=30)

    def test_mac_required_clean_error(self):
        r = self.run_logger({})
        self.assertEqual(r.returncode, 2)
        self.assertIn("ROVER_BT2_MAC is not set", r.stderr)
        self.assertNotIn("Traceback", r.stderr)

    def test_mac_from_config_env(self):
        # invalid MAC format should fail validation before any Bluetooth attempt
        import shutil
        d = tempfile.mkdtemp(dir=self.tmp.name)
        shutil.copy(os.path.join(ROOT, "rover_logger.py"), d)
        shutil.copy(os.path.join(ROOT, "csv_durable.py"), d)  # companion module
        with open(os.path.join(d, "config.env"), "w") as f:
            f.write("ROVER_BT2_MAC=not-a-mac\n")
        env = {k: v for k, v in os.environ.items() if k not in self.KEYS}
        r = subprocess.run([sys.executable, os.path.join(d, "rover_logger.py")],
                           env=env, capture_output=True, text=True, timeout=30)
        self.assertEqual(r.returncode, 2)
        self.assertIn("AA:BB:CC:DD:EE:FF", r.stderr)

    def test_defaults(self):
        mod = importlib.reload(rover_logger)
        self.assertEqual(str(mod.TZ), "America/New_York")
        self.assertEqual(mod.CSV_PATH, os.path.join(ROOT, "rover-1min.csv"))
        api = importlib.reload(rover_api)
        self.assertEqual(api.HOST, "0.0.0.0")
        self.assertEqual(api.PORT, 8582)
        self.assertEqual(api.CSV_PATH, os.path.join(ROOT, "rover-1min.csv"))

    def test_overrides(self):
        os.environ["ROVER_DATA_DIR"] = self.tmp.name
        os.environ["ROVER_TZ"] = "UTC"
        os.environ["ROVER_API_PORT"] = "9999"
        os.environ["ROVER_API_HOST"] = "127.0.0.1"
        try:
            mod = importlib.reload(rover_logger)
            # A config.env that pins ROVER_CSV_PATH (as on the Pi) wins over ROVER_DATA_DIR.
            self.assertEqual(mod.CSV_PATH, os.path.abspath(os.environ.get("ROVER_CSV_PATH")
                                                          or os.path.join(self.tmp.name, "rover-1min.csv")))
            self.assertEqual(mod.LOG_PATH, os.path.join(self.tmp.name, "logger.log"))
            self.assertEqual(str(mod.TZ), "UTC")
            api = importlib.reload(rover_api)
            self.assertEqual(api.CSV_PATH, os.path.abspath(os.environ.get("ROVER_CSV_PATH")
                                                          or os.path.join(self.tmp.name, "rover-1min.csv")))
            self.assertEqual(api.PORT, 9999)
            self.assertEqual(api.HOST, "127.0.0.1")
            os.environ["ROVER_CSV_PATH"] = os.path.join(self.tmp.name, "custom.csv")
            api = importlib.reload(rover_api)
            self.assertEqual(api.CSV_PATH, os.path.join(self.tmp.name, "custom.csv"))
        finally:
            for k in self.KEYS:
                os.environ.pop(k, None)
            importlib.reload(rover_logger)
            importlib.reload(rover_api)


class ApiTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.TemporaryDirectory()
        cls.csv = os.path.join(cls.tmp.name, "rover-1min.csv")
        now = datetime.now(TZ).replace(second=0, microsecond=0)
        rows = []
        # 30 h of 1-minute data (1800 rows): older than 24 h should be excluded
        for i in range(1800, 0, -1):
            ts = (now - timedelta(minutes=i)).strftime("%Y-%m-%d %H:%M:%S")
            rows.append(row(ts, pv_w=i % 50))
        rows.append("garbage,line")
        make_csv(cls.csv, rows)
        cls.server = rover_api.RoverHTTPServer(("127.0.0.1", 0), rover_api.RoverHandler)
        cls.port = cls.server.server_address[1]
        cls.thread = threading.Thread(target=cls.server.serve_forever, daemon=True)
        cls.thread.start()

    @classmethod
    def tearDownClass(cls):
        cls.server.shutdown()
        cls.server.server_close()
        cls.tmp.cleanup()

    def setUp(self):
        self.saved_csv = rover_api.CSV_PATH
        rover_api.CSV_PATH = self.csv

    def tearDown(self):
        rover_api.CSV_PATH = self.saved_csv

    def get(self, path):
        url = f"http://127.0.0.1:{self.port}{path}"
        try:
            with urllib.request.urlopen(url, timeout=10) as r:
                return r.status, r.headers.get("Content-Type"), r.read()
        except urllib.error.HTTPError as e:
            return e.code, e.headers.get("Content-Type"), e.read()

    def test_read_csv_skips_bad_rows(self):
        rows = rover_api.read_all_rows()
        self.assertEqual(len(rows), 1800)
        self.assertEqual(rows[-1]["state_name"], "MPPT")
        self.assertEqual(rows[-1]["battery_v"], 53.1)

    def test_health(self):
        status, _, body = self.get("/health")
        self.assertEqual(status, 200)
        self.assertEqual(json.loads(body), {"ok": True})

    def test_latest(self):
        status, ctype, body = self.get("/rover/latest")
        self.assertEqual(status, 200)
        self.assertIn("application/json", ctype)
        d = json.loads(body)
        self.assertTrue(d["ok"])
        last = rover_api.read_all_rows()[-1]
        self.assertEqual(d["timestamp_et"], last["timestamp_et"])
        self.assertEqual(d["battery_v"], 53.1)
        self.assertEqual(d["state_name"], "MPPT")
        self.assertFalse(d["stale"])
        self.assertLess(d["age_seconds"], 300)

    def test_latest_no_data(self):
        rover_api.CSV_PATH = os.path.join(self.tmp.name, "missing.csv")
        status, _, body = self.get("/rover/latest")
        self.assertEqual(status, 503)
        self.assertFalse(json.loads(body)["ok"])

    def test_history_window_and_downsampling(self):
        status, _, body = self.get("/rover/history?hours=24")
        self.assertEqual(status, 200)
        d = json.loads(body)
        self.assertEqual(d["hours"], 24)
        pts = d["points"]
        self.assertEqual(d["count"], len(pts))
        self.assertLessEqual(len(pts), rover_api.MAX_HISTORY_POINTS)
        self.assertGreater(len(pts), 100)
        cutoff = datetime.now(TZ) - timedelta(hours=24)
        stamps = [datetime.fromisoformat(p["t"]) for p in pts]
        self.assertTrue(all(s >= cutoff for s in stamps))
        self.assertEqual(stamps, sorted(stamps))
        self.assertEqual(len(set(stamps)), len(stamps))
        # last point is the newest reading
        self.assertEqual(pts[-1]["t"], rover_api.read_all_rows()[-1]["timestamp_iso"])

    def test_history_small_window_not_downsampled(self):
        status, _, body = self.get("/rover/history?hours=1")
        pts = json.loads(body)["points"]
        self.assertGreaterEqual(len(pts), 59)
        self.assertLessEqual(len(pts), 61)

    def test_downsample_helper(self):
        pts = [{"i": i} for i in range(1000)]
        out = rover_api.downsample(pts, 360)
        self.assertEqual(len(out), 360)
        self.assertEqual(out[0], pts[0])
        self.assertEqual(out[-1], pts[-1])
        self.assertEqual(rover_api.downsample(pts[:10], 360), pts[:10])

    def test_csv_download(self):
        status, ctype, body = self.get("/rover/csv")
        self.assertEqual(status, 200)
        self.assertIn("text/csv", ctype)
        self.assertTrue(body.startswith(HEADER.encode()))

    def test_post_not_allowed(self):
        req = urllib.request.Request(f"http://127.0.0.1:{self.port}/rover/latest", data=b"x", method="POST")
        with self.assertRaises(urllib.error.HTTPError) as cm:
            urllib.request.urlopen(req, timeout=10)
        self.assertEqual(cm.exception.code, 405)

    def test_unknown_path(self):
        status, _, _ = self.get("/nope")
        self.assertEqual(status, 404)


class ReadOnlySourceTests(unittest.TestCase):
    def test_only_modbus_read_function(self):
        with open(os.path.join(ROOT, "rover_logger.py")) as f:
            src = f.read()
        self.assertEqual(rover_logger.FUNC_READ, 0x03)
        for bad in ("0x06", "0x10", "FUNC_WRITE"):
            self.assertNotIn(bad, src)


if __name__ == "__main__":
    unittest.main()
