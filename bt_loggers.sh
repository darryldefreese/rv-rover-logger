#!/usr/bin/env bash
# Run the Rover logger, then the Lithionics BMS logger, sequentially.
# Cron wraps this in: flock -n /tmp/rover-bt2-logger.lock ...
# so the two BLE readers never use hci0 at the same time, and the Rover
# (which uses flock -n semantics via the cron wrapper) is never starved.
DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
PY="$HOME/bt2-venv/bin/python"
[[ -x "$PY" ]] || PY="$(command -v python3)"
/usr/bin/timeout 30 "$PY" "$DIR/rover_logger.py"
/usr/bin/timeout 25 "$PY" "$DIR/bms_logger.py"
exit 0
