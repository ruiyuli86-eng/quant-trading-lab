#!/usr/bin/env python3
"""Read-only preflight / resume reconcile before EXIT_ONLY work. Never signs or submits."""
from __future__ import annotations

import json
import os
import sys
import traceback
from pathlib import Path

import modes
import rpc
import trader
from wallet_io import public_key_str

ROOT = Path(__file__).resolve().parent
# Public key of your hot wallet, supplied via env so no address is committed.
EXPECTED_OWNER = os.environ.get("EXPECTED_WALLET_PUBKEY", "")


def run_preflight() -> dict:
    """Return a report. Never raises on RPC failure; puts those in errors."""
    issues: list[str] = []
    errors: list[str] = []
    opens_report: list[dict] = []
    sol_balance = None
    owner = None
    try:
        cfg = trader.load_config()
        mode, why = modes.effective_mode(cfg)
        ok_buy, buy_why = modes.allows_live_buy(mode, cfg)
        ok_sell, sell_why = modes.allows_live_sell(mode, cfg)
    except Exception as e:
        return {
            "ok": False,
            "issues": [f"failed to load config/mode: {type(e).__name__}: {e}"],
            "errors": [traceback.format_exc()],
            "mismatch": False,
        }

    if mode != modes.EXIT_ONLY:
        issues.append(f"effective mode is {mode} ({why}), not EXIT_ONLY")
    if not modes.EXIT_ONLY_AUTH_FILE.exists():
        issues.append("missing EXIT_ONLY_AUTHORIZATION")
    if modes.LIVE_AUTH_FILE.exists():
        issues.append("LIVE_AUTHORIZATION unexpectedly present; refusing to start EXIT_ONLY daemon")
    if not cfg.get("pause_new_buys", True):
        issues.append("pause_new_buys is not true")
    if cfg.get("pause_new_sells", True):
        issues.append("pause_new_sells is true; auto exits cannot sell")
    if ok_buy:
        issues.append(f"live buys unexpectedly allowed: {buy_why}")
    if not ok_sell:
        issues.append(f"live sells not allowed: {sell_why}")
    issues.extend(modes.limits_tampered(cfg))

    try:
        owner = public_key_str()
        if owner != EXPECTED_OWNER:
            issues.append(f"wallet pubkey mismatch (expected configured hot wallet)")
        lamports, sol_balance = rpc.get_sol_balance(owner)
        live = json.loads((ROOT / "positions.json").read_text())
        opens = live.get("open") or {}
        for mint, pos in opens.items():
            symbol = pos.get("symbol")
            book = int(pos.get("remaining_amount") or 0)
            raw, dec = rpc.get_token_balance_raw(owner, mint)
            row = {
                "symbol": symbol,
                "mint": mint,
                "book_remaining": book,
                "chain_raw": int(raw),
                "match": int(raw) == book,
            }
            opens_report.append(row)
            if int(raw) != book:
                issues.append(
                    f"{symbol} balance mismatch chain_raw={raw} book={book} (refuse auto-sell to avoid oversell)"
                )
    except Exception as e:
        errors.append(f"{type(e).__name__}: {e}")

    try:
        import wallet_lease

        lease = wallet_lease.load_lease()
        inst_exists = wallet_lease.instance_path().exists()
        inst = wallet_lease.get_instance_id(create=False) if inst_exists else None
        check_wallet = owner or EXPECTED_OWNER
        if lease and inst and wallet_lease.is_foreign(lease, inst):
            ok_to, why_to = wallet_lease.takeover_is_valid(lease, check_wallet)
            if lease.get("status") != "released" and not ok_to:
                issues.append(
                    "foreign wallet lease held by another instance; stop the old machine first "
                    f"(host={lease.get('hostname')} status={lease.get('status')} packaged={lease.get('packaged')}): {why_to}"
                )
        elif lease and inst and lease.get("status") == "held" and lease.get("wallet") and owner and lease.get("wallet") != owner:
            issues.append("wallet lease pubkey mismatch")
    except Exception as e:
        issues.append(f"wallet lease check failed: {type(e).__name__}: {e}")

    mismatch = any("balance mismatch" in i for i in issues)
    report = {
        "ok": not issues and not errors,
        "mode": mode,
        "pause_new_buys": cfg.get("pause_new_buys"),
        "pause_new_sells": cfg.get("pause_new_sells"),
        "ok_buy": ok_buy,
        "ok_sell": ok_sell,
        "issues": issues,
        "errors": errors,
        "mismatch": mismatch,
        "owner_ok": owner == EXPECTED_OWNER if owner else False,
        "sol_balance": sol_balance,
        "positions": opens_report,
        "safe_to_auto_sell": (not mismatch) and (not issues) and (not errors) and ok_sell,
    }
    return report


def main() -> int:
    trader.setup_logging()
    report = run_preflight()
    print(json.dumps({k: report[k] for k in report if k != "owner"}, ensure_ascii=False))
    if report["issues"] or report["errors"]:
        print("PREFLIGHT FAIL", file=sys.stderr)
        return 1
    print("PREFLIGHT OK")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
