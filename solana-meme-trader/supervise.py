#!/usr/bin/env python3
"""Tiny restart loop for Windows/Linux start scripts. No trading logic."""
from __future__ import annotations

import argparse
import subprocess
import sys
import time
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

TZ = ZoneInfo("Asia/Shanghai")
ROOT = Path(__file__).resolve().parent


def now() -> str:
    return datetime.now(TZ).strftime("%Y-%m-%d %H:%M:%S %Z")


def python_exe() -> Path:
    if sys.platform == "win32":
        cand = ROOT / "venv" / "Scripts" / "python.exe"
    else:
        cand = ROOT / "venv" / "bin" / "python"
    return cand if cand.exists() else Path(sys.executable)


def main(argv=None) -> int:
    p = argparse.ArgumentParser()
    p.add_argument("--run", required=True, help="python script to run, relative to project root")
    p.add_argument("--preflight", default=None)
    p.add_argument("--log", required=True)
    p.add_argument("--restart-sec", type=float, default=5.0)
    p.add_argument("--preflight-retry-sec", type=float, default=30.0)
    p.add_argument("--stop-exit", type=int, action="append", default=[])
    args = p.parse_args(argv)
    py = str(python_exe())
    log_path = ROOT / args.log
    log_path.parent.mkdir(parents=True, exist_ok=True)

    def log(msg: str) -> None:
        line = f"{now()} {msg}\n"
        with log_path.open("a", encoding="utf-8") as f:
            f.write(line)

    while True:
        if args.preflight:
            log(f"supervisor preflight {args.preflight}")
            pf = subprocess.run([py, "-u", args.preflight], cwd=str(ROOT))
            if pf.returncode != 0:
                log(f"preflight failed code={pf.returncode}; not starting, retry in {args.preflight_retry_sec}s")
                time.sleep(args.preflight_retry_sec)
                continue
        log(f"starting {args.run}")
        proc = subprocess.run([py, "-u", args.run], cwd=str(ROOT))
        code = proc.returncode
        log(f"{args.run} exited code={code}")
        if code in set(args.stop_exit):
            log(f"stop-exit {code}; supervisor will not retry")
            return code
        time.sleep(args.restart_sec)


if __name__ == "__main__":
    raise SystemExit(main())
