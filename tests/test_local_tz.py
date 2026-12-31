"""GPS-based local time: zone lookup, fallback, bands, display conversion, alerts."""
import json
import os
import sys
import tempfile
import unittest
from datetime import datetime
from zoneinfo import ZoneInfo

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
sys.path.insert(0, "/tmp/tzpkg")

import local_tz
import dashboard_data
import power_alerts

ET = ZoneInfo("America/New_York")


def write(path, obj):
    with open(path, "w", encoding="utf-8") as f:
        json.dump(obj, f)


class ZoneLookupTests(unittest.TestCase):
    def setUp(self):
        self.td = tempfile.TemporaryDirectory()
        self.dir = self.td.name
        self.latest = os.path.join(self.dir, "mercedes-latest.json")
        self.config = os.path.join(self.dir, "location.local.json")
        self.cache = os.path.join(self.dir, "tz-cache.json")
        self.old = {k: os.environ.get(k) for k in (
            "MERCEDES_LATEST_PATH", "LOCATION_LOCAL_PATH", "TZ_CACHE_PATH", "MERCEDES_CSV_PATH")}
        os.environ["MERCEDES_LATEST_PATH"] = self.latest
        os.environ["LOCATION_LOCAL_PATH"] = self.config
        os.environ["TZ_CACHE_PATH"] = self.cache
        os.environ["MERCEDES_CSV_PATH"] = os.path.join(self.dir, "mercedes-1hr.csv")

    def tearDown(self):
        for k, v in self.old.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v
        self.td.cleanup()

    def test_lookup_non_eastern(self):
        self.assertEqual(local_tz.lookup_zone(41.88, -87.63), "America/Chicago")
        self.assertEqual(local_tz.lookup_zone(39.74, -104.99), "America/Denver")
        self.assertEqual(local_tz.lookup_zone(34.05, -118.24), "America/Los_Angeles")
        self.assertEqual(local_tz.lookup_zone(33.45, -112.07), "America/Phoenix")

    def test_gps_preferred_over_config(self):
        write(self.latest, {"gps": {"lat": 41.88, "lon": -87.63}})
        write(self.config, {"lat": 34.05, "lon": -118.24})
        lat, lon, src = local_tz.resolve_location()
        self.assertEqual(src, "gps")
        self.assertAlmostEqual(lat, 41.88)
        z = local_tz.public_display_zone(datetime(2026, 12, 30, 12, tzinfo=ET))
        self.assertEqual(z["iana"], "America/Chicago")
        self.assertEqual(z["label"], "CST")
        self.assertNotIn("lat", z)
        self.assertNotIn("lon", z)

    def test_fallback_to_local_config(self):
        write(self.latest, {"gps": {"lat": None, "lon": None}})
        write(self.config, {"lat": 39.74, "lon": -104.99})
        lat, lon, src = local_tz.resolve_location()
        self.assertEqual(src, "config")
        z = local_tz.public_display_zone(datetime(2026, 12, 30, 12, tzinfo=ET))
        self.assertEqual(z["iana"], "America/Denver")
        self.assertEqual(z["label"], "MST")

    def test_no_location_degrades_to_eastern(self):
        lat, lon, src = local_tz.resolve_location()
        self.assertIsNone(lat)
        z = local_tz.public_display_zone()
        self.assertEqual(z["iana"], "America/New_York")
        self.assertEqual(z["source"], "default")

    def test_cache_reused_until_meaningful_move(self):
        write(self.latest, {"gps": {"lat": 41.88, "lon": -87.63}})
        local_tz.public_display_zone()
        cached = json.load(open(self.cache))
        self.assertEqual(cached["iana"], "America/Chicago")
        # Small move: keep cached zone even if lookup would differ.
        cached["iana"] = "America/Chicago"
        write(self.cache, cached)
        write(self.latest, {"gps": {"lat": 41.90, "lon": -87.65}})
        name, recomputed = local_tz.cached_zone(41.90, -87.65)
        self.assertEqual(name, "America/Chicago")
        self.assertFalse(recomputed)
        # Large move to Denver.
        name, recomputed = local_tz.cached_zone(39.74, -104.99)
        self.assertEqual(name, "America/Denver")
        self.assertTrue(recomputed)


class BandTests(unittest.TestCase):
    def test_bands_shift_west_of_eastern(self):
        day = datetime(2026, 12, 30, tzinfo=ET)
        t0 = int(day.timestamp())
        t1 = t0 + 86400
        east = dashboard_data.sky_bands(t0, t1, ET, 33.90, -84.05)
        west = dashboard_data.sky_bands(t0, t1, ET, 34.05, -118.24)
        self.assertTrue(east and west)
        self.assertEqual({b[2] for b in east} <= {"night", "twi", "day"}, True)
        east_rise = next(b[0] for b in east if b[2] == "day")
        west_rise = next(b[0] for b in west if b[2] == "day")
        # Los Angeles sunrise is later in absolute time than Georgia.
        self.assertGreater(west_rise - east_rise, 2 * 3600)
        self.assertLess(west_rise - east_rise, 4 * 3600)

    def test_no_location_omits_bands(self):
        t0 = int(datetime(2026, 12, 30, tzinfo=ET).timestamp())
        self.assertEqual(dashboard_data.sky_bands(t0, t0 + 86400, ET), [])

    def test_history_position_used_at_event(self):
        t0 = int(datetime(2026, 12, 30, tzinfo=ET).timestamp())
        t1 = t0 + 86400
        # Morning in Georgia, afternoon already in Los Angeles.
        samples = [
            (t0 + 6 * 3600, 33.90, -84.05),
            (t0 + 15 * 3600, 34.05, -118.24),
        ]
        mixed = dashboard_data.sky_bands(t0, t1, ET, 33.90, -84.05, samples)
        east = dashboard_data.sky_bands(t0, t1, ET, 33.90, -84.05)
        west = dashboard_data.sky_bands(t0, t1, ET, 34.05, -118.24)
        mixed_rise = next(b[0] for b in mixed if b[2] == "day")
        east_rise = next(b[0] for b in east if b[2] == "day")
        mixed_set = next(b[1] for b in mixed if b[2] == "day")
        west_set = next(b[1] for b in west if b[2] == "day")
        self.assertEqual(mixed_rise, east_rise)
        self.assertEqual(mixed_set, west_set)


class DisplayConversionTests(unittest.TestCase):
    def test_alert_stamp_central(self):
        when = datetime(2026, 12, 30, 19, 45, tzinfo=ET)
        text = local_tz.format_alert_stamp(when, {"iana": "America/Chicago", "label": "CST"})
        self.assertEqual(text, "Wed Dec 30, 6:45 PM CST")

    def test_alert_stamp_eastern_matches_previous_clock(self):
        when = datetime(2026, 12, 30, 19, 45, tzinfo=ET)
        text = local_tz.format_alert_stamp(when, {"iana": "America/New_York", "label": "EST"})
        self.assertEqual(text, "Wed Dec 30, 7:45 PM EST")

    def test_power_alert_stamp_uses_local_zone(self):
        snap = power_alerts.Snap.__new__(power_alerts.Snap)
        snap.now = datetime(2026, 12, 30, 19, 45)
        orig = local_tz.display_zone
        local_tz.display_zone = lambda when=None: {"iana": "America/Chicago", "label": "CST", "source": "gps"}
        try:
            self.assertEqual(snap.stamp(), "Wed Dec 30, 6:45 PM CST")
        finally:
            local_tz.display_zone = orig

    def test_dashboard_html_uses_display_zone(self):
        html = open(os.path.join(os.path.dirname(os.path.dirname(__file__)), "dashboard.html"), encoding="utf-8").read()
        self.assertIn("display_tz", html)
        self.assertIn("setDisplayTz", html)
        self.assertIn("DLAB", html)
        self.assertIn("touch: keep the box clear of the fingertip", html)
        self.assertNotIn("cdn", html.lower())


if __name__ == "__main__":
    unittest.main()
