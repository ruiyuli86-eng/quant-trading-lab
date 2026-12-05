#!/usr/bin/env bash
set -euo pipefail
cd "$(dirname "$0")"
stop_pidfile() {
  local f=$1
  if [[ -f "$f" ]]; then
    local pid
    pid=$(cat "$f" || true)
    if [[ -n "${pid}" ]] && kill -0 "$pid" 2>/dev/null; then
      kill "$pid" 2>/dev/null || true
      sleep 1
      kill -9 "$pid" 2>/dev/null || true
      echo "stopped $f pid=$pid"
    fi
    rm -f "$f"
  fi
}
stop_pidfile paper_supervisor.pid
# also stop any leftover sim (do NOT touch console_app or daemon)
pgrep -f 'venv/bin/python -u paper_sim.py' | while read -r p; do
  kill "$p" 2>/dev/null || true
  echo "stopped paper_sim pid=$p"
done
rm -f paper_sim.pid
echo "paper simulation stopped (console untouched)"
