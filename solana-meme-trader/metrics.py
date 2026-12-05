"""Leaderboard metrics: win rate, profit factor, max drawdown, hold time, costs, fails."""
from __future__ import annotations

from datetime import datetime
from zoneinfo import ZoneInfo

import paper_config as cfg
import paper_db

TZ = ZoneInfo("Asia/Shanghai")


def _parse_ts(ts: str | None) -> datetime | None:
    if not ts:
        return None
    try:
        return datetime.fromisoformat(ts)
    except Exception:
        return None


def compute(conn, strategy_id: str, marks: dict[str, float] | None = None) -> dict:
    acct = conn.execute("SELECT * FROM paper_accounts WHERE strategy_id=?", (strategy_id,)).fetchone()
    if not acct:
        return {}
    acct = dict(acct)
    opens = paper_db.rows(conn, "SELECT * FROM paper_positions WHERE strategy_id=? AND status='open'", (strategy_id,))
    closed = paper_db.rows(conn, "SELECT * FROM paper_positions WHERE strategy_id=? AND status='closed'", (strategy_id,))
    fills = paper_db.rows(conn, "SELECT * FROM paper_fills WHERE strategy_id=? ORDER BY id", (strategy_id,))
    sigs = paper_db.rows(conn, "SELECT status, reject_stage, reason FROM paper_signals WHERE strategy_id=?", (strategy_id,))
    marks = marks or {}

    unreal = 0.0
    for p in opens:
        mid = marks.get(p["mint"], float(p.get("last_price_sol") or 0))
        rem = int(p.get("remaining_amount_raw") or 0)
        dec = int(p.get("decimals") or 0)
        ui = rem / (10 ** dec) if dec >= 0 and rem else 0.0
        cost = float(p.get("remaining_cost_sol") or 0)
        unreal += mid * ui - cost

    cash = float(acct["cash_sol"])
    equity = cash + sum(
        (marks.get(p["mint"], float(p.get("last_price_sol") or 0)) * (int(p["remaining_amount_raw"]) / (10 ** int(p["decimals"] or 0))))
        for p in opens
        if p.get("decimals") is not None
    )
    # Prefer marking via remaining cost + unreal
    equity = cash + (unreal + sum(float(p.get("remaining_cost_sol") or 0) for p in opens))

    sell_fills = [f for f in fills if f.get("side") == "sell"]
    wins = [f for f in sell_fills if float(f.get("pnl_sol") or 0) > 0]
    losses = [f for f in sell_fills if float(f.get("pnl_sol") or 0) < 0]
    gross_win = sum(float(f["pnl_sol"]) for f in wins)
    gross_loss = abs(sum(float(f["pnl_sol"]) for f in losses))
    pf = (gross_win / gross_loss) if gross_loss > 0 else (float("inf") if gross_win > 0 else 0.0)
    win_rate = (len(wins) / len(sell_fills)) if sell_fills else None

    holds = []
    for p in closed:
        a, b = _parse_ts(p.get("entry_ts")), _parse_ts(p.get("exit_ts"))
        if a and b:
            holds.append((b - a).total_seconds() / 60.0)
    avg_hold = sum(holds) / len(holds) if holds else None

    eq_rows = paper_db.rows(conn, "SELECT equity_sol FROM paper_equity WHERE strategy_id=? ORDER BY id", (strategy_id,))
    peak = cfg.INITIAL_SOL
    max_dd = 0.0
    for r in eq_rows:
        e = float(r["equity_sol"])
        peak = max(peak, e)
        max_dd = max(max_dd, peak - e)
    # include current
    peak = max(peak, equity)
    max_dd = max(max_dd, peak - equity)

    n_sig = len(sigs)
    n_rej_risk = sum(1 for s in sigs if s.get("status") == "rejected")
    n_fail = sum(1 for s in sigs if s.get("status") == "failed")
    n_filled = sum(1 for s in sigs if s.get("status") == "filled")
    fail_rate = (n_fail / (n_fail + n_filled)) if (n_fail + n_filled) else None
    reasons: dict[str, int] = {}
    for s in sigs:
        if s.get("status") in ("rejected", "failed"):
            key = s.get("reject_stage") or s.get("reason") or "unknown"
            reasons[key] = reasons.get(key, 0) + 1

    return {
        "strategy_id": strategy_id,
        "name": acct.get("name"),
        "lifecycle": acct.get("lifecycle"),
        "variant": acct.get("variant"),
        "initial_sol": float(acct["initial_sol"]),
        "cash_sol": cash,
        "available_sol": cash - cfg.MIN_RESERVE_SOL,
        "equity_sol": equity,
        "realized_pnl_sol": float(acct.get("realized_pnl_sol") or 0),
        "unrealized_pnl_sol": unreal,
        "fees_sol": float(acct.get("fees_sol") or 0),
        "win_rate": win_rate,
        "profit_factor": pf if pf != float("inf") else None,
        "profit_factor_infinite": pf == float("inf"),
        "max_drawdown_sol": max_dd,
        "avg_hold_minutes": avg_hold,
        "open_positions": len(opens),
        "closed_positions": len(closed),
        "sell_fills": len(sell_fills),
        "buys": int(acct.get("buys") or 0),
        "sells": int(acct.get("sells") or 0),
        "signals": n_sig,
        "rejected": n_rej_risk,
        "failed": n_fail,
        "filled": n_filled,
        "fail_rate": fail_rate,
        "reject_reasons": reasons,
        "circuit_breaker": bool(acct.get("circuit_breaker")),
        "daily_realized_pnl_sol": float(acct.get("daily_realized_pnl_sol") or 0),
    }


def leaderboard(conn, marks: dict[str, float] | None = None) -> list[dict]:
    ids = [r["strategy_id"] for r in paper_db.rows(conn, "SELECT strategy_id FROM paper_accounts ORDER BY strategy_id")]
    rows = [compute(conn, sid, marks) for sid in ids]
    rows.sort(key=lambda r: (r.get("realized_pnl_sol") or 0) + (r.get("unrealized_pnl_sol") or 0), reverse=True)
    return rows
