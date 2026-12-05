#!/usr/bin/env bash
# Start the 24h PAPER supervisor (auto-restart). Never starts a live-trading daemon.
set -euo pipefail
cd "$(dirname "$0")"
if [[ ! -x venv/bin/python ]]; then
  echo "missing venv" >&2
  exit 1
fi
venv/bin/python -c 'import json,sys;c=json.load(open("config.json"));
assert c.get("run_mode") in ("OBSERVE","EXIT_ONLY","PAPER"), c.get("run_mode");
assert c.get("pause_new_buys") is True, "pause_new_buys must stay true";
assert c.get("run_mode")!="LIVE";
assert float(c["buy_sol"])<=0.1 and int(c["max_open_positions"])<=3 and float(c["daily_loss_limit_sol"])<=0.3'
echo "paper supervisor starting; live buys remain paused (run_mode may be EXIT_ONLY)"
if [[ -f paper_supervisor.pid ]]; then
  pid=$(cat paper_supervisor.pid || true)
  if [[ -n "${pid}" ]] && kill -0 "$pid" 2>/dev/null; then
    echo "paper supervisor already running pid=$pid"
    exit 0
  fi
fi
mkdir -p paper
nohup bash -c 'while true; do
  echo "$(date "+%Y-%m-%d %H:%M:%S %Z") supervisor starting paper_sim" >> paper_sim.log
  venv/bin/python -u paper_sim.py
  code=$?
  echo "$(date "+%Y-%m-%d %H:%M:%S %Z") paper_sim exited code=$code, restart in 5s" >> paper_sim.log
  sleep 5
done' >> paper_supervisor.log 2>&1 &
echo $! > paper_supervisor.pid
sleep 1
pgrep -f '/python -u paper_sim.py' | head -1 > paper_sim.pid || true
echo "paper supervisor pid=$(cat paper_supervisor.pid) log=paper_sim.log"
echo "stop with: ./stop_paper.sh"
