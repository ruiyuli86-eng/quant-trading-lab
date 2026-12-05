"""Public market discovery for Polymarket's rolling BTC 5-minute Up/Down markets.

Only unauthenticated Gamma / CLOB endpoints are used here.
"""
from __future__ import annotations

import json
import time

import requests

from .config import GAMMA, HOST

WINDOW_SECONDS = 300


def get_json(url, params=None):
    response = requests.get(url, params=params, timeout=15, allow_redirects=False)
    response.raise_for_status()
    return response.json()


def window_start(now: float | None = None) -> int:
    """Start (unix seconds) of the 5-minute window containing ``now``."""
    return int(time.time() if now is None else now) // WINDOW_SECONDS * WINDOW_SECONDS


def window_slug(start: int) -> str:
    return f"btc-updown-5m-{start}"


def _maybe_json(value):
    return json.loads(value) if isinstance(value, str) else value


def up_token(market: dict):
    """Return ``(token_id, outcomes)`` for the Up/Yes side of a Gamma market payload."""
    tokens = _maybe_json(market.get("clobTokenIds") or market.get("clob_token_ids"))
    outcomes = [str(o).lower() for o in (_maybe_json(market.get("outcomes")) or [])]
    index = 0
    for i, name in enumerate(outcomes):
        if name in {"up", "yes"}:
            index = i
            break
    return (str(tokens[index]) if tokens else None), outcomes


def best_ask(book: dict):
    prices = [float(r["price"]) for r in (book.get("asks") or []) if isinstance(r, dict) and "price" in r]
    return min(prices) if prices else None


def current_market(now: float | None = None) -> dict:
    """Describe the current window's market, including tick size, fee and book top."""
    start = window_start(now)
    slug = window_slug(start)
    payload = get_json(GAMMA, {"slug": slug})
    if not payload:
        return {"status": "window_unavailable", "slug": slug, "start": start}
    market = payload[0] if isinstance(payload, list) else payload
    token_id, outcomes = up_token(market)
    info = {
        "status": "available",
        "slug": slug,
        "start": start,
        "question": market.get("question"),
        "closed": market.get("closed"),
        "accepting_orders": market.get("acceptingOrders", market.get("accepting_orders")),
        "condition_id": market.get("conditionId") or market.get("condition_id"),
        "token_id": token_id,
        "outcomes": outcomes,
        "enable_order_book": market.get("enableOrderBook", market.get("enable_order_book")),
    }
    if token_id:
        tick = get_json(HOST + "/tick-size", {"token_id": token_id})
        fee = get_json(HOST + "/fee-rate", {"token_id": token_id})
        book = get_json(HOST + "/book", {"token_id": token_id})
        info["tick_size"] = str(tick.get("minimum_tick_size") or tick.get("tick_size") or book.get("tick_size"))
        info["min_order_size"] = str(book.get("min_order_size"))
        info["fee_rate_bps"] = fee.get("base_fee") or fee.get("fee_rate_bps") or fee
        info["neg_risk"] = get_json(HOST + "/neg-risk", {"token_id": token_id})
        info["best_ask"] = best_ask(book)
        info["book"] = {k: book.get(k) for k in ("version", "neg_risk", "tick_size", "min_order_size")}
    return info
