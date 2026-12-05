"""Quote-driven PAPER execution. No keypairs, no sendTransaction, no future prices.

A fill is recorded only from a Jupiter quote obtained at (or after) signal time
in the same cycle. If the quote fails, the signal is 'failed' / rejected — never
a synthetic price.
"""
from __future__ import annotations

from datetime import datetime
from typing import Callable
from zoneinfo import ZoneInfo

import paper_config as cfg
import paper_account
import paper_db
from amounts import avg_price_sol, lamports_to_sol
from fees import estimate_buy_fees, estimate_sell_fees

TZ = ZoneInfo("Asia/Shanghai")
SOL_MINT = cfg.SOL_MINT

QuoteFn = Callable[[str, str, int], dict]


def _now() -> str:
    return datetime.now(TZ).isoformat()


def _now_unix() -> float:
    return datetime.now(TZ).timestamp()


def _impact(q: dict) -> float | None:
    try:
        v = q.get("priceImpactPct")
        return float(v) if v is not None and v != "" else None
    except (TypeError, ValueError):
        return None


def execute_buy(
    conn,
    strategy_id: str,
    *,
    mint: str,
    symbol: str,
    decimals: int,
    exit_profile: str,
    signal_reason: str,
    quote_fn: QuoteFn,
    confidence: float = 0.0,
    resonance: str = "",
    variant: str | None = None,
    payload: dict | None = None,
) -> dict:
    signal_ts = _now()
    signal_unix = _now_unix()
    ok, why, acct = paper_account.can_open(conn, strategy_id)
    base = {
        "strategy_id": strategy_id,
        "variant": variant or exit_profile,
        "mint": mint,
        "symbol": symbol,
        "side": "buy",
        "action": "buy",
        "signal_ts": signal_ts,
        "confidence": confidence,
        "resonance": resonance,
        "reason": signal_reason,
        "payload": payload or {},
    }
    if not ok:
        sid = paper_db.insert_signal(conn, {**base, "status": "rejected", "reject_stage": why})
        return {"status": "rejected", "reason": why, "signal_id": sid}

    amount = int(round(cfg.BUY_SOL * 1_000_000_000))
    try:
        quote = quote_fn(SOL_MINT, mint, amount)
    except Exception as e:
        sid = paper_db.insert_signal(conn, {**base, "status": "failed", "reject_stage": "quote", "reason": f"报价失败: {type(e).__name__}: {e}"})
        return {"status": "failed", "reason": f"quote: {e}", "signal_id": sid}

    quote_ts = _now()
    delay_ms = ( _now_unix() - signal_unix ) * 1000
    out_raw = int(quote.get("outAmount") or 0)
    if out_raw <= 0 or decimals is None:
        sid = paper_db.insert_signal(conn, {**base, "status": "failed", "reject_stage": "quote", "reason": "报价 outAmount 无效", "quote_ts": quote_ts, "quoted_out_raw": out_raw, "exec_delay_ms": delay_ms})
        return {"status": "failed", "reason": "invalid outAmount", "signal_id": sid}

    fee_est = estimate_buy_fees(amount, priority_fee_lamports=cfg.PRIORITY_FEE_LAMPORTS, max_tx_fee_lamports=cfg.MAX_TX_FEE_LAMPORTS, rent_buffer_lamports=0, include_ata_rent=True)
    # Cost basis is the SOL input; fees (priority + base + ata rent estimate) are extra cash drag.
    fee_sol = float(lamports_to_sol(fee_est.base_fee_lamports + fee_est.priority_fee_lamports + fee_est.ata_rent_lamports))
    cost_sol = cfg.BUY_SOL
    try:
        avg = float(avg_price_sol(cost_sol, out_raw, int(decimals)))
    except Exception as e:
        sid = paper_db.insert_signal(conn, {**base, "status": "failed", "reject_stage": "precision", "reason": str(e), "quote_ts": quote_ts})
        return {"status": "failed", "reason": str(e), "signal_id": sid}

    # Cash check including fees
    if float(acct["cash_sol"]) + 1e-12 < cost_sol + fee_sol + cfg.MIN_RESERVE_SOL:
        sid = paper_db.insert_signal(conn, {**base, "status": "rejected", "reject_stage": "insufficient_after_fees", "reason": "含费用后余额不足", "quote_ts": quote_ts, "fee_estimate_sol": fee_sol})
        return {"status": "rejected", "reason": "insufficient_after_fees", "signal_id": sid}

    sig_id = paper_db.insert_signal(conn, {
        **base, "status": "filled", "quote_ts": quote_ts, "exec_delay_ms": delay_ms,
        "quoted_in_raw": amount, "quoted_out_raw": out_raw, "price_impact_pct": _impact(quote),
        "fee_estimate_sol": fee_sol, "priority_fee_lamports": cfg.PRIORITY_FEE_LAMPORTS,
        "ata_rent_lamports": cfg.ATA_RENT_LAMPORTS,
    })
    pos_id = paper_account.apply_buy(
        conn, strategy_id, mint=mint, symbol=symbol, tokens_raw=out_raw, decimals=int(decimals),
        cost_sol=cost_sol, fees_sol=fee_sol, signal_id=sig_id, exit_profile=exit_profile,
        entry_ts=quote_ts, avg_price_sol=avg, payload={"quote_endpoint": quote.get("_endpoint")},
    )
    paper_db.insert_fill(conn, {
        "strategy_id": strategy_id, "signal_id": sig_id, "side": "buy", "mint": mint, "symbol": symbol,
        "in_amount_raw": amount, "out_amount_raw": out_raw, "in_sol": cost_sol, "out_sol": 0,
        "fee_sol": fee_sol, "ata_rent_sol": float(lamports_to_sol(cfg.ATA_RENT_LAMPORTS)),
        "priority_fee_sol": float(lamports_to_sol(cfg.PRIORITY_FEE_LAMPORTS)),
        "price_impact_pct": _impact(quote), "avg_price_sol": avg, "pnl_sol": 0,
        "quote_source": quote.get("_endpoint") or "jupiter", "signal_ts": signal_ts, "quote_ts": quote_ts,
        "fill_ts": quote_ts, "exec_delay_ms": delay_ms,
        "payload": {"note": "paper fill at contemporaneous Jupiter quote; not an on-chain settlement", "pos_id": pos_id},
    })
    return {"status": "filled", "signal_id": sig_id, "pos_id": pos_id, "avg_price_sol": avg, "tokens_raw": out_raw, "fee_sol": fee_sol, "exec_delay_ms": delay_ms}


def execute_sell(
    conn,
    strategy_id: str,
    pos: dict,
    *,
    amount_raw: int,
    reasons: list[str],
    close_all: bool,
    quote_fn: QuoteFn,
) -> dict:
    signal_ts = _now()
    signal_unix = _now_unix()
    mint = pos["mint"]
    amount_raw = min(int(amount_raw), int(pos["remaining_amount_raw"]))
    base = {
        "strategy_id": strategy_id, "variant": pos.get("exit_profile"), "mint": mint,
        "symbol": pos.get("symbol"), "side": "sell", "action": "sell", "signal_ts": signal_ts,
        "reason": ",".join(reasons),
    }
    if amount_raw <= 0:
        sid = paper_db.insert_signal(conn, {**base, "status": "rejected", "reject_stage": "zero_amount", "reason": "卖出数量为 0"})
        return {"status": "rejected", "reason": "zero_amount", "signal_id": sid}
    try:
        quote = quote_fn(mint, SOL_MINT, amount_raw)
    except Exception as e:
        sid = paper_db.insert_signal(conn, {**base, "status": "failed", "reject_stage": "quote", "reason": f"卖出报价失败: {type(e).__name__}: {e}"})
        return {"status": "failed", "reason": f"quote: {e}", "signal_id": sid}
    quote_ts = _now()
    delay_ms = (_now_unix() - signal_unix) * 1000
    out_lamports = int(quote.get("outAmount") or 0)
    if out_lamports <= 0:
        sid = paper_db.insert_signal(conn, {**base, "status": "failed", "reject_stage": "quote", "reason": "卖出报价 outAmount 无效", "quote_ts": quote_ts})
        return {"status": "failed", "reason": "invalid outAmount", "signal_id": sid}
    fee_est = estimate_sell_fees(priority_fee_lamports=cfg.PRIORITY_FEE_LAMPORTS, max_tx_fee_lamports=cfg.MAX_TX_FEE_LAMPORTS)
    fee_sol = float(lamports_to_sol(fee_est.base_fee_lamports + fee_est.priority_fee_lamports))
    proceeds = float(lamports_to_sol(out_lamports))
    sig_id = paper_db.insert_signal(conn, {
        **base, "status": "filled", "quote_ts": quote_ts, "exec_delay_ms": delay_ms,
        "quoted_in_raw": amount_raw, "quoted_out_raw": out_lamports, "price_impact_pct": _impact(quote),
        "fee_estimate_sol": fee_sol,
    })
    applied = paper_account.apply_sell(
        conn, strategy_id, pos, sold_raw=amount_raw, proceeds_sol=proceeds, fees_sol=fee_sol,
        reasons=reasons, close_all=close_all, fill_ts=quote_ts,
    )
    paper_db.insert_fill(conn, {
        "strategy_id": strategy_id, "signal_id": sig_id, "side": "sell", "mint": mint, "symbol": pos.get("symbol"),
        "in_amount_raw": amount_raw, "out_amount_raw": out_lamports, "in_sol": 0, "out_sol": proceeds,
        "fee_sol": fee_sol, "priority_fee_sol": float(lamports_to_sol(cfg.PRIORITY_FEE_LAMPORTS)),
        "price_impact_pct": _impact(quote), "pnl_sol": applied["pnl_sol"],
        "quote_source": quote.get("_endpoint") or "jupiter", "signal_ts": signal_ts, "quote_ts": quote_ts,
        "fill_ts": quote_ts, "exec_delay_ms": delay_ms,
        "payload": {"reasons": reasons, "note": "paper fill at contemporaneous Jupiter quote"},
    })
    return {"status": "filled", "signal_id": sig_id, "pnl_sol": applied["pnl_sol"], "proceeds_sol": proceeds, "fee_sol": fee_sol}
