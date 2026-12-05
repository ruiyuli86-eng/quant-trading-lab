#!/usr/bin/env bash
set -euo pipefail
cd "$(dirname "$0")"
PIDFILE="./trader.pid"
if [[ ! -f "$PIDFILE" ]]; then
  echo "未发现 pid 文件，守护进程似乎未运行"
  exit 0
fi
pid=$(cat "$PIDFILE" || true)
if [[ -z "${pid}" ]]; then
  rm -f "$PIDFILE"
  echo "pid 文件为空，已清理"
  exit 0
fi
if kill -0 "$pid" 2>/dev/null; then
  kill "$pid" || true
  for i in 1 2 3 4 5; do
    if kill -0 "$pid" 2>/dev/null; then
      sleep 1
    else
      break
    fi
  done
  if kill -0 "$pid" 2>/dev/null; then
    kill -9 "$pid" || true
  fi
  echo "已停止 pid=$pid"
else
  echo "进程 $pid 不在运行"
fi
rm -f "$PIDFILE"
