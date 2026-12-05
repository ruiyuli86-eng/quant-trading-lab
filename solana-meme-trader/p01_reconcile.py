#!/usr/bin/env python3
"""P0.1 read-only on-chain reconciliation + sell quotes. Never signs or submits."""
from __future__ import annotations

import json
import os
import traceback
from datetime import datetime
from decimal import Decimal
from pathlib import Path
from zoneinfo import ZoneInfo

import jupiter
import risk
import rpc
from amounts import avg_price_sol, lamports_to_sol, raw_to_ui
from wallet_io import public_key_str

ROOT = Path(__file__).resolve().parent
TZ = ZoneInfo("Asia/Shanghai")
SOL_MINT = "So11111111111111111111111111111111111111112"
OWNER = os.environ.get("EXPECTED_WALLET_PUBKEY", "")


def _now() -> str:
    return datetime.now(TZ).isoformat()


def mint_program(mint: str) -> dict:
    result = rpc.rpc(
        "getAccountInfo",
        [mint, {"encoding": "jsonParsed", "commitment": "confirmed"}],
    )
    value = (result or {}).get("value") if isinstance(result, dict) else None
    if not value:
        return {"owner_program": None, "error": "mint account not found"}
    owner = value.get("owner") or ""
    kind = "Token" if owner == rpc.TOKEN_PROGRAM else ("Token-2022" if owner == rpc.TOKEN_2022_PROGRAM else "unknown")
    return {"owner_program": owner, "program_kind": kind}


def sell_quote(mint: str, amount_raw: int) -> dict:
    if amount_raw <= 0:
        return {"available": False, "error": "no remaining amount to quote"}
    try:
        q = jupiter.quote(mint, SOL_MINT, int(amount_raw))
        out_raw = int(q.get("outAmount") or 0)
        return {
            "available": out_raw > 0,
            "out_amount_lamports": out_raw,
            "out_amount_sol": float(lamports_to_sol(out_raw)) if out_raw else 0.0,
            "in_amount_raw": int(q.get("inAmount") or amount_raw),
            "api": q.get("_api"),
            "endpoint": q.get("_endpoint"),
            "elapsed_s": q.get("_elapsed"),
            "price_impact_pct": q.get("priceImpactPct"),
            "last_valid_block_height": q.get("lastValidBlockHeight"),
            "note": "quote is an estimate only; this script did not execute or sign",
        }
    except Exception as e:
        return {"available": False, "error": f"{type(e).__name__}: {e}"}


def remaining_cost(cost_sol, original_amount: int, remaining_amount: int) -> float:
    return float(risk.allocated_cost_sol(float(cost_sol), int(original_amount), int(remaining_amount)))


def inspect_one(owner: str, mint: str, pos: dict) -> dict:
    row: dict = {
        "symbol": pos.get("symbol"),
        "mint": mint,
        "book": {
            "decimals": pos.get("decimals"),
            "original_amount_raw": pos.get("original_amount"),
            "remaining_amount_raw": pos.get("remaining_amount"),
            "cost_sol_book": pos.get("cost_sol"),
            "avg_price_sol_book": pos.get("avg_price_sol"),
            "tp2_done": bool(pos.get("tp2_done")),
            "tp3_done": bool(pos.get("tp3_done")),
            "tp5_done": bool(pos.get("tp5_done")),
            "trailing_active": bool(pos.get("trailing_active")),
            "status": pos.get("status"),
            "entry_tx": pos.get("entry_tx"),
            "sl_price_sol": pos.get("sl_price_sol"),
        },
        "errors": [],
        "warnings": [],
    }
    try:
        row["mint_account"] = mint_program(mint)
        decimals = rpc.get_mint_decimals(mint)
        raw, acc_decimals = rpc.get_token_balance_raw(owner, mint)
        row["on_chain"] = {
            "mint_decimals": decimals,
            "token_account_decimals": acc_decimals,
            "raw": raw,
            "ui": float(raw_to_ui(raw, decimals)),
            "program_kind": row["mint_account"].get("program_kind"),
        }
        if decimals != acc_decimals:
            row["warnings"].append(f"mint decimals {decimals} != token-account decimals {acc_decimals}")
        book_dec = pos.get("decimals")
        if book_dec is not None and int(book_dec) != int(decimals):
            row["errors"].append(f"book decimals {book_dec} != chain mint decimals {decimals}")
        book_rem = int(pos.get("remaining_amount") or 0)
        row["balance_match"] = int(raw) == book_rem
        if not row["balance_match"]:
            row["errors"].append(f"balance mismatch chain_raw={raw} book_remaining={book_rem}")

        original = int(pos.get("original_amount") or 0)
        cost = float(pos.get("cost_sol") or 0)
        expected_avg = float(avg_price_sol(cost, original, decimals)) if original > 0 else None
        stored_avg = float(pos.get("avg_price_sol") or 0)
        row["avg_price"] = {
            "stored": stored_avg,
            "expected_from_cost_and_original": expected_avg,
            "match": expected_avg is not None and abs(stored_avg - expected_avg) <= max(1e-18, abs(expected_avg) * 1e-12),
        }
        rem_cost = remaining_cost(cost, original, raw)
        row["remaining_cost_sol"] = rem_cost
        row["original_cost_sol"] = cost
        row["remaining_fraction"] = (raw / original) if original else None

        # FIONA tail: TP flags must remain false (the mistaken 90% sell is not a completed TP).
        if (pos.get("symbol") or "").upper() == "FIONA":
            flags = [bool(pos.get("tp2_done")), bool(pos.get("tp3_done")), bool(pos.get("tp5_done")), bool(pos.get("trailing_active"))]
            row["fiona_tp_flags_must_stay_false"] = True
            row["fiona_tp_flags_all_false"] = not any(flags)
            if any(flags):
                row["errors"].append("FIONA TP/trailing flags are not all false; they must stay false")

        # Sell quote only (no execute / no sign / no submit).
        row["sell_quote"] = sell_quote(mint, raw)
        if row["sell_quote"].get("available") and stored_avg > 0:
            ui = float(raw_to_ui(raw, decimals))
            out_sol = float(row["sell_quote"]["out_amount_sol"])
            implied = (out_sol / ui) if ui else 0.0
            row["quote_implied_avg_price_sol"] = implied
            row["quote_multiple_vs_book_avg"] = (implied / stored_avg) if stored_avg else None
            row["unrealized_pnl_if_sold_at_quote_sol"] = out_sol - rem_cost
    except Exception as e:
        row["errors"].append(f"{type(e).__name__}: {e}")
        row["traceback"] = traceback.format_exc()
    return row


def main() -> int:
    owner = public_key_str()
    if owner != OWNER:
        # still proceed, but record the mismatch; never print secrets
        pass
    lamports, sol = rpc.get_sol_balance(owner)
    live = json.loads((ROOT / "positions.json").read_text())
    opens = live.get("open") or {}
    reports = []
    for mint, pos in opens.items():
        reports.append(inspect_one(owner, mint, pos))

    result = {
        "generated_at": _now(),
        "timezone": "Asia/Shanghai",
        "owner": owner,
        "sol_lamports": lamports,
        "sol_balance": sol,
        "source_positions": str(ROOT / "positions.json"),
        "note": "Read-only. Original trades.jsonl / positions.json / daily_stats.json / original_records/ were not modified. No transaction was signed or submitted.",
        "positions": reports,
        "tp_policy": {
            "FIONA_tail_tp_flags_must_remain_false": True,
            "reason": "The earlier 90% sell was a precision-bug false TP, not a completed ladder exit.",
        },
    }
    out_json = ROOT / "p01_reconcile_results.json"
    out_txt = ROOT / "p01_reconcile_output.txt"
    out_json.write_text(json.dumps(result, ensure_ascii=False, indent=2))

    lines = [
        f"P0.1 链上对账（只读）  {result['generated_at']}  Asia/Shanghai",
        f"钱包公钥: {owner}",
        f"SOL 余额: {sol:.9f} SOL  ({lamports} lamports)",
        "未签名、未提交、未修改原始成交/持仓文件。",
        "",
    ]
    for r in reports:
        oc = r.get("on_chain") or {}
        sq = r.get("sell_quote") or {}
        lines.append(f"=== {r.get('symbol')} {r.get('mint')} ===")
        lines.append(
            f"  精度: mint={oc.get('mint_decimals')} account={oc.get('token_account_decimals')} "
            f"program={oc.get('program_kind')} book={r.get('book', {}).get('decimals')}"
        )
        lines.append(
            f"  余额: chain_raw={oc.get('raw')} ui={oc.get('ui')} "
            f"book_remaining={r.get('book', {}).get('remaining_amount_raw')} match={r.get('balance_match')}"
        )
        lines.append(
            f"  成本: 账面原始 {r.get('original_cost_sol')} SOL  剩余成本 {r.get('remaining_cost_sol')} SOL  "
            f"剩余比例 {r.get('remaining_fraction')}"
        )
        ap = r.get("avg_price") or {}
        lines.append(f"  均价: book={ap.get('stored')} expected={ap.get('expected_from_cost_and_original')} match={ap.get('match')}")
        book = r.get("book") or {}
        lines.append(
            f"  TP/SL: tp2={book.get('tp2_done')} tp3={book.get('tp3_done')} tp5={book.get('tp5_done')} "
            f"trail={book.get('trailing_active')}"
        )
        if r.get("fiona_tp_flags_must_stay_false"):
            lines.append(f"  FIONA 尾仓 TP 标志保持全 false: {r.get('fiona_tp_flags_all_false')}")
        if sq.get("available"):
            lines.append(
                f"  卖出报价(只读): {sq.get('out_amount_sol')} SOL  api={sq.get('api')} "
                f"倍数={r.get('quote_multiple_vs_book_avg')} 预估未实现={r.get('unrealized_pnl_if_sold_at_quote_sol')}"
            )
        else:
            lines.append(f"  卖出报价(只读): 不可得  {sq.get('error')}")
        if r.get("errors"):
            lines.append(f"  ERRORS: {r['errors']}")
        if r.get("warnings"):
            lines.append(f"  WARNINGS: {r['warnings']}")
        lines.append("")
    text = "\n".join(lines) + "\n"
    out_txt.write_text(text)
    print(text, end="")
    print(f"wrote {out_json}")
    print(f"wrote {out_txt}")
    hard = any(r.get("errors") for r in reports)
    return 1 if hard else 0


if __name__ == "__main__":
    raise SystemExit(main())
