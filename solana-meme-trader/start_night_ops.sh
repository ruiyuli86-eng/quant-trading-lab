#!/usr/bin/env bash
set -euo pipefail
cd "$(dirname "$0")"
PIDFILE=./night_ops_supervisor.pid
OPID=./night_ops.pid
LOG=./night_ops.log
if [[ -f "$PIDFILE" ]]; then
  pid=$(cat "$PIDFILE" || true)
  if [[ -n "${pid}" ]] && kill -0 "$pid" 2>/dev/null; then
    echo "night_ops supervisor 已在运行 pid=$pid"
    exit 0
  fi
fi
nohup bash -c 'while true; do
  echo "$(date "+%Y-%m-%d %H:%M:%S %Z") starting night_ops.py" >> night_ops.log
  venv/bin/python -u night_ops.py
  echo "$(date "+%Y-%m-%d %H:%M:%S %Z") night_ops.py exited, restart in 5s" >> night_ops.log
  sleep 5
done' >> "$LOG" 2>&1 &
echo $! > "$PIDFILE"
sleep 1
pgrep -f 'venv/bin/python -u night_ops.py' | head -1 > "$OPID" || true
echo "night_ops supervisor pid=$(cat $PIDFILE) pid=$(cat $OPID 2>/dev/null || echo pending) 日志 $LOG"
echo "停止: ./stop_night_ops.sh"
