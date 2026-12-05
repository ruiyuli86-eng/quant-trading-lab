"""Dry run: discover the current window, build an UNSIGNED limit order, prove the gate blocks posting.

    python -m polymarket_btc5m.dry_run

Prints the prepared order (no secrets) and always ends with ``NO TRADE``.
"""
from __future__ import annotations

import json

from .market import current_market
from .transport import LivePostBlocked, post_signed_order, prepare_limit_order, sanitize


def choose_price_and_size(market: dict) -> tuple[float, float]:
    """Cap-safe resting bid: <= 0.40 and one tick below the best ask; at least min size."""
    tick = float(market["tick_size"])
    size = max(2.0, float(market.get("min_order_size") or 0) or 2.0)
    price = 0.40
    if market.get("best_ask"):
        price = min(0.40, max(tick, round(float(market["best_ask"]) - tick, 8)))
    return price, size


def fee_rate_from(market: dict) -> float:
    raw = market.get("fee_rate_bps")
    if isinstance(raw, dict):
        raw = raw.get("base_fee") or raw.get("fee_rate_bps") or raw.get("feeRateBps")
    try:
        if raw is None:
            return 0.0
        return float(raw) / 10000.0 if float(raw) > 1 else float(raw)
    except (TypeError, ValueError):
        return 0.0


def main() -> int:
    market = current_market()
    result = {"decision": "NO TRADE", "submitted": False, "market": market}
    if market.get("status") != "available" or not market.get("token_id") or not market.get("tick_size"):
        print(json.dumps(result, ensure_ascii=False, indent=2, default=str))
        print("NO TRADE")
        return 1
    price, size = choose_price_and_size(market)
    fee_rate = fee_rate_from(market)
    book = dict(market.get("book") or {})
    book.setdefault("neg_risk", market.get("neg_risk") if isinstance(market.get("neg_risk"), bool) else False)
    prepared = prepare_limit_order(
        token_id=market["token_id"],
        side="BUY",
        price=price,
        size=size,
        tick_size=market["tick_size"],
        book=book,
        fee_rate=fee_rate,
        official_profile=False,
        signer="0x" + "1" * 40,  # placeholder: dry run never signs
        funder="0x" + "2" * 40,
    )
    try:
        post_signed_order(("0x" + "0" * 40, "x", "x", "x"), prepared, confirm_live=False)
        blocked = None
    except (LivePostBlocked, ValueError) as error:
        blocked = f"{type(error).__name__}: {error}"
    result.update(
        {
            "prepare_params": {"side": "BUY", "price": price, "size": size, "fee_rate": fee_rate},
            "prepared": sanitize(prepared),
            "post_attempt_without_confirm": blocked,
        }
    )
    print(json.dumps(result, ensure_ascii=False, indent=2, default=str))
    print("NO TRADE")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
