#!/usr/bin/env bash
# Start rover_api.py if it is not already running (safe to call from cron / @reboot).
#
# Configuration (environment variables; optional config.env next to this script
# is auto-loaded, real environment variables take precedence):
#   ROVER_PYTHON   python interpreter (default: $HOME/bt2-venv/bin/python if present, else python3)
set -euo pipefail

DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"

if [[ -f "$DIR/config.env" ]]; then
  while IFS= read -r line || [[ -n "$line" ]]; do
    line="${line#"${line%%[![:space:]]*}"}"
    [[ -z "$line" || "$line" == \#* ]] && continue
    line="${line#export }"
    [[ "$line" == *=* ]] || continue
    key="${line%%=*}"; val="${line#*=}"
    key="$(echo "$key" | tr -d '[:space:]')"
    val="${val#"${val%%[![:space:]]*}"}"; val="${val%"${val##*[![:space:]]}"}"
    if [[ ${#val} -ge 2 && ( ( "$val" == \"*\" ) || ( "$val" == \'*\' ) ) ]]; then
      val="${val:1:${#val}-2}"
    fi
    [[ "$key" =~ ^[A-Za-z_][A-Za-z0-9_]*$ ]] || continue
    if [[ -z "${!key+x}" ]]; then
      export "$key=$val"
    fi
  done < "$DIR/config.env"
fi

if [[ -z "${ROVER_PYTHON:-}" ]]; then
  if [[ -x "$HOME/bt2-venv/bin/python" ]]; then
    ROVER_PYTHON="$HOME/bt2-venv/bin/python"
  else
    ROVER_PYTHON="$(command -v python3)"
  fi
fi

if ! pgrep -f "$DIR/rover_api.py" >/dev/null 2>&1; then
  nohup "$ROVER_PYTHON" "$DIR/rover_api.py" >> "$DIR/api.log" 2>&1 </dev/null &
fi
