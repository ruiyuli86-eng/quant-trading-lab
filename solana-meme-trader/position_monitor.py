"""Independent position-monitor loop. Never signs or submits transactions.

Prices and RPC calls use short timeouts so a hung DexScreener/RugCheck/quote
request cannot stall take-profit / stop-loss inspection. In OBSERVE (the
default) this loop only records a snapshot under observe/ and the database.
"""
from __future__ import annotations

import json
import logging
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

import exposure
import modes
import risk
import rpc
import trader
from amounts import raw_to_ui

TZ = ZoneInfo("Asia/Shanghai")
ROOT = Path(__file__).resolve().parent
log = logging.getLogger("trader.monitor")


def _now() -> str:
    return datetime.now(TZ).isoformat()


def inspect_positions(timeout_s: float = 8.0, dry_run: bool = False) -> dict:
    """Read-only inspection of the live (or dry-run) book.

    Does not flip TP flags, does not sell, does not write live JSON.
    """
    cfg = trader.load_config()
    mode = trader.current_mode(cfg)
    pos_data = trader.load_positions(dry_run)
    opens = trader.open_positions(pos_data)
    daily = trader.load_daily(dry_run)
    snapshot = {
        "at": _now(),
        "timezone": "Asia/Shanghai",
        "mode": mode,
        "pause_new_buys": bool(cfg.get("pause_new_buys")),
        "pause_new_sells": bool(cfg.get("pause_new_sells")),
        "positions": [],
        "would_exit": [],
    }
    for mint, pos in opens.items():
        row = {
            "symbol": pos.get("symbol"),
            "mint": mint,
            "remaining_amount": pos.get("remaining_amount"),
            "decimals": pos.get("decimals"),
            "avg_price_sol": pos.get("avg_price_sol"),
            "tp2_done": bool(pos.get("tp2_done")),
            "tp3_done": bool(pos.get("tp3_done")),
            "tp5_done": bool(pos.get("tp5_done")),
            "trailing_active": bool(pos.get("trailing_active")),
        }
        try:
            price_sol, price_usd, info = trader.price_in_sol(mint)
        except Exception as e:
            row["price_error"] = f"{type(e).__name__}: {e}"
            price_sol, price_usd, info = 0.0, 0.0, None
        row["price_sol"] = price_sol
        row["price_usd"] = price_usd
        row["price_source"] = (info or {}).get("price_sol_source")
        if price_sol > 0 and pos.get("avg_price_sol"):
            plan = risk.plan_exits(
                avg_price=float(pos["avg_price_sol"]),
                peak_price=float(pos.get("peak_price_sol") or 0),
                current_price=price_sol,
                original_amount=int(pos["original_amount"]),
                remaining_amount=int(pos.get("remaining_amount") or 0),
                tp2_done=bool(pos.get("tp2_done")),
                tp3_done=bool(pos.get("tp3_done")),
                tp5_done=bool(pos.get("tp5_done")),
                trailing_active=bool(pos.get("trailing_active")),
            )
            row["multiple"] = plan.multiple
            row["sl_price_sol"] = plan.sl_price
            if plan.sells:
                reasons = [s.reason for s in plan.sells]
                row["would_exit"] = reasons
                snapshot["would_exit"].append({"symbol": pos.get("symbol"), "mint": mint, "reasons": reasons})
        snapshot["positions"].append(row)

    snap_path = ROOT / "observe" / "monitor_snapshot.json"
    snap_path.parent.mkdir(parents=True, exist_ok=True)
    snap_path.write_text(json.dumps(snapshot, ensure_ascii=False, indent=2))
    try:
        import db as dbmod
        with dbmod.session() as conn:
            dbmod.upsert_health(conn, "position_monitor", True, latency_ms=None)
            for item in snapshot["would_exit"]:
                dbmod.record_risk_event(conn, "would_exit", json.dumps(item, ensure_ascii=False), item)
    except Exception:
        log.exception("monitor db write failed")
    return snapshot


def check_once() -> dict:
    """Entry used by the scheduler / engine. Never places an order."""
    trader.setup_logging()
    cfg = trader.load_config()
    mode = trader.current_mode(cfg)
    allowed, why = modes.allows_live_sell(mode, cfg)
    snapshot = inspect_positions()
    if not allowed:
        log.info("持仓监控完成 mode=%s 不执行卖出 (%s) would_exit=%s", mode, why, snapshot.get("would_exit"))
        return snapshot
    # Even if a future authorized EXIT_ONLY is enabled, this module still does not
    # sell on its own — selling stays in trader._execute_sells after acceptance.
    log.info("持仓监控完成 mode=%s (sell path not invoked from monitor)", mode)
    return snapshot
