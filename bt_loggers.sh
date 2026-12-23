#!/usr/bin/env bash
# Run the Rover logger, then the Lithionics BMS logger, then the ARCO Zeus
# alternator logger, sequentially.
# Cron wraps this in: flock -n /tmp/rover-bt2-logger.lock ...
# so the BLE readers never use hci0 at the same time, and the Rover
# (which uses flock -n semantics via the cron wrapper) is never starved.
# zeus_logger.py exits immediately without Bluetooth when the latest fresh
# Garmin row shows the engine off, and any Zeus error is isolated here so it
# can never block or fail the Rover or BMS logging.
DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
PY="$HOME/bt2-venv/bin/python"
[[ -x "$PY" ]] || PY="$(command -v python3)"
/usr/bin/timeout 30 "$PY" "$DIR/rover_logger.py"
/usr/bin/timeout 25 "$PY" "$DIR/bms_logger.py"
if [[ -f "$DIR/zeus_logger.py" ]]; then
  /usr/bin/timeout 18 "$PY" "$DIR/zeus_logger.py" || echo "zeus_logger: exited with status $?"
fi
exit 0
