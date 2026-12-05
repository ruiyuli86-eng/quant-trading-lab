"""Independent virtual accounts. Simulation only; never touches live wallet or live JSON."""
from __future__ import annotations

import json
from datetime import datetime
from typing import Any
from zoneinfo import ZoneInfo

import paper_config as cfg
import paper_db
import risk

TZ = ZoneInfo("Asia/Shanghai")


def _now() -> str:
    return datetime.now(TZ).isoformat()


def today() -> str:
    return datetime.now(TZ).strftime("%Y-%m-%d")


def get_account(conn, strategy_id: str) -> dict:
    row = conn.execute("SELECT * FROM paper_accounts WHERE strategy_id = ?", (strategy_id,)).fetchone()
    if not row:
        raise KeyError(strategy_id)
    rec = dict(row)
    if rec.get("daily_date") != today():
        rec["daily_date"] = today()
        rec["daily_realized_pnl_sol"] = 0.0
        rec["circuit_breaker"] = 0
        conn.execute(
            "UPDATE paper_accounts SET daily_date=?, daily_realized_pnl_sol=0, circuit_breaker=0, updated_at=? WHERE strategy_id=?",
            (rec["daily_date"], _now(), strategy_id),
        )
    rec["circuit_breaker"] = int(bool(risk.circuit_breaker_on(float(rec.get("daily_realized_pnl_sol") or 0), cfg.DAILY_LOSS_LIMIT_SOL)))
    return rec


def open_positions(conn, strategy_id: str) -> list[dict]:
    return paper_db.rows(conn, "SELECT * FROM paper_positions WHERE strategy_id=? AND status='open'", (strategy_id,))


def available_sol(acct: dict) -> float:
    return float(acct["cash_sol"]) - cfg.MIN_RESERVE_SOL - float(acct.get("reserved_sol") or 0)


def can_open(conn, strategy_id: str) -> tuple[bool, str, dict]:
    acct = get_account(conn, strategy_id)
    opens = open_positions(conn, strategy_id)
    ok, reason = risk.can_open_position(
        sol_balance=float(acct["cash_sol"]) - float(acct.get("reserved_sol") or 0),
        buy_sol=cfg.BUY_SOL,
        min_reserve_sol=cfg.MIN_RESERVE_SOL,
        open_count=len(opens),
        max_open_positions=cfg.MAX_OPEN_POSITIONS,
        realized_pnl_sol=float(acct.get("daily_realized_pnl_sol") or 0),
        daily_loss_limit_sol=cfg.DAILY_LOSS_LIMIT_SOL,
    )
    acct["open_count"] = len(opens)
    acct["available_sol"] = available_sol(acct)
    return ok, reason, acct


def apply_buy(conn, strategy_id: str, *, mint: str, symbol: str, tokens_raw: int, decimals: int,
              cost_sol: float, fees_sol: float, signal_id: int | None, exit_profile: str,
              entry_ts: str, avg_price_sol: float, payload: dict | None = None) -> int:
    acct = get_account(conn, strategy_id)
    spend = float(cost_sol) + float(fees_sol)
    if float(acct["cash_sol"]) + 1e-12 < spend + cfg.MIN_RESERVE_SOL:
        raise RuntimeError("insufficient virtual cash")
    cash = float(acct["cash_sol"]) - spend
    conn.execute(
        """UPDATE paper_accounts SET cash_sol=?, fees_sol=fees_sol+?, buys=buys+1, updated_at=? WHERE strategy_id=?""",
        (cash, fees_sol, _now(), strategy_id),
    )
    cur = conn.execute(
        """
        INSERT INTO paper_positions (
            strategy_id, mint, symbol, status, decimals, original_amount_raw, remaining_amount_raw,
            cost_sol, remaining_cost_sol, avg_price_sol, entry_ts, peak_price_sol, last_price_sol,
            last_mark_ts, exit_profile, entry_signal_id, payload_json
        ) VALUES (?,?,?,'open',?,?,?,?,?,?,?,?,?,?,?,?,?)
        """,
        (
            strategy_id, mint, symbol, decimals, tokens_raw, tokens_raw, cost_sol, cost_sol,
            avg_price_sol, entry_ts, avg_price_sol, avg_price_sol, entry_ts, exit_profile, signal_id,
            json.dumps(payload or {}, ensure_ascii=False, default=str),
        ),
    )
    return int(cur.lastrowid)


def apply_sell(conn, strategy_id: str, pos: dict, *, sold_raw: int, proceeds_sol: float, fees_sol: float,
               reasons: list[str], close_all: bool, fill_ts: str) -> dict:
    remaining = int(pos["remaining_amount_raw"]) - int(sold_raw)
    allocated = risk.allocated_cost_sol(float(pos["cost_sol"]), int(pos["original_amount_raw"]), int(sold_raw))
    pnl = float(proceeds_sol) - allocated - float(fees_sol)
    leftover_cost = max(0.0, float(pos.get("remaining_cost_sol") or 0) - allocated)
    status = "closed" if (close_all or remaining <= 0) else "open"
    conn.execute(
        """
        UPDATE paper_positions SET remaining_amount_raw=?, remaining_cost_sol=?, status=?, exit_ts=CASE WHEN ?= 'closed' THEN ? ELSE exit_ts END,
            payload_json=? WHERE id=?
        """,
        (max(0, remaining), leftover_cost, status, status, fill_ts,
         json.dumps({**(json.loads(pos["payload_json"]) if pos.get("payload_json") else {}), "last_sell_reasons": reasons}, ensure_ascii=False),
         pos["id"]),
    )
    acct = get_account(conn, strategy_id)
    cash = float(acct["cash_sol"]) + float(proceeds_sol) - float(fees_sol)
    daily = float(acct.get("daily_realized_pnl_sol") or 0) + pnl
    realized = float(acct.get("realized_pnl_sol") or 0) + pnl
    cb = 1 if risk.circuit_breaker_on(daily, cfg.DAILY_LOSS_LIMIT_SOL) else 0
    conn.execute(
        """UPDATE paper_accounts SET cash_sol=?, realized_pnl_sol=?, daily_realized_pnl_sol=?, fees_sol=fees_sol+?,
           sells=sells+1, circuit_breaker=?, updated_at=? WHERE strategy_id=?""",
        (cash, realized, daily, fees_sol, cb, _now(), strategy_id),
    )
    return {"pnl_sol": pnl, "allocated_cost_sol": allocated, "remaining": max(0, remaining), "status": status, "circuit_breaker": cb}


def snapshot_equity(conn, strategy_id: str, equity: float, unrealized: float) -> None:
    acct = get_account(conn, strategy_id)
    # max equity so far
    row = conn.execute("SELECT MAX(equity_sol) AS m FROM paper_equity WHERE strategy_id=?", (strategy_id,)).fetchone()
    peak = float(row["m"] if row and row["m"] is not None else cfg.INITIAL_SOL)
    peak = max(peak, equity)
    dd = peak - equity
    conn.execute(
        "INSERT INTO paper_equity (strategy_id, ts, cash_sol, equity_sol, unrealized_sol, drawdown_sol) VALUES (?,?,?,?,?,?)",
        (strategy_id, _now(), float(acct["cash_sol"]), equity, unrealized, dd),
    )
