"""Logger / Pi restart records for the dashboard (logger-restarts.csv).

The dashboard API (rover_api.py) calls record_startup() once when it starts.
Each start appends one row to <ROVER_DATA_DIR>/logger-restarts.csv:

  timestamp_et,reason,boot_id,uptime_s,source

  reason  pi_reboot    the API started within BOOT_WINDOW_S of the Pi booting
          api_restart  the API (re)started while the Pi kept running
  source  startup      written by the API itself
          seed_boot    current Pi boot read from /proc/stat btime
          seed_api_log earlier API starts read from api.log
          seed_gap     earlier Pi boot estimated from api.log + logging gap

The Pi has no battery-backed clock: right after a boot its clock reads an old
image date (for example 2026-12-10 22:08) until NTP sets it. A start is
therefore held in memory until the clock is trustworthy (NTP synchronized, or
the wall clock is not behind the newest logged CSV row) and only then written,
with the time corrected back to the real start/boot time.

seed_history() runs once, when logger-restarts.csv does not exist yet, and
recovers earlier API starts and boots from api.log and the CSV logs.
Nothing here talks to any device.
"""
from __future__ import annotations

import csv
import csv_durable  # durable append + power-loss repair
import os
import re
import subprocess
import threading
import time
from datetime import datetime

FILE_NAME = "logger-restarts.csv"
HEADER = ["timestamp_et", "reason", "boot_id", "uptime_s", "source"]
BOOT_WINDOW_S = 300          # API start this soon after boot counts as a Pi reboot
SYNC_WAIT_MAX_S = 6 * 3600   # give up waiting for a trustworthy clock after this
FAKE_CLOCK_SLACK_S = 6 * 3600  # api.log stamp this far before the previous stamp = unsynced clock
GAP_MIN_S = 600              # logging gap that can hide a reboot
_LINE = re.compile(r"^\[(\d{4}-\d\d-\d\d \d\d:\d\d:\d\d)\] (.*)$")


def restarts_path(data_dir: str) -> str:
    return os.environ.get("RESTARTS_CSV_PATH") or os.path.join(data_dir, FILE_NAME)


def boot_epoch() -> int | None:
    try:
        with open("/proc/stat") as f:
            for line in f:
                if line.startswith("btime "):
                    return int(line.split()[1])
    except (OSError, ValueError):
        pass
    return None


def uptime_s() -> float | None:
    try:
        with open("/proc/uptime") as f:
            return float(f.read().split()[0])
    except (OSError, ValueError, IndexError):
        return None


def boot_id() -> str:
    try:
        with open("/proc/sys/kernel/random/boot_id") as f:
            return f.read().strip()
    except OSError:
        return ""


def ntp_synchronized() -> bool | None:
    try:
        out = subprocess.run(["timedatectl", "show", "-p", "NTPSynchronized", "--value"],
                             capture_output=True, text=True, timeout=5)
        v = out.stdout.strip().lower()
        if v in ("yes", "no"):
            return v == "yes"
    except (OSError, subprocess.SubprocessError):
        pass
    return None


def newest_csv_epoch(csv_paths, tz) -> int | None:
    """Newest timestamp_et among the tail of each CSV log (cheap, read-only)."""
    best = None
    for p in csv_paths:
        try:
            with open(p, "rb") as f:
                f.seek(0, 2)
                size = f.tell()
                f.seek(max(0, size - 65536))
                tail = csv_durable.clean_bytes(f.read()).decode("utf-8", "replace").splitlines()
        except OSError:
            continue
        for line in reversed(tail[-200:]):
            stamp = line.split(",", 1)[0].strip()
            try:
                t = int(datetime.strptime(stamp, "%Y-%m-%d %H:%M:%S").replace(tzinfo=tz).timestamp())
            except ValueError:
                continue
            best = t if best is None else max(best, t)
            break
    return best


def clock_ok(csv_paths, tz, now: float | None = None) -> bool:
    now = time.time() if now is None else now
    if ntp_synchronized() is True:
        return True
    newest = newest_csv_epoch(csv_paths, tz)
    if newest is not None and now >= newest - 900:
        return True
    return False


def read_rows(path: str) -> list[dict]:
    if not os.path.exists(path):
        return []
    out = []
    try:
        with csv_durable.open_csv_text(path) as f:
            for r in csv_durable.safe_rows(csv.DictReader(f)):
                if (r.get("timestamp_et") or "").strip():
                    out.append({k: (r.get(k) or "").strip() for k in HEADER})
    except (OSError, csv.Error):
        return []
    return out


def _append(path: str, rows: list[dict]) -> None:
    if not rows:
        return
    csv_durable.append_rows(path, [[r.get(k, "") for k in HEADER] for r in rows], HEADER)


def _fmt(tz, t: float) -> str:
    return datetime.fromtimestamp(int(t), tz).strftime("%Y-%m-%d %H:%M:%S")


def _epoch(tz, s: str) -> int | None:
    try:
        return int(datetime.strptime(s.strip(), "%Y-%m-%d %H:%M:%S").replace(tzinfo=tz).timestamp())
    except (ValueError, AttributeError):
        return None


def record_start(path: str, tz, start_epoch: float, start_uptime: float | None,
                 boot_id_at_start: str, boot_epoch_now: int | None) -> dict | None:
    """Append the row for one API start (clock must already be trustworthy)."""
    rows = read_rows(path)
    is_boot = start_uptime is not None and start_uptime < BOOT_WINDOW_S
    if is_boot:
        t = boot_epoch_now if boot_epoch_now is not None else start_epoch - start_uptime
        # Already recorded (for example seeded from btime, or a second start soon after boot).
        for r in rows:
            if r["reason"] != "pi_reboot":
                continue
            rt = _epoch(tz, r["timestamp_et"])
            if (boot_id_at_start and r["boot_id"] == boot_id_at_start) or \
                    (rt is not None and abs(rt - t) <= 900):
                return None
        row = {"timestamp_et": _fmt(tz, t), "reason": "pi_reboot", "boot_id": boot_id_at_start,
               "uptime_s": f"{start_uptime:.0f}", "source": "startup"}
    else:
        for r in rows:
            rt = _epoch(tz, r["timestamp_et"])
            if r["reason"] == "api_restart" and rt is not None and abs(rt - start_epoch) <= 60:
                return None
        row = {"timestamp_et": _fmt(tz, start_epoch), "reason": "api_restart", "boot_id": boot_id_at_start,
               "uptime_s": "" if start_uptime is None else f"{start_uptime:.0f}", "source": "startup"}
    _append(path, [row])
    return row


def _csv_times(paths, tz) -> list[int]:
    ts = set()
    for p in paths:
        try:
            with csv_durable.open_csv_text(p) as f:
                for r in csv_durable.safe_rows(csv.DictReader(f)):
                    t = _epoch(tz, r.get("timestamp_et") or "")
                    if t is not None:
                        ts.add(t)
        except OSError:
            continue
    out = sorted(ts)
    # Drop clock-glitch rows stamped > 1 day before the latest earlier row.
    kept, mx = [], None
    for t in out:
        if mx is not None and t < mx - 86400:
            continue
        kept.append(t)
        mx = t if mx is None else max(mx, t)
    return kept


def _resume_after_gap(samples: list[int], after: int, until: int | None) -> int | None:
    """First logged sample that follows a logging gap (> GAP_MIN_S) starting after `after`."""
    for a, b in zip(samples, samples[1:]):
        if a < after - 120:
            continue
        if until is not None and b > until:
            break
        if b - a > GAP_MIN_S:
            return b
    return None


def seed_history(path: str, tz, api_log: str, csv_paths, current_boot: int | None,
                 current_boot_id: str = "") -> list[dict]:
    """Create logger-restarts.csv with earlier starts recovered from api.log. No-op if it exists."""
    if os.path.exists(path):
        return []
    rows: list[dict] = []
    samples = _csv_times(csv_paths, tz)
    try:
        with open(api_log, "r", encoding="utf-8", errors="replace") as f:
            lines = f.read().splitlines()
    except OSError:
        lines = []
    prev_ok = None  # last plausible api.log timestamp
    pending_boot = None  # plausible timestamp before an unsynced-clock API start
    for line in lines:
        m = _LINE.match(line)
        if not m:
            continue
        t = _epoch(tz, m.group(1))
        if t is None:
            continue
        listening = "rover_api listening" in m.group(2)
        fake = prev_ok is not None and t < prev_ok - FAKE_CLOCK_SLACK_S
        if listening and fake:
            pending_boot = prev_ok
            continue
        if fake:
            continue
        if pending_boot is not None:
            # First trustworthy stamp after the boot: logging resumed somewhere in between.
            est = _resume_after_gap(samples, pending_boot, t + 120) or t
            if current_boot is None or abs(est - current_boot) > 1800:
                rows.append({"timestamp_et": _fmt(tz, est), "reason": "pi_reboot", "boot_id": "",
                             "uptime_s": "", "source": "seed_gap"})
            pending_boot = None
        if listening:
            rows.append({"timestamp_et": _fmt(tz, t), "reason": "api_restart", "boot_id": "",
                         "uptime_s": "", "source": "seed_api_log"})
        prev_ok = t if prev_ok is None else max(prev_ok, t)
    if pending_boot is not None and current_boot is None:
        est = _resume_after_gap(samples, pending_boot, None)
        if est is not None:
            rows.append({"timestamp_et": _fmt(tz, est), "reason": "pi_reboot", "boot_id": "",
                         "uptime_s": "", "source": "seed_gap"})
    if current_boot is not None:
        rows.append({"timestamp_et": _fmt(tz, current_boot), "reason": "pi_reboot",
                     "boot_id": current_boot_id, "uptime_s": "", "source": "seed_boot"})
    rows.sort(key=lambda r: r["timestamp_et"])
    # Write header even when nothing was found, so seeding happens only once.
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8", newline="") as f:
        w = csv.writer(f)
        w.writerow(HEADER)
        for r in rows:
            w.writerow([r.get(k, "") for k in HEADER])
        f.flush()
        os.fsync(f.fileno())
    os.replace(tmp, path)
    csv_durable._fsync_dir(path)
    return rows


def record_graceful_shutdown(path: str, tz, source: str = "rv_remote", now: float | None = None) -> dict:
    """Append a graceful_shutdown row (fsync via csv_durable) before a requested power-off."""
    up = uptime_s()
    row = {"timestamp_et": _fmt(tz, time.time() if now is None else now),
           "reason": "graceful_shutdown", "boot_id": boot_id(),
           "uptime_s": "" if up is None else f"{up:.0f}", "source": source}
    _append(path, [row])
    return row


def record_startup(data_dir: str, tz, api_log: str, csv_paths, log=print) -> threading.Thread:
    """Seed history if needed and record this API start, waiting for a trustworthy clock."""
    path = restarts_path(data_dir)
    start_epoch = time.time()
    start_uptime = uptime_s()
    bid = boot_id()

    def work():
        waited = 0
        while not clock_ok(csv_paths, tz):
            if waited >= SYNC_WAIT_MAX_S:
                log(f"restart log: clock not synchronized after {waited}s; start not recorded")
                return
            time.sleep(10)
            waited += 10
        try:
            # Correct the captured start time for any clock step while waiting.
            up_now = uptime_s()
            real_start = start_epoch
            if start_uptime is not None and up_now is not None:
                real_start = time.time() - (up_now - start_uptime)
            if not os.path.exists(path):
                seeded = seed_history(path, tz, api_log, csv_paths, boot_epoch(), bid)
                log(f"restart log: seeded {len(seeded)} earlier start(s) into {os.path.basename(path)}")
            row = record_start(path, tz, real_start, start_uptime, bid, boot_epoch())
            if row:
                log(f"restart log: recorded {row['reason']} at {row['timestamp_et']} ET")
        except Exception as exc:  # never take the API down
            log(f"restart log: error: {exc}")

    th = threading.Thread(target=work, name="restart-log", daemon=True)
    th.start()
    return th
