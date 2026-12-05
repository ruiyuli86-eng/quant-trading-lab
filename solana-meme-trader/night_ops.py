#!/usr/bin/env python3
"""Night autonomous ops: Python-only hourly stats, 6h/24h reviews, alerts.
Never calls an LLM. Never signs or submits transactions. Never resets paper.db.
"""
from __future__ import annotations

import json
import os
import sqlite3
import time
import traceback
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

import modes
import rpc
import trader
import heartbeat
import mark_paper_gaps
from wallet_io import public_key_str

ROOT = Path(__file__).resolve().parent
TZ = ZoneInfo("Asia/Shanghai")
OPS_DB = ROOT / "ops.db"
ALERTS = ROOT / "ALERTS.md"
HOURLY_DIR = ROOT / "ops" / "hourly"
REVIEW_DIR = ROOT / "ops" / "reviews"
TICK_SECONDS = 60
HOURLY = 3600
REVIEW_6H = 6 * 3600
REVIEW_24H = 24 * 3600


def now() -> datetime:
    return datetime.now(TZ)


def now_iso() -> str:
    return now().isoformat()


def init_ops() -> sqlite3.Connection:
    OPS_DB.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(OPS_DB)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    conn.executescript(
        """
        CREATE TABLE IF NOT EXISTS hourly_stats (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            ts TEXT NOT NULL,
            payload_json TEXT NOT NULL
        );
        CREATE TABLE IF NOT EXISTS reviews (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            ts TEXT NOT NULL,
            kind TEXT NOT NULL,
            path TEXT,
            payload_json TEXT NOT NULL
        );
        CREATE TABLE IF NOT EXISTS alerts (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            ts TEXT NOT NULL,
            kind TEXT NOT NULL,
            detail TEXT NOT NULL,
            payload_json TEXT
        );
        CREATE TABLE IF NOT EXISTS meta (
            key TEXT PRIMARY KEY,
            value TEXT
        );
        """
    )
    conn.commit()
    return conn


def _pid_alive(pidfile: Path) -> tuple[bool, str | None]:
    if not pidfile.exists():
        return False, None
    try:
        pid = pidfile.read_text().strip()
        if not pid:
            return False, None
        os.kill(int(pid), 0)
        return True, pid
    except Exception:
        return False, None


def _pgrep(pattern: str) -> list[int]:
    import subprocess

    try:
        out = subprocess.check_output(["pgrep", "-f", pattern], text=True)
        return [int(x) for x in out.split() if x.strip().isdigit()]
    except subprocess.CalledProcessError:
        return []


def process_health() -> dict:
    paper = _pgrep("/python -u paper_sim.py")
    paper_sup = _pgrep("supervisor starting paper_sim")
    daemon = _pgrep("/python -u daemon.py")
    exit_sup = _pgrep("starting daemon.py") or _pid_alive(ROOT / "exit_only_supervisor.pid")[0]
    # fallback: supervisor bash may not match that string as a process cmd
    console = _pgrep("console_app.py")
    return {
        "paper_sim_pids": paper,
        "paper_sim_alive": bool(paper),
        "paper_supervisor_alive": bool(paper_sup) or _pid_alive(ROOT / "paper_supervisor.pid")[0],
        "exit_daemon_pids": daemon,
        "exit_daemon_alive": bool(daemon),
        "exit_supervisor_alive": _pid_alive(ROOT / "exit_only_supervisor.pid")[0],
        "console_pids": console,
        "console_alive": bool(console),
    }


def live_snapshot() -> dict:
    cfg = trader.load_config()
    mode, why = modes.effective_mode(cfg)
    ok_buy, buy_why = modes.allows_live_buy(mode, cfg)
    ok_sell, sell_why = modes.allows_live_sell(mode, cfg)
    base = {
        "mode": mode,
        "mode_reason": why,
        "pause_new_buys": cfg.get("pause_new_buys"),
        "pause_new_sells": cfg.get("pause_new_sells"),
        "ok_buy": ok_buy,
        "buy_why": buy_why,
        "ok_sell": ok_sell,
        "sell_why": sell_why,
        "limits": {
            "buy_sol": cfg.get("buy_sol"),
            "min_reserve_sol": cfg.get("min_reserve_sol"),
            "max_open_positions": cfg.get("max_open_positions"),
            "daily_loss_limit_sol": cfg.get("daily_loss_limit_sol"),
        },
        "limits_issues": modes.limits_tampered(cfg),
        "live_auth_present": modes.LIVE_AUTH_FILE.exists(),
        "chain_ok": False,
    }
    try:
        owner = public_key_str()
        lamports, sol = rpc.get_sol_balance(owner)
        live = json.loads((ROOT / "positions.json").read_text())
        opens = []
        mismatches = []
        for mint, pos in (live.get("open") or {}).items():
            raw, dec = rpc.get_token_balance_raw(owner, mint)
            book = int(pos.get("remaining_amount") or 0)
            row = {
                "symbol": pos.get("symbol"),
                "mint": mint,
                "book_remaining": book,
                "chain_raw": int(raw),
                "match": int(raw) == book,
                "tp2_done": bool(pos.get("tp2_done")),
                "tp3_done": bool(pos.get("tp3_done")),
                "tp5_done": bool(pos.get("tp5_done")),
                "trailing_active": bool(pos.get("trailing_active")),
                "cost_sol": pos.get("cost_sol"),
                "avg_price_sol": pos.get("avg_price_sol"),
            }
            opens.append(row)
            if not row["match"]:
                mismatches.append(row)
        unknown = []
        jpath = ROOT / "tx_journal.json"
        if jpath.exists():
            for o in (json.loads(jpath.read_text()).get("orders") or []):
                if o.get("status") in ("UNKNOWN", "SUBMITTED"):
                    unknown.append({"intent_id": o.get("intent_id"), "status": o.get("status"), "side": o.get("side")})
        base.update({
            "owner": owner,
            "sol_balance": sol,
            "positions": opens,
            "mismatches": mismatches,
            "unknown_orders": unknown,
            "chain_ok": True,
        })
        return base
    except Exception as e:
        base["error"] = f"{type(e).__name__}: {e}"
        base["trace"] = traceback.format_exc()
        return base


def paper_snapshot() -> dict:
    path = ROOT / "paper" / "paper.db"
    if not path.exists():
        return {"available": False}
    conn = sqlite3.connect(str(path))
    conn.row_factory = sqlite3.Row
    sig = dict(conn.execute("select status, count(*) c from paper_signals group by status"))
    # sqlite row as keys? actually returns status,c
    sig = {r["status"]: r["c"] for r in conn.execute("select status, count(*) c from paper_signals group by status")}
    fills = conn.execute("select count(*) from paper_fills").fetchone()[0]
    sells = conn.execute("select count(*) from paper_fills where side='sell'").fetchone()[0]
    accounts = []
    for r in conn.execute(
        "select strategy_id, cash_sol, realized_pnl_sol, fees_sol, buys, sells, lifecycle from paper_accounts"
    ):
        accounts.append(dict(r))
    conn.close()
    marked = []
    try:
        marked = list(mark_paper_gaps.marked_fill_ids())
    except Exception:
        marked = []
    return {
        "available": True,
        "signals": sig,
        "signal_total": sum(sig.values()),
        "fills": fills,
        "sell_fills": sells,
        "accounts": accounts,
        "gap_marked_fills": len(marked),
        "note": "gap_marked_fills 为监控中断期内的模拟成交，不作为正常连续运行样本",
    }


def emit_alert(conn: sqlite3.Connection, kind: str, detail: str, payload: dict | None = None) -> None:
    ts = now_iso()
    conn.execute(
        "INSERT INTO alerts (ts, kind, detail, payload_json) VALUES (?, ?, ?, ?)",
        (ts, kind, detail, json.dumps(payload or {}, ensure_ascii=False, default=str)),
    )
    conn.commit()
    ALERTS.touch()
    block = (
        f"\n## {ts}  {kind}\n\n{detail}\n\n```json\n"
        + json.dumps(payload or {}, ensure_ascii=False, indent=2, default=str)
        + "\n```\n"
    )
    with ALERTS.open("a", encoding="utf-8") as f:
        if ALERTS.stat().st_size == 0:
            f.write("# ALERTS（重大异常，由 night_ops.py 写入，不调用 AI）\n")
        f.write(block)


def evaluate_alerts(conn: sqlite3.Connection, health: dict, live: dict) -> list[str]:
    raised = []

    def once(kind: str, detail: str, payload=None):
        # de-dupe same kind within 1 hour
        row = conn.execute(
            "SELECT ts FROM alerts WHERE kind=? ORDER BY id DESC LIMIT 1", (kind,)
        ).fetchone()
        if row:
            try:
                prev = datetime.fromisoformat(row["ts"])
                if (now() - prev).total_seconds() < 3500:
                    return
            except Exception:
                pass
        emit_alert(conn, kind, detail, payload)
        raised.append(kind)

    if not health.get("paper_sim_alive"):
        once("paper_sim_down", "paper_sim.py 未在运行（supervisor 应自动拉起）", health)
    if not health.get("exit_daemon_alive") and live.get("mode") == "EXIT_ONLY":
        once("exit_daemon_down", "EXIT_ONLY daemon.py 未在运行", health)

    # Config/mode alerts only when those keys were actually loaded.
    if "ok_buy" in live and live.get("ok_buy"):
        once("unauthorized_live_buy_enabled", "实盘买入通道被打开（EXIT_ONLY 下不应允许）", live)
    if "live_auth_present" in live and live.get("live_auth_present"):
        once("live_auth_present", "检测到 LIVE_AUTHORIZATION（未获用户明确授权不得启用 LIVE）", live)
    if live.get("limits_issues"):
        once("limits_enlarged", "实盘资金权限疑似被改大", live)
    if live.get("mode") == "LIVE":
        once("live_mode_unexpected", "运行模式变为 LIVE（启用 LIVE 仍需用户明确授权）", live)
    # Do not treat a missing key after RPC failure as pause_new_buys_off.
    if "pause_new_buys" in live and live.get("pause_new_buys") is not True:
        once("pause_new_buys_off", "pause_new_buys 不为 true", live)

    if live.get("error") and not live.get("chain_ok"):
        once("live_snapshot_error", "链上快照失败（RPC/网络），不是资金开关被关", {"error": live.get("error")})
    if live.get("chain_ok"):
        if live.get("mismatches"):
            once("position_mismatch", "链上余额与账面不一致，存在超卖风险，应暂停自动卖出并人工核对", live)
        if live.get("unknown_orders"):
            once("unknown_orders", "存在未对账的 UNKNOWN/SUBMITTED 实盘订单", live)

    beat = heartbeat.read_beat("exit_daemon")
    if beat:
        stale = heartbeat.detect_gap(beat, threshold=180)
        # If we ourselves just thawed, the daemon beat will also be stale.
        if stale and stale.get("gap_sec", 0) >= 180:
            once(
                "monitor_gap",
                f"exit_daemon 心跳空窗 {stale.get('gap_sec')}s kind={stale.get('kind')} from={stale.get('from_ts')}",
                stale,
            )
    return raised


def write_hourly(conn: sqlite3.Connection, payload: dict) -> Path:
    HOURLY_DIR.mkdir(parents=True, exist_ok=True)
    ts = now()
    path = HOURLY_DIR / f"hourly_{ts.strftime('%Y%m%d_%H%M%S')}.json"
    path.write_text(json.dumps(payload, ensure_ascii=False, indent=2, default=str))
    conn.execute("INSERT INTO hourly_stats (ts, payload_json) VALUES (?, ?)", (now_iso(), json.dumps(payload, ensure_ascii=False, default=str)))
    conn.commit()
    return path


def write_review(conn: sqlite3.Connection, kind: str, payload: dict) -> Path:
    REVIEW_DIR.mkdir(parents=True, exist_ok=True)
    ts = now()
    path = REVIEW_DIR / f"{kind}_{ts.strftime('%Y%m%d_%H%M%S')}.md"
    paper = payload.get("paper") or {}
    live = payload.get("live") or {}
    lines = [
        f"# {kind} 自动复盘（Python，未调用 AI）",
        f"",
        f"- 时间：{now_iso()} Asia/Shanghai",
        f"- 实盘模式：{live.get('mode')}  pause_buys={live.get('pause_new_buys')} pause_sells={live.get('pause_new_sells')}",
        f"- 钱包 SOL：{live.get('sol_balance')}",
        f"- 持仓：{json.dumps(live.get('positions'), ensure_ascii=False, default=str)}",
        f"- 模拟信号：{paper.get('signals')} 成交={paper.get('fills')} 卖出成交={paper.get('sell_fills')}",
        f"- 模拟账户：{json.dumps(paper.get('accounts'), ensure_ascii=False, default=str)}",
        f"- 进程：{json.dumps(payload.get('health'), ensure_ascii=False)}",
        f"- 模拟中断标记成交数：{paper.get('gap_marked_fills')}（不作为正常连续运行样本）",
        f"- 说明：数字均为当时快照；无平仓则净收益可能为 0。本文件不虚构收益。",
        f"- 观察重点：S2 趋势突破、S0 原版基准；S1 暂不进入实盘候选，模拟保留。",
        f"- 供 AI 复盘：本文件由 Python 定时写出，不调用模型。父代理按每 6 小时 / 每 24 小时读取后做简要或完整复盘即可，不要另建 routine。",
        f"",
    ]
    path.write_text("\n".join(lines))
    conn.execute(
        "INSERT INTO reviews (ts, kind, path, payload_json) VALUES (?, ?, ?, ?)",
        (now_iso(), kind, str(path), json.dumps(payload, ensure_ascii=False, default=str)),
    )
    conn.commit()
    return path


def _get_meta(conn, key, default="0") -> str:
    row = conn.execute("SELECT value FROM meta WHERE key=?", (key,)).fetchone()
    return row["value"] if row else default


def _set_meta(conn, key, value) -> None:
    conn.execute("INSERT INTO meta(key,value) VALUES(?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value", (key, value))
    conn.commit()


def collect() -> dict:
    health = process_health()
    try:
        live = live_snapshot()
    except Exception as e:
        live = {"error": f"{type(e).__name__}: {e}", "trace": traceback.format_exc()}
    try:
        paper = paper_snapshot()
    except Exception as e:
        paper = {"error": f"{type(e).__name__}: {e}"}
    return {"ts": now_iso(), "health": health, "live": live, "paper": paper}


def loop() -> None:
    conn = init_ops()
    last_hourly = float(_get_meta(conn, "last_hourly", "0"))
    last_6h = float(_get_meta(conn, "last_6h", "0"))
    last_24h = float(_get_meta(conn, "last_24h", "0"))
    # first cycle writes immediately
    first = True
    tracker = heartbeat.Tracker("night_ops")
    tracker.checkpoint({"phase": "start"})
    while True:
        t0 = time.time()
        try:
            gap = tracker.checkpoint({"phase": "loop"})
            payload = collect()
            if gap:
                payload["self_gap"] = gap
                emit_alert(
                    conn,
                    "monitor_gap",
                    f"night_ops 自身检测到空窗 {gap.get('gap_sec')}s kind={gap.get('kind')} from={gap.get('from_ts')}",
                    gap,
                )
            evaluate_alerts(conn, payload.get("health") or {}, payload.get("live") or {})
            if first or t0 - last_hourly >= HOURLY - 5:
                path = write_hourly(conn, payload)
                last_hourly = t0
                _set_meta(conn, "last_hourly", str(t0))
                print(f"{now_iso()} hourly {path}", flush=True)
            if first or t0 - last_6h >= REVIEW_6H - 5:
                path = write_review(conn, "review_6h", payload)
                last_6h = t0
                _set_meta(conn, "last_6h", str(t0))
                print(f"{now_iso()} review_6h {path}", flush=True)
            if first or t0 - last_24h >= REVIEW_24H - 5:
                path = write_review(conn, "review_24h", payload)
                last_24h = t0
                _set_meta(conn, "last_24h", str(t0))
                print(f"{now_iso()} review_24h {path}", flush=True)
            first = False
        except Exception:
            traceback.print_exc()
        time.sleep(max(1, TICK_SECONDS - (time.time() - t0)))


if __name__ == "__main__":
    loop()
