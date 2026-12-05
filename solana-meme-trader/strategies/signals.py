"""Complete PAPER strategy signals. Independent; no forced voting."""
from __future__ import annotations

from typing import Any

import paper_config as c


def _buy(strategy_id: str, item: dict, reason: str, confidence: float, extra: dict | None = None) -> dict:
    return {
        "strategy_id": strategy_id,
        "action": "buy",
        "mint": item["mint"],
        "symbol": item.get("symbol"),
        "reason": reason,
        "confidence": confidence,
        "item": item,
        "extra": extra or {},
    }


def s0_baseline(item: dict) -> dict | None:
    """S0: original scanner score >= 65 (hard filters already inside score_pair)."""
    sc = item.get("score")
    if sc is None or sc < c.S0_MIN_SCORE:
        return None
    return _buy("S0", item, f"S0 原版评分 {sc:.1f} >= {c.S0_MIN_SCORE}", min(1.0, float(sc) / 100.0), {"score": sc})


def s1_early(item: dict) -> dict | None:
    """S1: PumpSwap new pool in age window, min liquidity, bid-dominant tape."""
    if (item.get("dex_id") or "") not in c.S1_ALLOWED_DEXS:
        return None
    age = item.get("age_minutes")
    if age is None or age < c.S1_AGE_MIN_MINUTES or age > c.S1_AGE_MAX_MINUTES:
        return None
    if item.get("liquidity_usd", 0) < c.S1_MIN_LIQUIDITY_USD:
        return None
    if item.get("buys_1h", 0) < c.S1_MIN_BUYS_1H:
        return None
    if item.get("buy_sell_ratio_1h", 0) < c.S1_MIN_BUY_SELL_RATIO:
        return None
    conf = min(1.0, 0.4 + 0.15 * (item["buy_sell_ratio_1h"] - c.S1_MIN_BUY_SELL_RATIO) + 0.1)
    return _buy(
        "S1",
        item,
        f"S1 新池 age={age:.1f}m liq={item['liquidity_usd']:.0f} buys1h={item['buys_1h']} ratio={item['buy_sell_ratio_1h']:.2f}",
        conf,
        {"age_minutes": age},
    )


def s2_breakout(item: dict, bars: list[dict] | None) -> dict | None:
    """S2: 5m close breaks lookback high with volume confirmation, not already extended.

    bars must be contemporaneous (t <= now); the caller must not pass future candles.
    """
    if item.get("liquidity_usd", 0) < c.S2_MIN_LIQUIDITY_USD:
        return None
    if not bars or len(bars) < c.S2_LOOKBACK + 1:
        return None
    window = bars[-(c.S2_LOOKBACK + 1):-1]
    last = bars[-1]
    if not window or not last:
        return None
    prior_high = max(b["h"] for b in window)
    avg_vol = sum(b["v"] for b in window) / len(window)
    if prior_high <= 0 or avg_vol <= 0:
        return None
    close = last["c"]
    if close <= prior_high:
        return None
    if last["v"] < c.S2_VOL_MULT * avg_vol:
        return None
    extension = (close - prior_high) / prior_high * 100.0
    if extension > c.S2_MAX_EXTENSION_PCT:
        return None
    conf = min(1.0, 0.5 + 0.1 * (last["v"] / avg_vol) - 0.02 * extension)
    return _buy(
        "S2",
        item,
        f"S2 突破 prior_high={prior_high:.8g} close={close:.8g} ext={extension:.2f}% volx={last['v']/avg_vol:.2f}",
        max(0.1, conf),
        {"prior_high": prior_high, "extension_pct": extension, "bar_t": last["t"]},
    )


def s3_flow(item: dict, unique_buyers: int | None, unique_source: str) -> dict | None:
    """S3: bid-dominant flow + optional unique-buyer count.

    Without GMGN, unique buyers may be a degraded estimate (flagged in unique_source).
    Wallet clustering / hold-time are recorded as unavailable when we cannot observe them.
    """
    if item.get("liquidity_usd", 0) < c.S3_MIN_LIQUIDITY_USD:
        return None
    if item.get("buys_1h", 0) < c.S3_MIN_BUYS_1H:
        return None
    if item.get("buy_sell_ratio_1h", 0) < c.S3_MIN_BUY_SELL_RATIO:
        return None
    if unique_buyers is not None and unique_buyers < 15:
        return None
    conf = min(1.0, 0.45 + 0.1 * (item["buy_sell_ratio_1h"] - c.S3_MIN_BUY_SELL_RATIO))
    return _buy(
        "S3",
        item,
        f"S3 资金流 ratio={item['buy_sell_ratio_1h']:.2f} buys={item['buys_1h']} unique={unique_buyers} src={unique_source}",
        conf,
        {"unique_buyers": unique_buyers, "unique_source": unique_source, "wallet_clustering": "unavailable_no_gmgn"},
    )


def s4_second_leg(item: dict) -> dict | None:
    """S4: previously hot (+50% 24h), pulled back 20-45% from recent burst, volume re-accelerating.

    Experimental. Uses DexScreener priceChange + volume h1 vs h6/24 as a second-leg proxy
    (no future bars). Peak is approximated from 24h change + current retrace of h1 vs implied peak.
    """
    if item.get("liquidity_usd", 0) < c.S4_MIN_LIQUIDITY_USD:
        return None
    ch24 = float(item.get("price_change_h24") or 0)
    if ch24 < c.S4_PRIOR_HOT_PCT_24H:
        return None
    # Implied peak vs now: if 24h change is +C and 1h change is -R relative to now,
    # a coarse pullback from a recent high ≈ -h1 when h1 is negative after a hot 24h.
    ch1 = float(item.get("price_change_h1") or 0)
    # pullback fraction from local high over the last hour-ish
    if ch1 >= 0:
        return None
    # If price dropped x% in 1h from a recent high, pullback ≈ -ch1/ (100+ch1) wait:
    # price_change_h1 = (now/1h_ago - 1)*100. If now is below a peak after that point we only
    # have this 1h change. Treat pullback = -ch1/100 when ch1 < 0 (drop from 1h ago, a lower bound).
    pullback = -ch1 / 100.0
    if pullback < c.S4_PULLBACK_MIN or pullback > c.S4_PULLBACK_MAX:
        return None
    v1 = float(item.get("volume_h1") or 0)
    v6 = float(item.get("volume_h6") or 0)
    avg_h1_from_h6 = (v6 / 6.0) if v6 else 0.0
    if avg_h1_from_h6 <= 0 or v1 < c.S4_VOLUME_LEG2_MULT * avg_h1_from_h6:
        return None
    conf = min(1.0, 0.4 + 0.5 * (pullback - c.S4_PULLBACK_MIN) / max(0.01, c.S4_PULLBACK_MAX - c.S4_PULLBACK_MIN))
    return _buy(
        "S4",
        item,
        f"S4 二次启动 24h={ch24:.0f}% pullback={pullback:.2f} vol1h={v1:.0f} vs avg={avg_h1_from_h6:.0f}",
        conf,
        {"pullback": pullback, "chg24": ch24},
    )


ENTRY_FNS = {
    "S0": lambda item, ctx: s0_baseline(item),
    "S1": lambda item, ctx: s1_early(item),
    "S2": lambda item, ctx: s2_breakout(item, (ctx.get("ohlcv") or {}).get(item.get("pair_address") or "")),
    "S3": lambda item, ctx: s3_flow(item, (ctx.get("unique_buyers") or {}).get(item["mint"]), ctx.get("unique_source") or "degraded"),
    "S4": lambda item, ctx: s4_second_leg(item),
}


def run_all(items: list[dict], ctx: dict | None = None) -> list[dict]:
    ctx = ctx or {}
    out = []
    for item in items:
        for sid, fn in ENTRY_FNS.items():
            try:
                sig = fn(item, ctx)
            except Exception as e:
                sig = None
                ctx.setdefault("eval_errors", []).append({"strategy": sid, "mint": item.get("mint"), "error": str(e)})
            if sig:
                out.append(sig)
    # Resonance: same mint, multiple strategies — record only, do not vote-force a trade.
    by_mint: dict[str, list[str]] = {}
    for s in out:
        by_mint.setdefault(s["mint"], []).append(s["strategy_id"])
    for s in out:
        names = by_mint.get(s["mint"]) or []
        if len(names) > 1:
            s["resonance"] = ",".join(sorted(set(names)))
            s["confidence"] = min(1.0, float(s.get("confidence") or 0) + 0.05 * (len(set(names)) - 1))
        else:
            s["resonance"] = s["strategy_id"]
    return out
