"""Tests for 10-minute weather logging, mixed history, and Climate tab time alignment."""
import contextlib
import csv
import io
import json
import os
import shutil
import stat
import subprocess
import sys
import tempfile
import unittest
from datetime import datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

import dashboard_data
import weather_logger

ET = ZoneInfo("America/New_York")


class TenMinuteWeatherTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.d = Path(self.tmp.name)
        self.now = datetime.now(ET).replace(microsecond=0)
        self.weather = self.d / "weather-1hr.csv"
        self.mb = self.d / "mercedes-latest.json"
        self.latest = self.d / "weather-latest.json"
        self.empty = self.d / "empty.csv"
        self.empty.write_text("timestamp_et\n")
        self.climate = self.d / "climate-1min.csv"
        self.paths = {"rover": str(self.empty), "bms": str(self.empty), "garmin": str(self.empty),
                      "climate": str(self.climate), "weather": str(self.weather)}

    def tearDown(self):
        dashboard_data._cache.clear()
        self.tmp.cleanup()

    def ago(self, minutes):
        return self.now - timedelta(minutes=minutes)

    def stamp(self, minutes):
        return self.ago(minutes).strftime("%Y-%m-%d %H:%M:%S")

    def epoch(self, minutes):
        return int(self.ago(minutes).timestamp())

    def write_mixed(self):
        rows = ["timestamp_et,lat_round,lon_round,outside_temp_f,outside_humidity_pct,cloud_cover_pct,weather_code"]
        self.samples = [(180, 40.0), (120, 39.0), (60, 38.0), (30, 37.0), (20, 36.0), (10, 35.0)]
        for m, v in self.samples:
            rows.append(f"{self.stamp(m)},34.05,-118.24,{v},50,10,1")
        self.weather.write_text("\n".join(rows) + "\n")
        self.climate.write_text(
            "timestamp_et,inside_temp_f\n" +
            "".join(f"{self.stamp(m)},60\n" for m in range(180, 0, -1)))

    def test_records_ten_minute_samples_using_unchanged_old_gps(self):
        original = json.dumps({"gps": {"lat": 34.052235, "lon": -118.243683,
                                      "timestamp_et": self.stamp(8 * 60)}})
        self.mb.write_text(original)
        self.weather.write_text(
            "timestamp_et,lat_round,lon_round,outside_temp_f,outside_humidity_pct,cloud_cover_pct,weather_code\n"
            f"{self.stamp(120)},34.05,-118.24,40.0,50,10,1\n")
        calls = []

        for i, m in enumerate((30, 20, 10)):
            def fetch(lat, lon, m=m, i=i):
                calls.append((lat, lon))
                return weather_logger.parse_open_meteo_response(
                    {"current": {"temperature_2m": 39 - i}}, lat, lon, ts_et=self.stamp(m))
            with contextlib.redirect_stdout(io.StringIO()):
                old_mask = os.umask(0o077)
                try:
                    rc = weather_logger.run_once(str(self.mb), str(self.weather), str(self.latest), fetcher=fetch)
                finally:
                    os.umask(old_mask)
            self.assertEqual(rc, 0)

        self.assertEqual(calls, [(34.052235, -118.243683)] * 3)
        self.assertEqual(self.mb.read_text(), original)
        with self.weather.open(newline="") as f:
            rows = list(csv.DictReader(f))
        self.assertEqual([float(r["outside_temp_f"]) for r in rows], [40.0, 39.0, 38.0, 37.0])
        self.assertEqual(stat.S_IMODE(self.latest.stat().st_mode), 0o600)
        d = dashboard_data.build(self.paths, "24", ET, tab="climate")
        self.assertEqual([d["t0"] + t for t in d["weather"]["t"]],
                         [self.epoch(m) for m in (120, 30, 20, 10)])
        self.assertEqual(d["live"]["weather"]["outside_temp_f"], 37.0)

    def test_climate_returns_all_mixed_history_with_compact_fields(self):
        self.write_mixed()
        expected = [v for _, v in self.samples]
        for hours in ("12", "24", "48", "168"):
            d = dashboard_data.build(self.paths, hours, ET, tab="climate")
            self.assertEqual(d["weather"]["outside_temp_f"], expected)
            self.assertEqual(set(d["weather"]), {"t", "outside_temp_f", "outside_humidity_pct"})
        full = dashboard_data.build(self.paths, "24", ET)
        self.assertIn("weather_code", full["weather"])

    def test_delta_uses_independent_weather_cursor(self):
        self.write_mixed()
        d = dashboard_data.build(self.paths, "24", ET, tab="climate",
                                 since=self.epoch(2), weather_since=self.epoch(30))
        self.assertEqual(d["climate"]["t"], [self.epoch(1) - d["t0"]])
        self.assertEqual(d["weather"]["outside_temp_f"], [36.0, 35.0])

        legacy = dashboard_data.build(self.paths, "24", ET, tab="climate", since=self.epoch(30))
        self.assertEqual(legacy["weather"]["outside_temp_f"], [36.0, 35.0])

        full = dashboard_data.build(self.paths, "24", ET, tab="climate", weather_since=self.epoch(30))
        self.assertEqual(len(full["weather"]["t"]), len(self.samples))

    def run_js(self, body):
        node = shutil.which("node")
        if not node:
            self.skipTest("node is not installed")
        html = (ROOT / "dashboard.html").read_text()
        start = html.index("var SERIES=")
        end = html.index("function ensureTab()")
        code = """
const assert = require('assert');
var loaded={},loadSeq=0,D=null,hours='24',tab='climate';
var requested=[];
var nextPayload=null;
function $(id){return {textContent:''};}
function setDisplayTz(){}
function render(){}
function fetch(q){requested.push(q);return Promise.resolve({ok:true,json:()=>Promise.resolve(nextPayload)});}
""" + html[start:end] + "\n(async()=>{\n" + body + "\n})().catch(e=>{console.error(e);process.exit(1)});\n"
        r = subprocess.run([node, "-e", code], text=True, capture_output=True, timeout=15)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)

    def test_switching_tabs_preserves_weather_time_and_recovers_new_samples(self):
        self.run_js("""
D={hours:24,t0:1000,t1:9000,tab:'climate',
 climate:{t:[100,500],inside_temp_f:[60,61]},
 weather:{t:[200,400],outside_temp_f:[40,39],outside_humidity_pct:[50,51]},
 climate_markers:[[300,'timberline','Timberline On']],
 climate_modes:{hvac_mode:[[300,600,'heat']]},sky:[[0,8000,'day']]};
applyPayload({hours:24,t0:1100,t1:9100,tab:'solar',partial:true,
 rover:{t:[1000],pv_w:[1]},sky:[[0,8000,'day']]},false);
assert.deepStrictEqual(D.weather.t.map(t=>D.t0+t),[1200,1400]);
assert.deepStrictEqual(D.climate.t.map(t=>D.t0+t),[1100,1500]);
assert.strictEqual(D.climate_markers[0][0]+D.t0,1300);
assert.deepStrictEqual(D.climate_modes.hvac_mode[0].slice(0,2).map(t=>t+D.t0),[1300,1600]);
assert.deepStrictEqual(D.sky,[[0,8000,'day']]);

applyPayload({hours:24,t0:1200,t1:9200,tab:'climate',partial:true,delta:true,
 climate:{t:[7000],inside_temp_f:[62]},
 weather:{t:[7400],outside_temp_f:[38],outside_humidity_pct:[52]}},true);
assert.deepStrictEqual(D.weather.t.map(t=>D.t0+t),[1200,1400,8600]);
assert.deepStrictEqual(D.weather.outside_temp_f,[40,39,38]);

applyPayload({hours:24,t0:1200,t1:9200,tab:'climate',partial:true,
 climate:{t:[7000],inside_temp_f:[62]}},false);
assert.strictEqual(D.weather,undefined);
""")

    def test_refresh_sends_separate_cursors(self):
        self.run_js("""
D={hours:24,t0:1000,t1:9000,tab:'climate',
 climate:{t:[7000],inside_temp_f:[60]},
 weather:{t:[6500],outside_temp_f:[40]}};
nextPayload={hours:24,t0:1000,t1:9000,tab:'climate',partial:true,delta:true};
await load({delta:true});
assert.ok(requested[0].includes('&since=8000'),requested[0]);
assert.ok(requested[0].includes('&wsince=7500'),requested[0]);
assert.deepStrictEqual(D.weather.outside_temp_f,[40]);
""")

    def test_long_range_downsampling_keeps_latest_ten_minute_sample(self):
        rows = ["timestamp_et,lat_round,lon_round,outside_temp_f,outside_humidity_pct,cloud_cover_pct,weather_code"]
        for i in range(1100, 0, -1):
            rows.append(f"{self.stamp(i * 10)},34.05,-118.24,{30 + (i % 20) / 10},50,10,1")
        self.weather.write_text("\n".join(rows) + "\n")
        d = dashboard_data.build(self.paths, "168", ET, tab="climate")
        self.assertTrue(d["downsampled"])
        self.assertLessEqual(len(d["weather"]["t"]), 800)
        self.assertEqual(d["t0"] + d["weather"]["t"][-1], self.epoch(10))


if __name__ == "__main__":
    unittest.main()
