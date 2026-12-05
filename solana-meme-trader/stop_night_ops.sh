#!/usr/bin/env bash
set -euo pipefail
cd "$(dirname "$0")"
if [[ -f night_ops_supervisor.pid ]]; then
  pid=$(cat night_ops_supervisor.pid || true)
  if [[ -n "${pid}" ]] && kill -0 "$pid" 2>/dev/null; then
    kill "$pid" || true
  fi
  rm -f night_ops_supervisor.pid
fi
for pid in $(pgrep -f '/python -u night_ops.py' || true); do
  kill "$pid" 2>/dev/null || true
done
rm -f night_ops.pid
echo "已停止 night_ops"
