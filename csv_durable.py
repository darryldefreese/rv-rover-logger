"""Durable CSV appends and power-loss tail repair for the RV loggers.

The Pi in the RV routinely loses power abruptly. Two protections live here:

* append_rows(): append CSV rows, flush, and fsync the file so the row is on
  the card before the logger exits (and fsync the directory when the file is
  newly created, so the new directory entry survives too).
* repair_csv(): before appending, inspect only the tail of the CSV (last
  TAIL_BYTES) and undo damage left by a power cut: NUL bytes, a final line
  without its newline, or a final line with the wrong field count or an
  unparseable timestamp. Repairs truncate/rewrite the tail in place.

Also provides tolerant readers so a damaged tail never breaks the dashboard.
Standard library only.
"""
from __future__ import annotations

import csv
import io
import os
import sys
from datetime import datetime

TAIL_BYTES = 65536
TS_FMT = "%Y-%m-%d %H:%M:%S"
MAX_DROPS = 50


def _fsync_dir(path: str) -> None:
    d = os.path.dirname(os.path.abspath(path)) or "."
    try:
        fd = os.open(d, os.O_RDONLY)
    except OSError:
        return
    try:
        os.fsync(fd)
    except OSError:
        pass
    finally:
        os.close(fd)


def _split_lines(buf: bytes) -> list[tuple[int, int]]:
    """(start, end) of each newline-terminated line in buf; end includes the newline."""
    out = []
    pos = 0
    while True:
        nl = buf.find(b"\n", pos)
        if nl < 0:
            return out
        out.append((pos, nl + 1))
        pos = nl + 1


def _fields(line: bytes) -> list[str] | None:
    try:
        text = line.decode("utf-8", errors="replace").rstrip("\r\n")
        return next(csv.reader([text]))
    except (csv.Error, StopIteration):
        return None


def _ts_ok(value: str) -> bool:
    try:
        datetime.strptime((value or "").strip(), TS_FMT)
        return True
    except ValueError:
        return False


def _read_header(path: str) -> list[str] | None:
    try:
        with open(path, "rb") as f:
            first = f.readline(TAIL_BYTES)
    except OSError:
        return None
    return _fields(first.replace(b"\x00", b""))


def repair_csv(path: str, log=None, tail_bytes: int = TAIL_BYTES) -> str | None:
    """Repair power-loss damage at the end of CSV *path*.

    Returns a short description of what was repaired, or None if the file was
    clean (or missing). Never raises for ordinary I/O problems.
    """
    try:
        size = os.path.getsize(path)
    except OSError:
        return None
    if size == 0:
        return None
    try:
        with open(path, "rb") as f:
            start = max(0, size - tail_bytes)
            f.seek(start)
            tail = f.read()
    except OSError as e:
        if log:
            log(f"repair: cannot read {os.path.basename(path)}: {e}")
        return None

    notes = []
    nul_count = tail.count(b"\x00")
    work = tail.replace(b"\x00", b"") if nul_count else tail
    if nul_count:
        notes.append(f"removed {nul_count} NUL byte(s)")

    dropped_partial = 0
    dropped_bad = 0
    if work and not work.endswith(b"\n"):
        cut = work.rfind(b"\n")
        if cut >= 0:
            work = work[:cut + 1]
            dropped_partial += 1
        elif start == 0:
            # Whole file is one unterminated line: keep it only if it is a valid row.
            pass
        # else: a single line longer than the tail window; leave it alone.

    header = _read_header(path)
    ncols = len(header) if header else 0
    header_first = (header[0].strip() if header else "timestamp_et")

    whole_file_unterminated = bool(work) and not work.endswith(b"\n") and start == 0
    for _ in range(MAX_DROPS):
        if not work:
            break
        if whole_file_unterminated:
            ls, le = 0, len(work)
        else:
            if not work.endswith(b"\n"):
                break
            prev = work.rfind(b"\n", 0, len(work) - 1)
            if prev < 0:
                if start > 0:
                    break  # last line begins before the tail window
                ls = 0
            else:
                ls = prev + 1
            le = len(work)
        line = work[ls:le]
        # Never drop the header line itself.
        if start == 0 and ls == 0 and not whole_file_unterminated:
            break
        fields = _fields(line)
        ok = fields is not None and bool(line.strip())
        if ok and fields[0].strip() == header_first:
            ok = True  # a repeated header line is harmless
        elif ok:
            if ncols and len(fields) != ncols:
                ok = False
            elif not _ts_ok(fields[0]):
                ok = False
        if start == 0 and ls == 0 and whole_file_unterminated and not ok:
            work = b""
            dropped_bad += 1
            break
        if ok:
            if whole_file_unterminated:
                work = work + b"\n"
                notes.append("added missing final newline")
            break
        work = work[:ls]
        dropped_bad += 1
        whole_file_unterminated = False

    if dropped_partial:
        notes.append(f"dropped {dropped_partial} partial final line(s)")
    if dropped_bad:
        notes.append(f"dropped {dropped_bad} incomplete/corrupt final line(s)")

    new_tail_len = len(work)
    if not nul_count and start + new_tail_len == size:
        return None
    if not notes:
        return None
    try:
        with open(path, "r+b") as f:
            if nul_count:
                f.seek(start)
                f.write(work)
            f.truncate(start + new_tail_len)
            f.flush()
            os.fsync(f.fileno())
    except OSError as e:
        if log:
            log(f"repair: failed on {os.path.basename(path)}: {e}")
        return None
    desc = f"repair: {os.path.basename(path)}: " + ", ".join(notes) + \
        f" (size {size} -> {start + new_tail_len})"
    if log:
        log(desc)
    return desc


def append_rows(path: str, rows, header=None, log=None) -> bool:
    """Repair *path* if needed, append *rows* (writing *header* for a new file), fsync.

    Returns True if the file was new/empty (caller may chmod it).
    """
    d = os.path.dirname(path)
    if d:
        os.makedirs(d, exist_ok=True)
    repair_csv(path, log)
    created = not os.path.exists(path)
    new = created or os.path.getsize(path) == 0
    with open(path, "a", newline="") as f:
        w = csv.writer(f)
        if new and header:
            w.writerow(header)
        for row in rows:
            w.writerow(row)
        f.flush()
        os.fsync(f.fileno())
    if created:
        _fsync_dir(path)
    return new


def clean_bytes(data: bytes) -> bytes:
    """Drop NUL bytes so csv readers never fail on a power-loss damaged file."""
    return data.replace(b"\x00", b"") if b"\x00" in data else data


def open_csv_text(path: str) -> io.StringIO:
    """Read a whole CSV as text with NUL bytes removed (for csv readers)."""
    with open(path, "rb") as f:
        data = f.read()
    return io.StringIO(clean_bytes(data).decode("utf-8", errors="replace"), newline="")


def safe_rows(reader):
    """Iterate a csv reader, skipping lines that raise csv.Error."""
    while True:
        try:
            yield next(reader)
        except StopIteration:
            return
        except csv.Error:
            continue


def _default_paths() -> list[str]:
    base = os.environ.get("ROVER_DATA_DIR") or os.path.dirname(os.path.abspath(__file__))
    names = ["rover-1min.csv", "bms-1min.csv", "garmin-1min.csv", "climate-1min.csv",
             "zeus-1min.csv", "cerbo-1min.csv", "mercedes-1hr.csv", "weather-1hr.csv",
             "logger-restarts.csv"]
    return [os.path.join(base, n) for n in names]


def main(argv: list[str]) -> int:
    paths = argv or _default_paths()
    for p in paths:
        if not os.path.exists(p):
            print(f"{os.path.basename(p)}: missing")
            continue
        desc = repair_csv(p)
        print(desc if desc else f"{os.path.basename(p)}: clean")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
