#!/usr/bin/env bash
# Start the read-only Chinese console. Does not start a live-trading daemon.
set -euo pipefail
cd "$(dirname "$0")"
PIDFILE="./console.pid"
LOGFILE="./console.log"
if [[ ! -x venv/bin/python ]]; then
  echo "找不到 venv，请先安装依赖" >&2
  exit 1
fi
MODE=$(venv/bin/python -c 'import json;c=json.load(open("config.json"));print(c.get("run_mode","OBSERVE"))')
echo "当前运行模式: $MODE  pause_new_buys/sells 见 config.json"
if [[ "$MODE" == "LIVE" ]]; then
  echo "拒绝：start.sh 不会启动实盘交易守护进程。LIVE 需要单独明确授权。" >&2
  exit 1
fi
if [[ -f "$PIDFILE" ]]; then
  pid=$(cat "$PIDFILE" || true)
  if [[ -n "${pid}" ]] && kill -0 "$pid" 2>/dev/null; then
    echo "控制台已在运行 pid=$pid  http://127.0.0.1:8787/"
    exit 0
  fi
fi
nohup venv/bin/python -u console_app.py >> "$LOGFILE" 2>&1 &
echo $! > "$PIDFILE"
echo "已启动只读控制台 pid=$(cat "$PIDFILE")  http://127.0.0.1:8787/  日志: $LOGFILE"
echo "不会签名或提交实盘交易。查看状态: venv/bin/python status.py"
