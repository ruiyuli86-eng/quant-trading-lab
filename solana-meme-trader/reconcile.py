#!/usr/bin/env python3
"""Read-only on-chain reconciliation of historical meme-trader fills.

Never writes to positions.json / trades.jsonl / daily_stats.json.
Results go to reconcile_results.json and positions.corrected.json.

Usage:
  venv/bin/python reconcile.py
  venv/bin/python reconcile.py --owner <YOUR_WALLET_PUBKEY>
"""
from __future__ import annotations

import argparse
import json
import os
from datetime import datetime
from decimal import Decimal
from pathlib import Path
from zoneinfo import ZoneInfo

import rpc
from amounts import avg_price_sol, lamports_to_sol, raw_to_ui
from wallet_io import WALLET_PATH, public_key_str

ROOT = Path(__file__).resolve().parent
ORIGINAL = ROOT / "original_records"
TZ = ZoneInfo("Asia/Shanghai")
SOL_MINT = "So11111111111111111111111111111111111111112"

KNOWN = [
    {
        "symbol": "FIONA",
        "side": "buy",
        "mint": "FionaDemoMint1111111111111111111111111111111",
        "signature": "SyntheticSignatureForDemoOnly",
    },
    {
        "symbol": "FIONA",
        "side": "sell",
        "mint": "FionaDemoMint1111111111111111111111111111111",
        "signature": "SyntheticSignatureForDemoOnly",
    },
    {
        "symbol": "mihao",
        "side": "buy",
        "mint": "MihaoDemoMint1111111111111111111111111111111",
        "signature": "SyntheticSignatureForDemoOnly",
    },
    {
        "symbol": "DOPE",
        "side": "buy",
        "mint": "DopeDemoMint11111111111111111111111111111111",
        "signature": "SyntheticSignatureForDemoOnly",
    },
]


def _owner(explicit: str | None) -> str:
    if explicit:
        return explicit
    if WALLET_PATH.exists():
        return public_key_str()
    owner = os.environ.get("EXPECTED_WALLET_PUBKEY", "")
    if not owner:
        raise SystemExit("pass --owner, create wallet.json, or set EXPECTED_WALLET_PUBKEY")
    return owner


def _load_json(path: Path, default):
    if not path.exists():
        return default
    return json.loads(path.read_text())


def _load_trades() -> list[dict]:
    path = ORIGINAL / "trades.jsonl"
    if not path.exists():
        path = ROOT / "trades.jsonl"
    rows = []
    if path.exists():
        for line in path.read_text().splitlines():
            if line.strip():
                rows.append(json.loads(line))
    return rows


def _ts(block_time) -> str | None:
    if not block_time:
        return None
    return datetime.fromtimestamp(int(block_time), tz=TZ).isoformat()


def _trade_for(sig: str, trades: list[dict]) -> dict | None:
    for t in trades:
        if t.get("tx") == sig:
            return t
    return None


def reconcile_one(item: dict, owner: str, trades: list[dict], decimals: int) -> dict:
    sig = item["signature"]
    mint = item["mint"]
    side = item["side"]
    recorded = _trade_for(sig, trades)
    out: dict = {
        "symbol": item["symbol"],
        "side": side,
        "mint": mint,
        "signature": sig,
        "decimals": decimals,
        "recorded": recorded,
        "on_chain": None,
        "checks": {},
        "errors": [],
        "notes": [],
    }
    try:
        tx = rpc.get_transaction(sig)
    except Exception as e:
        out["errors"].append(f"getTransaction failed: {e}")
        return out
    if not tx:
        out["errors"].append("getTransaction returned empty (RPC has no record yet)")
        return out
    input_mint = SOL_MINT if side == "buy" else mint
    output_mint = mint if side == "buy" else SOL_MINT
    try:
        settlement = rpc.parse_swap_settlement(tx, owner, input_mint, output_mint)
    except Exception as e:
        out["errors"].append(f"parse_swap_settlement failed: {e}")
        settlement = {"fee_lamports": (tx.get("meta") or {}).get("fee")}
    settlement["block_time_shanghai"] = _ts(tx.get("blockTime"))
    settlement["slot"] = tx.get("slot")
    out["on_chain"] = settlement

    in_raw = int(settlement.get("in_amount_raw") or 0)
    out_raw = int(settlement.get("out_amount_raw") or 0)
    fee = int(settlement.get("fee_lamports") or 0)

    if side == "buy":
        cost_sol = lamports_to_sol(in_raw) if in_raw else Decimal(0)
        ui_tokens = raw_to_ui(out_raw, decimals) if out_raw else Decimal(0)
        computed_avg = float(avg_price_sol(cost_sol, out_raw, decimals)) if out_raw else None
        rent = int(settlement.get("ata_rent_lamports") or 0)
        out["computed"] = {
            "cost_sol": float(cost_sol),
            "tokens_raw": out_raw,
            "tokens_ui": float(ui_tokens),
            "avg_price_sol": computed_avg,
            "fee_lamports": fee,
            "fee_sol": float(lamports_to_sol(fee)),
            "ata_rent_lamports": rent,
            "ata_rent_sol": float(lamports_to_sol(rent)),
            "net_sol_delta_lamports": settlement.get("sol_delta_lamports"),
            "notes": "cost_sol is swap input excluding tx fee and ATA rent",
        }
        if recorded:
            rec_avg = recorded.get("avg_price_sol")
            rec_tokens = recorded.get("tokens")
            rec_sol = recorded.get("sol")
            out["checks"]["tokens_raw_match"] = rec_tokens == out_raw
            if rec_sol is not None and in_raw:
                # allow fee/rent difference vs recorded 0.1
                out["checks"]["cost_sol_recorded"] = rec_sol
                out["checks"]["cost_sol_on_chain"] = float(cost_sol)
            if rec_avg and computed_avg:
                ratio = float(Decimal(str(rec_avg)) / Decimal(str(computed_avg))) if computed_avg else None
                out["checks"]["recorded_avg_vs_correct"] = rec_avg
                out["checks"]["correct_avg"] = computed_avg
                out["checks"]["avg_ratio_recorded_over_correct"] = ratio
                if ratio is not None and (ratio < 0.1 or ratio > 10):
                    out["notes"].append(
                        f"recorded avg_price_sol is off by ~{ratio:.0e}x — classic raw-as-ui precision bug"
                    )
    else:
        sol_out = lamports_to_sol(out_raw) if out_raw else Decimal(0)
        net = settlement.get("sol_delta_lamports")
        net_sol = lamports_to_sol(net) if net is not None else None
        ui_sold = raw_to_ui(in_raw, decimals) if in_raw else Decimal(0)
        out["computed"] = {
            "tokens_sold_raw": in_raw,
            "tokens_sold_ui": float(ui_sold),
            "sol_out_gross_minus_or_plus_fee": float(sol_out),
            "net_wallet_sol_delta": float(net_sol) if net_sol is not None else None,
            "fee_lamports": fee,
            "fee_sol": float(lamports_to_sol(fee)),
        }
        if recorded:
            out["checks"]["recorded_tokens"] = recorded.get("tokens")
            out["checks"]["on_chain_tokens"] = in_raw
            out["checks"]["tokens_raw_match"] = recorded.get("tokens") == in_raw
            out["checks"]["recorded_sol"] = recorded.get("sol")
            out["checks"]["recorded_pnl_sol"] = recorded.get("pnl_sol")
            out["checks"]["recorded_reasons"] = recorded.get("reasons")
            # Recompute PnL vs original cost 0.1 / original amount from the buy trade
            buy = next((t for t in trades if t.get("mint") == mint and t.get("side") == "buy"), None)
            if buy and buy.get("tokens"):
                orig = int(buy["tokens"])
                # Use on-chain cost if possible, else recorded 0.1
                cost = None
                buy_sig = buy.get("tx")
                # allocated cost uses original entry cost
                rec_cost = float(buy.get("sol") or 0.1)
                allocated = rec_cost * (in_raw / orig) if orig else 0
                net_credit = float(net_sol) if net_sol is not None else float(sol_out)
                out["computed"]["allocated_cost_sol"] = allocated
                out["computed"]["pnl_sol_vs_recorded_cost"] = net_credit - allocated
    return out


def current_inventory(owner: str, positions: dict) -> dict:
    _lamports, sol = rpc.get_sol_balance(owner)
    rows = []
    for mint, pos in (positions.get("open") or {}).items():
        decimals = rpc.get_mint_decimals(mint)
        raw, dec2 = rpc.get_token_balance_raw(owner, mint)
        recorded_raw = int(pos.get("remaining_amount") or 0)
        recorded_dec = pos.get("decimals")
        sane_avg = None
        try:
            expected_avg = float(avg_price_sol(pos["cost_sol"], int(pos["original_amount"]), decimals))
            stored = float(pos.get("avg_price_sol") or 0)
            sane_avg = {
                "stored": stored,
                "expected_from_cost_and_original": expected_avg,
                "match": abs(stored - expected_avg) / expected_avg < 1e-9 if expected_avg else stored == 0,
            }
        except Exception as e:
            sane_avg = {"error": str(e)}
        rows.append(
            {
                "symbol": pos.get("symbol"),
                "mint": mint,
                "on_chain_raw": raw,
                "on_chain_ui": float(raw_to_ui(raw, decimals)),
                "on_chain_decimals": decimals,
                "token_account_decimals": dec2,
                "recorded_remaining_raw": recorded_raw,
                "recorded_decimals": recorded_dec,
                "balance_match": raw == recorded_raw,
                "avg_price_check": sane_avg,
                "tp2_done": pos.get("tp2_done"),
                "tp3_done": pos.get("tp3_done"),
                "tp5_done": pos.get("tp5_done"),
                "trailing_active": pos.get("trailing_active"),
                "status": pos.get("status"),
                "entry_tx": pos.get("entry_tx"),
            }
        )
    return {"sol_balance": sol, "sol_lamports": _lamports, "positions": rows}


def build_corrected_positions(live: dict, inventory: dict, reports: list[dict]) -> dict:
    """Produce a corrected snapshot. Does not overwrite the live file."""
    import copy

    data = copy.deepcopy(live)
    by_mint = {r["mint"]: r for r in inventory.get("positions") or []}
    buy_by_mint = {}
    sell_by_mint = {}
    for r in reports:
        if r.get("side") == "buy" and r.get("computed"):
            buy_by_mint[r["mint"]] = r
        if r.get("side") == "sell" and r.get("computed"):
            sell_by_mint[r["mint"]] = r
    data.setdefault("correction_notes", [])
    for mint, pos in list((data.get("open") or {}).items()):
        inv = by_mint.get(mint) or {}
        buy = buy_by_mint.get(mint)
        if buy and buy.get("computed", {}).get("avg_price_sol"):
            pos["avg_price_sol_corrected"] = buy["computed"]["avg_price_sol"]
            pos["cost_sol_on_chain"] = buy["computed"]["cost_sol"]
            pos["fee_lamports_entry"] = buy["computed"]["fee_lamports"]
            # Keep stored avg if it already matches; otherwise record the correct one.
            stored = float(pos.get("avg_price_sol") or 0)
            correct = float(buy["computed"]["avg_price_sol"])
            if stored <= 0 or abs(stored - correct) / correct > 1e-6:
                pos["avg_price_sol_was"] = stored
                pos["avg_price_sol"] = correct
                data["correction_notes"].append(f"{pos.get('symbol')}: avg_price_sol corrected {stored} -> {correct}")
        if inv:
            pos["decimals"] = inv["on_chain_decimals"]
            pos["remaining_amount"] = inv["on_chain_raw"]
            pos["on_chain_balance_match_before"] = inv["balance_match"]
        # FIONA: 90% was sold in error; leftover tail must NOT reactivate trailing
        # (that would immediately stop out near breakeven). Flags stay false.
        if mint in sell_by_mint and not (pos.get("tp2_done") or pos.get("trailing_active")):
            data["correction_notes"].append(
                f"{pos.get('symbol')}: historical tp2/tp3/tp5 sell occurred, but leftover tail keeps "
                f"tp flags false and trailing_active false so a 25% trail does not immediately fire."
            )
        if pos.get("remaining_amount") == 0:
            pos["status"] = "closed"
    data["corrected_at"] = datetime.now(TZ).isoformat()
    data["source"] = "positions.corrected.json — live positions.json was not overwritten"
    return data


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description="On-chain fill reconciliation (read-only)")
    parser.add_argument("--owner", default=None, help="Wallet pubkey (default: local wallet or known hot wallet)")
    args = parser.parse_args(argv)
    owner = _owner(args.owner)
    trades = _load_trades()
    live_positions = _load_json(ROOT / "positions.json", {"open": {}})
    original_positions = _load_json(ORIGINAL / "positions.json", live_positions)

    reports = []
    decimals_cache: dict[str, int] = {}
    for item in KNOWN:
        mint = item["mint"]
        if mint not in decimals_cache:
            try:
                decimals_cache[mint] = rpc.get_mint_decimals(mint)
            except Exception as e:
                reports.append({**item, "errors": [f"get_mint_decimals failed: {e}"]})
                continue
        reports.append(reconcile_one(item, owner, trades, decimals_cache[mint]))

    try:
        inventory = current_inventory(owner, live_positions)
        inv_error = None
    except Exception as e:
        inventory = {}
        inv_error = str(e)

    result = {
        "owner": owner,
        "generated_at": datetime.now(TZ).isoformat(),
        "timezone": "Asia/Shanghai",
        "trades_source": str(ORIGINAL / "trades.jsonl"),
        "positions_source_live": str(ROOT / "positions.json"),
        "positions_source_original": str(ORIGINAL / "positions.json"),
        "fills": reports,
        "current_inventory": inventory,
        "inventory_error": inv_error,
        "warnings": [
            "Original trades.jsonl / positions.json were not modified.",
            "Use positions.corrected.json for the suggested corrected book.",
        ],
    }
    out_path = ROOT / "reconcile_results.json"
    out_path.write_text(json.dumps(result, ensure_ascii=False, indent=2))
    corrected = build_corrected_positions(live_positions or original_positions, inventory, reports)
    corr_path = ROOT / "positions.corrected.json"
    corr_path.write_text(json.dumps(corrected, ensure_ascii=False, indent=2))

    print(f"owner={owner}")
    print(f"wrote {out_path}")
    print(f"wrote {corr_path}")
    for r in reports:
        err = f" ERRORS={r.get('errors')}" if r.get("errors") else ""
        comp = r.get("computed") or {}
        print(
            f"- {r.get('symbol')} {r.get('side')} sig={r.get('signature')[:8]}... "
            f"computed={ {k: comp[k] for k in list(comp)[:6]} }{err}"
        )
    if inventory.get("positions"):
        print(f"SOL balance={inventory.get('sol_balance')}")
        for p in inventory["positions"]:
            print(
                f"  {p['symbol']}: chain_raw={p['on_chain_raw']} recorded={p['recorded_remaining_raw']} "
                f"match={p['balance_match']} avg={p.get('avg_price_check')}"
            )
    return 0 if all(not r.get("errors") for r in reports) and not inv_error else 1


if __name__ == "__main__":
    raise SystemExit(main())
