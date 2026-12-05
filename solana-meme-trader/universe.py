"""Build a PAPER market universe from DexScreener (+ optional Gecko new pools)."""
from __future__ import annotations

import time
from typing import Any

import datasources
import paper_config as cfg
import scanner

ALLOWED = ("pumpswap", "raydium", "meteora")


def _age_minutes(pair: dict, now: float) -> float | None:
    created = pair.get("pairCreatedAt")
    if not created:
        return None
    try:
        ms = float(created)
        if ms > 1e12:
            ms /= 1000.0
        return max(0.0, (now - ms) / 60.0)
    except (TypeError, ValueError):
        return None


def pair_to_item(p: dict, now: float) -> dict | None:
    if (p.get("chainId") or "solana") not in ("solana",):
        if p.get("chainId") and p.get("chainId") != "solana":
            return None
    dex = (p.get("dexId") or "").lower()
    base = p.get("baseToken") or {}
    mint = base.get("address")
    if not mint:
        return None
    t = p.get("txns") or {}
    t1 = t.get("h1") or {}
    t24 = t.get("h24") or {}
    pc = p.get("priceChange") or {}
    vol = p.get("volume") or {}
    liq = float((p.get("liquidity") or {}).get("usd") or 0)
    item = {
        "mint": mint,
        "symbol": base.get("symbol") or "",
        "name": base.get("name") or "",
        "dex_id": dex,
        "pair_address": p.get("pairAddress") or "",
        "url": p.get("url") or "",
        "liquidity_usd": liq,
        "fdv": float(p.get("fdv") or 0),
        "price_usd": float(p.get("priceUsd") or 0),
        "price_native": float(p.get("priceNative") or 0),
        "quote_mint": scanner.quote_mint_of_pair(p),
        "volume_h1": float(vol.get("h1") or 0),
        "volume_h6": float(vol.get("h6") or 0),
        "volume_h24": float(vol.get("h24") or 0),
        "price_change_m5": float(pc.get("m5") or 0),
        "price_change_h1": float(pc.get("h1") or 0),
        "price_change_h24": float(pc.get("h24") or 0),
        "buys_1h": int(t1.get("buys") or 0),
        "sells_1h": int(t1.get("sells") or 0),
        "txns_24h": int(t24.get("buys") or 0) + int(t24.get("sells") or 0),
        "age_minutes": _age_minutes(p, now),
        "pair": p,
        "fetched_at": now,
        "score": scanner.score_pair(p, now),
    }
    b, s = item["buys_1h"], item["sells_1h"]
    item["buy_sell_ratio_1h"] = (b / s) if s else (float(b) if b else 0.0)
    return item


def collect(now: float | None = None, max_mints: int = 40) -> list[dict]:
    """Pull a modest universe under public rate limits. Errors become empty lists, not fake rows."""
    now = now if now is not None else time.time()
    mints: list[str] = []
    seen: set[str] = set()
    pairs_by_mint: dict[str, dict] = {}

    def add_pair(p: dict) -> None:
        if not isinstance(p, dict):
            return
        if p.get("chainId") and p.get("chainId") != "solana":
            return
        if (p.get("dexId") or "").lower() not in ALLOWED:
            return
        item_mint = ((p.get("baseToken") or {}).get("address"))
        if not item_mint or item_mint in seen and item_mint in pairs_by_mint:
            # keep higher liq
            if item_mint in pairs_by_mint:
                old = float((pairs_by_mint[item_mint].get("liquidity") or {}).get("usd") or 0)
                new = float((p.get("liquidity") or {}).get("usd") or 0)
                if new > old:
                    pairs_by_mint[item_mint] = p
            return
        seen.add(item_mint)
        pairs_by_mint[item_mint] = p
        mints.append(item_mint)

    for q in ("pumpswap", "SOL"):
        try:
            for p in datasources.dexscreener_search(q):
                add_pair(p)
        except Exception:
            continue

    for path in ("token-boosts/latest/v1", "token-profiles/latest/v1"):
        try:
            rows = datasources.dexscreener_feed(path)
        except Exception:
            rows = []
        addrs = [x.get("tokenAddress") for x in rows if isinstance(x, dict) and x.get("chainId") == "solana"]
        addrs = [a for a in addrs if a and a not in pairs_by_mint]
        for i in range(0, min(len(addrs), 30), 30):
            try:
                for p in datasources.dexscreener_tokens(addrs[i:i+30]):
                    add_pair(p)
            except Exception:
                continue

    items = []
    for p in pairs_by_mint.values():
        it = pair_to_item(p, now)
        if it:
            items.append(it)
    items.sort(key=lambda x: (-(x.get("score") or 0), -x["liquidity_usd"]))
    return items[:max_mints]


def buy_sell_ratio(item: dict) -> float:
    return float(item.get("buy_sell_ratio_1h") or 0)
