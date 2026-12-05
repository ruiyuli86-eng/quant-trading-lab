#!/usr/bin/env bash
# First-time setup on Linux. Does not start EXIT_ONLY or LIVE, does not create authorization files.
set -euo pipefail
cd "$(dirname "$0")"
if ! command -v python3 >/dev/null; then
  echo "需要 python3" >&2
  exit 1
fi
if [[ ! -x venv/bin/python ]]; then
  python3 -m venv venv
fi
venv/bin/python -m pip install -U pip
venv/bin/python -m pip install -r requirements.txt
if [[ ! -f config.json ]]; then
  cp config.example.json config.json
  echo "已写入 config.json（run_mode=OBSERVE，暂停买入和卖出）"
else
  echo "保留已有 config.json"
fi
chmod +x start.sh stop.sh start_paper.sh stop_paper.sh start_exit_only.sh stop_exit_only.sh start_night_ops.sh stop_night_ops.sh install.sh || true
echo "依赖已安装。请按 INSTALL.md 放入 wallet.json，先停旧机器，再决定是否启动模拟或 EXIT_ONLY。"
echo "不要同时在两台机器上运行 EXIT_ONLY 或 LIVE。"
