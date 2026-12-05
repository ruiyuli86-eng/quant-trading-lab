#!/usr/bin/env bash
# Start EXIT_ONLY position-exit daemon with crash restart.
# Does not enable LIVE. scan_and_buy is a no-op under EXIT_ONLY + pause_new_buys=true.
set -euo pipefail
cd "$(dirname "$0")"
if [[ ! -x venv/bin/python ]]; then
  echo "找不到 venv" >&2
  exit 1
fi
if [[ ! -f EXIT_ONLY_AUTHORIZATION ]]; then
  echo "缺少 EXIT_ONLY_AUTHORIZATION，拒绝启动" >&2
  exit 1
fi
if [[ -f LIVE_AUTHORIZATION ]]; then
  echo "存在 LIVE_AUTHORIZATION，拒绝由本脚本启动（今晚不得启用 LIVE）" >&2
  exit 1
fi
MODE=$(venv/bin/python -c 'import json,modes,trader; c=trader.load_config(); m,w=modes.effective_mode(c); print(m); print("buys",c.get("pause_new_buys"),"sells",c.get("pause_new_sells"), file=__import__("sys").stderr)')
if [[ "$MODE" != "EXIT_ONLY" ]]; then
  echo "拒绝启动：有效模式为 $MODE，不是 EXIT_ONLY" >&2
  exit 1
fi
# assert pauses
venv/bin/python - << 'PY'
import json,sys
c=json.load(open("config.json"))
if c.get("pause_new_buys") is not True:
    print("pause_new_buys 必须为 true", file=sys.stderr); sys.exit(1)
if c.get("pause_new_sells") is not False:
    print("pause_new_sells 必须为 false 才能自动卖出", file=sys.stderr); sys.exit(1)
if float(c["buy_sol"])>0.1 or int(c["max_open_positions"])>3 or float(c["daily_loss_limit_sol"])>0.3:
    print("资金权限被改大，拒绝启动", file=sys.stderr); sys.exit(1)
PY

SUP_PID=./exit_only_supervisor.pid
DAEMON_PID=./exit_only.pid
LOG=./exit_only_supervisor.log
if [[ -f "$SUP_PID" ]]; then
  spid=$(cat "$SUP_PID" || true)
  if [[ -n "${spid}" ]] && kill -0 "$spid" 2>/dev/null; then
    echo "EXIT_ONLY supervisor 已在运行 pid=$spid"
    exit 0
  fi
fi

nohup bash -c 'while true; do
  echo "$(date "+%Y-%m-%d %H:%M:%S %Z") supervisor preflight" >> exit_only_supervisor.log
  if ! venv/bin/python -u exit_only_preflight.py >> exit_only_supervisor.log 2>&1; then
    echo "$(date "+%Y-%m-%d %H:%M:%S %Z") preflight failed; not starting daemon, retry in 30s" >> exit_only_supervisor.log
    sleep 30
    continue
  fi
  echo "$(date "+%Y-%m-%d %H:%M:%S %Z") starting daemon.py" >> exit_only_supervisor.log
  venv/bin/python -u daemon.py
  code=$?
  echo "$(date "+%Y-%m-%d %H:%M:%S %Z") daemon.py exited code=$code, restart in 5s" >> exit_only_supervisor.log
  if [ "$code" = "2" ]; then
    echo "$(date "+%Y-%m-%d %H:%M:%S %Z") wallet lease conflict (exit 2); supervisor will not retry. Stop the old machine first." >> exit_only_supervisor.log
    exit 2
  fi
  sleep 5
done' >> "$LOG" 2>&1 &
echo $! > "$SUP_PID"
sleep 1
pgrep -f 'venv/bin/python -u daemon.py' | head -1 > "$DAEMON_PID" || true
echo "EXIT_ONLY supervisor pid=$(cat $SUP_PID) daemon pid=$(cat $DAEMON_PID 2>/dev/null || echo pending)"
echo "日志: exit_only_supervisor.log 与 trader.log"
echo "停止: ./stop_exit_only.sh"
