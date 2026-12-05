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
      kill -0 "$pid" 2>/dev/null && kill -9 "$pid" 2>/dev/null || true
    fi
    rm -f "$f"
  fi
}
stop_pidfile ./exit_only_supervisor.pid
# also stop daemon children
for pid in $(pgrep -f '/python -u daemon.py' || true); do
  kill "$pid" 2>/dev/null || true
done
rm -f ./exit_only.pid
echo "已停止 EXIT_ONLY daemon/supervisor。模式文件未改动。"
