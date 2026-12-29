"""Unit tests for csv_durable: fsync'd appends and power-loss tail repair."""
import csv
import os
import sys
import tempfile
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

import csv_durable  # noqa: E402
import dashboard_data  # noqa: E402
import rover_api  # noqa: E402
from zoneinfo import ZoneInfo  # noqa: E402

HEADER = ["timestamp_et", "battery_v", "pv_w"]
H = "timestamp_et,battery_v,pv_w\r\n"
R1 = "2026-12-29 05:00:00,52.9,0\r\n"
R2 = "2026-12-29 05:01:00,52.9,0\r\n"
R3 = "2026-12-29 05:02:00,52.8,0\r\n"


class RepairTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.path = os.path.join(self.tmp.name, "rover-1min.csv")

    def tearDown(self):
        self.tmp.cleanup()

    def write(self, data: bytes):
        with open(self.path, "wb") as f:
            f.write(data)

    def read(self) -> bytes:
        with open(self.path, "rb") as f:
            return f.read()

    def test_clean_file_untouched(self):
        data = (H + R1 + R2).encode()
        self.write(data)
        before = os.stat(self.path).st_mtime_ns
        self.assertIsNone(csv_durable.repair_csv(self.path))
        self.assertEqual(self.read(), data)
        self.assertEqual(os.stat(self.path).st_mtime_ns, before)

    def test_nul_tail(self):
        good = (H + R1 + R2).encode()
        self.write(good + b"\x00" * 307)
        notes = []
        desc = csv_durable.repair_csv(self.path, notes.append)
        self.assertIsNotNone(desc)
        self.assertIn("307 NUL", desc)
        self.assertEqual(len(notes), 1)
        self.assertEqual(self.read(), good)

    def test_nul_embedded_in_tail(self):
        good = (H + R1 + R2).encode()
        self.write((H + R1).encode() + b"\x00\x00" + R2.encode())
        self.assertIsNotNone(csv_durable.repair_csv(self.path))
        self.assertEqual(self.read(), good)

    def test_partial_final_line_no_newline(self):
        good = (H + R1 + R2).encode()
        self.write(good + b"2026-12-29 05:02:00,52.8")
        desc = csv_durable.repair_csv(self.path)
        self.assertIn("partial", desc)
        self.assertEqual(self.read(), good)

    def test_partial_line_ending_with_cr(self):
        good = (H + R1).encode()
        self.write(good + b"2026-12-29 05:01:00,52.9,0\r")
        self.assertIsNotNone(csv_durable.repair_csv(self.path))
        self.assertEqual(self.read(), good)

    def test_wrong_field_count(self):
        good = (H + R1 + R2).encode()
        self.write(good + b"2026-12-29 05:02:00,52.8\r\n")
        desc = csv_durable.repair_csv(self.path)
        self.assertIn("corrupt", desc)
        self.assertEqual(self.read(), good)

    def test_unparseable_timestamp(self):
        good = (H + R1).encode()
        self.write(good + b"garbage!!,52.8,0\r\n")
        self.assertIsNotNone(csv_durable.repair_csv(self.path))
        self.assertEqual(self.read(), good)

    def test_nul_then_partial(self):
        good = (H + R1).encode()
        self.write(good + R2.encode()[:10] + b"\x00" * 20)
        self.assertIsNotNone(csv_durable.repair_csv(self.path))
        self.assertEqual(self.read(), good)

    def test_header_only_kept(self):
        data = H.encode()
        self.write(data)
        self.assertIsNone(csv_durable.repair_csv(self.path))
        self.assertEqual(self.read(), data)

    def test_missing_file_ok(self):
        self.assertIsNone(csv_durable.repair_csv(self.path))

    def test_large_file_only_tail_inspected(self):
        rows = "".join(f"2026-12-29 05:00:00,52.9,{i}\r\n" for i in range(20000))
        good = (H + rows).encode()
        self.assertGreater(len(good), csv_durable.TAIL_BYTES * 2)
        self.write(good + b"\x00" * 100)
        self.assertIsNotNone(csv_durable.repair_csv(self.path))
        self.assertEqual(self.read(), good)

    def test_quoted_fields_with_commas_kept(self):
        data = b'timestamp_et,flags,raw\r\n2026-12-29 05:00:00,"a, b","x,y"\r\n'
        self.write(data)
        self.assertIsNone(csv_durable.repair_csv(self.path))
        self.assertEqual(self.read(), data)


class AppendTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.path = os.path.join(self.tmp.name, "x-1min.csv")

    def tearDown(self):
        self.tmp.cleanup()

    def test_new_file_gets_header_then_appends(self):
        self.assertTrue(csv_durable.append_rows(self.path, [["2026-12-29 05:00:00", "52.9", "0"]], HEADER))
        self.assertFalse(csv_durable.append_rows(self.path, [["2026-12-29 05:01:00", "52.9", "0"]], HEADER))
        with open(self.path, newline="") as f:
            rows = list(csv.reader(f))
        self.assertEqual(rows[0], HEADER)
        self.assertEqual(len(rows), 3)

    def test_append_repairs_damaged_tail_first(self):
        with open(self.path, "wb") as f:
            f.write((H + R1).encode() + b"\x00" * 307)
        notes = []
        csv_durable.append_rows(self.path, [["2026-12-29 05:01:00", "52.9", "0"]], HEADER, notes.append)
        with open(self.path, "rb") as f:
            data = f.read()
        self.assertNotIn(b"\x00", data)
        self.assertEqual(data, (H + R1 + R2).encode())
        self.assertEqual(len(notes), 1)

    def test_fsync_called(self):
        calls = []
        real = os.fsync
        os.fsync = lambda fd: (calls.append(fd), real(fd))[1]
        try:
            csv_durable.append_rows(self.path, [["2026-12-29 05:00:00", "52.9", "0"]], HEADER)
        finally:
            os.fsync = real
        self.assertGreaterEqual(len(calls), 2)  # file + directory for a new file


class ReaderToleranceTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()

    def tearDown(self):
        self.tmp.cleanup()

    def test_dashboard_and_api_read_nul_damaged_file(self):
        p = os.path.join(self.tmp.name, "rover-1min.csv")
        hdr = ",".join(rover_api.rover_logger.HEADER) if hasattr(rover_api, "rover_logger") else None
        import rover_logger
        hdr = ",".join(rover_logger.HEADER)
        n = len(rover_logger.HEADER)
        def row(ts):
            return ts + "," + ",".join(["1"] * (n - 1)) + "\r\n"
        with open(p, "wb") as f:
            f.write((hdr + "\r\n" + row("2026-12-29 05:00:00") + row("2026-12-29 05:01:00")).encode()
                    + b"\x00" * 307)
        recs, header, off = dashboard_data._read_records(p, 0, None)
        self.assertEqual(len(recs), 2)
        old = rover_api.CSV_PATH
        rover_api.CSV_PATH = p
        try:
            rows = rover_api.read_all_rows()
            raw = rover_api.read_raw("rover", 10)
        finally:
            rover_api.CSV_PATH = old
        self.assertEqual(len(rows), 2)
        self.assertTrue(raw["ok"])
        self.assertEqual(len(raw["rows"]), 2)


if __name__ == "__main__":
    unittest.main()
