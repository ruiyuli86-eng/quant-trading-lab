"""DexScreener + RugCheck scoring for Solana meme live trader."""
from __future__ import annotations

import json
import time
from pathlib import Path
from typing import Any

import requests

ROOT = Path(__file__).resolve().parent
HEADERS = {"User-Agent": "Mozilla/5.0 meme-trader/1.0"}
ALLOWED_DEXS = ("pumpswap", "raydium", "meteora")


def http_get_json(url: str, timeout: int = 20) -> Any:
    r = requests.get(url, headers=HEADERS, timeout=timeout)
    r.raise_for_status()
    return r.json()


def score_pair(p: dict, now: float | None = None) -> float | None:
    """Return score, or None if hard filters fail."""
    now = now if now is not None else time.time()
    liq = (p.get("liquidity") or {}).get("usd", 0) or 0
    fdv = p.get("fdv") or 0
    v24 = (p.get("volume") or {}).get("h24", 0) or 0
    t = p.get("txns") or {}
    t24 = t.get("h24", {}) or {}
    t1 = t.get("h1", {}) or {}
    n24 = (t24.get("buys", 0) or 0) + (t24.get("sells", 0) or 0)
    b = t1.get("buys", 0) or 0
    s = t1.get("sells", 0) or 0
    if not (liq >= 20000 and 5e4 <= fdv <= 5e6 and v24 >= 25000 and n24 >= 200 and b > s):
        return None
    sc = min(30, 30 * liq / 100000)
    ratio = fdv / liq if liq else 999
    sc += 20 if ratio <= 5 else 14 if ratio <= 10 else 8 if ratio <= 20 else 2
    br = b / max(s, 1)
    sc += min(20, 20 * (br - 1) / 1 + 4) if br > 1 else 0
    n1 = b + s
    sc += min(15, 15 * n1 / 150)
    age = (now * 1000 - (p.get("pairCreatedAt") or now * 1000)) / 3.6e6
    sc += 15 if age >= 24 else 10 if age >= 6 else 5 if age >= 1 else 0
    pc = p.get("priceChange") or {}
    if (pc.get("h24") or 0) < -80:
        sc -= 25
    if abs(pc.get("h1") or 0) > 150:
        sc -= 10
    return sc


SOL_MINT = "So11111111111111111111111111111111111111112"
USDC_MINT = "EPjFWdd5AufqSSqeM2qN1xzybapC8G4wEGGkZwyTDt1v"
USDT_MINT = "Es9vMFrzaCERmJfrF4H2FYD4KCoNkY11McCe8BenwNYB"


def quote_mint_of_pair(pair: dict | None) -> str:
    if not pair:
        return ""
    return ((pair.get("quoteToken") or {}).get("address") or "").strip()


def price_sol_from_pair(pair: dict | None, sol_usd: float = 0.0) -> tuple[float, str]:
    """Return (price_in_sol, source). Never treat a non-SOL priceNative as SOL.

    If the quote token is SOL, priceNative is used. If the quote is USDC/USDT
    (or only a USD price is available), convert via sol_usd. Otherwise reject.
    """
    if not pair:
        return 0.0, "missing_pair"
    quote = quote_mint_of_pair(pair)
    try:
        price_native = float(pair.get("priceNative") or 0)
    except (TypeError, ValueError):
        price_native = 0.0
    try:
        price_usd = float(pair.get("priceUsd") or 0)
    except (TypeError, ValueError):
        price_usd = 0.0
    if quote == SOL_MINT:
        if price_native > 0:
            return price_native, "sol_native"
        if price_usd > 0 and sol_usd > 0:
            return price_usd / sol_usd, "usd_converted"
        return 0.0, "sol_quote_missing_price"
    # Non-SOL quote: priceNative is NOT a SOL price.
    if quote in (USDC_MINT, USDT_MINT) or (not quote and price_usd > 0):
        if price_usd > 0 and sol_usd > 0:
            return price_usd / sol_usd, "usd_converted"
        return 0.0, "non_sol_quote_no_conversion"
    if price_usd > 0 and sol_usd > 0:
        return price_usd / sol_usd, "usd_converted"
    return 0.0, "rejected_non_sol_quote"


def rugcheck_ok(mint: str, dex_id: str = "") -> tuple[bool, str]:
    """Fail-closed: any transport, timeout, or schema problem refuses the buy."""
    try:
        rc = http_get_json(f"https://api.rugcheck.xyz/v1/tokens/{mint}/report")
    except Exception as e:
        return False, f"RugCheck 不可用，拒绝开仓: {type(e).__name__}: {e}"
    if not isinstance(rc, dict):
        return False, "RugCheck 返回格式异常，拒绝开仓"
    if "mintAuthority" not in rc or "freezeAuthority" not in rc:
        return False, "RugCheck 缺少 mint/freeze 权限字段，拒绝开仓"
    if "topHolders" not in rc or not isinstance(rc.get("topHolders"), list):
        return False, "RugCheck 缺少 topHolders，拒绝开仓"
    mint_auth = rc.get("mintAuthority")
    freeze = rc.get("freezeAuthority")
    try:
        top10 = sum(float(h.get("pct", 0) or 0) for h in (rc.get("topHolders") or [])[:10])
    except (TypeError, ValueError):
        return False, "RugCheck topHolders 格式异常，拒绝开仓"
    markets = rc.get("markets")
    if markets is not None and not isinstance(markets, list):
        return False, "RugCheck markets 格式异常，拒绝开仓"
    try:
        lp = max([float(x.get("lpLockedPct", 0) or 0) for x in (markets or [])] or [0])
    except (TypeError, ValueError):
        return False, "RugCheck lpLockedPct 格式异常，拒绝开仓"
    all_risks = rc.get("risks")
    if all_risks is None:
        all_risks = []
    if not isinstance(all_risks, list):
        return False, "RugCheck risks 格式异常，拒绝开仓"
    danger_risks = [r.get("name", "") for r in all_risks if isinstance(r, dict) and r.get("level") == "danger"]
    lp_risks = [
        r.get("name", "")
        for r in all_risks
        if isinstance(r, dict)
        and "lp" in (r.get("name") or "").lower()
        and any(k in (r.get("name") or "").lower() for k in ("unlock", "not lock", "low"))
    ]
    is_pumpswap = (dex_id or "").lower() == "pumpswap"
    lp_fail = bool(lp_risks) or (not is_pumpswap and lp < 50)
    if mint_auth or freeze or top10 > 30 or danger_risks or lp_fail:
        return False, "RugCheck 未通过"
    lp_note = f"LP锁/烧 {lp:.0f}%" if lp >= 50 else "PumpSwap池(无LP高危)"
    return True, f"RugCheck: Mint/Freeze已放弃, Top10 {top10:.1f}%, {lp_note}, 无高危"


def load_alerted(path: Path) -> dict:
    try:
        return json.loads(path.read_text())
    except Exception:
        return {}


def save_alerted(path: Path, alerted: dict) -> None:
    path.write_text(json.dumps(alerted))


def fetch_candidates(
    min_score: float = 65,
    exclude_mints: set[str] | None = None,
    alerted: dict | None = None,
    dedup_seconds: int = 43200,
    now: float | None = None,
    max_results: int = 5,
) -> list[dict]:
    """Return scored candidate dicts, highest score first."""
    now = now if now is not None else time.time()
    exclude_mints = exclude_mints or set()
    alerted = alerted or {}
    alerted_live = {k: v for k, v in alerted.items() if now - v < dedup_seconds * 4}

    mints: list[str] = []
    seen: set[str] = set()

    def add_mint(addr: str | None) -> None:
        if addr and addr not in seen:
            seen.add(addr)
            mints.append(addr)

    for path in (
        "token-boosts/top/v1",
        "token-boosts/latest/v1",
        "token-profiles/latest/v1",
        "community-takeovers/latest/v1",
    ):
        try:
            rows = http_get_json("https://api.dexscreener.com/" + path)
            if isinstance(rows, list):
                for x in rows:
                    if x.get("chainId") == "solana":
                        add_mint(x.get("tokenAddress"))
        except Exception:
            continue

    for q in ("pumpswap", "SOL"):
        try:
            data = http_get_json(f"https://api.dexscreener.com/latest/dex/search?q={q}")
            for p in (data.get("pairs") or []) if isinstance(data, dict) else []:
                if p.get("chainId") == "solana" and p.get("dexId") in ALLOWED_DEXS:
                    add_mint((p.get("baseToken") or {}).get("address"))
        except Exception:
            continue

    mints = [
        m
        for m in mints
        if m not in exclude_mints and now - alerted_live.get(m, 0) >= dedup_seconds
    ]

    pairs: dict[str, dict] = {}
    for i in range(0, len(mints), 30):
        chunk = mints[i : i + 30]
        try:
            data = http_get_json("https://api.dexscreener.com/tokens/v1/solana/" + ",".join(chunk))
        except Exception:
            continue
        if not isinstance(data, list):
            continue
        for p in data:
            if p.get("dexId") not in ALLOWED_DEXS:
                continue
            m = p["baseToken"]["address"]
            liq = (p.get("liquidity") or {}).get("usd", 0) or 0
            if m not in pairs or liq > ((pairs[m].get("liquidity") or {}).get("usd", 0) or 0):
                pairs[m] = p

    scored: list[tuple] = []
    for m, p in pairs.items():
        sc = score_pair(p, now)
        if sc is None or sc < min_score:
            continue
        liq = (p.get("liquidity") or {}).get("usd", 0) or 0
        fdv = p.get("fdv") or 0
        v24 = (p.get("volume") or {}).get("h24", 0) or 0
        t = p.get("txns") or {}
        t24 = t.get("h24", {}) or {}
        t1 = t.get("h1", {}) or {}
        n24 = (t24.get("buys", 0) or 0) + (t24.get("sells", 0) or 0)
        b = t1.get("buys", 0) or 0
        s = t1.get("sells", 0) or 0
        scored.append((sc, m, p, liq, fdv, v24, n24, b, s))
    scored.sort(key=lambda x: -x[0])

    out: list[dict] = []
    for sc, m, p, liq, fdv, v24, n24, b, s in scored:
        if len(out) >= max_results:
            break
        ok, info = rugcheck_ok(m, dex_id=p.get("dexId") or "")
        if not ok:
            continue
        soc = p.get("info") or {}
        has = bool(soc.get("websites") or soc.get("socials"))
        out.append(
            {
                "score": sc,
                "mint": m,
                "symbol": p["baseToken"]["symbol"],
                "name": p["baseToken"].get("name") or "",
                "url": p.get("url") or "",
                "price_usd": float(p.get("priceUsd") or 0),
                "price_native": float(p.get("priceNative") or 0),
                "liquidity_usd": liq,
                "fdv": fdv,
                "volume_24h": v24,
                "txns_24h": n24,
                "buys_1h": b,
                "sells_1h": s,
                "has_social": has,
                "risk_label": "低风险" if sc >= 70 else "中风险",
                "rugcheck": info,
                "pair": p,
            }
        )
    return out


def fetch_pair_price(mint: str) -> dict | None:
    """Best (highest-liquidity) DexScreener pair price for a mint."""
    try:
        data = http_get_json(f"https://api.dexscreener.com/tokens/v1/solana/{mint}")
    except Exception:
        return None
    if not isinstance(data, list) or not data:
        return None
    best = None
    best_liq = -1
    for p in data:
        if p.get("dexId") not in ALLOWED_DEXS:
            if p.get("chainId") and p.get("chainId") != "solana":
                continue
        liq = (p.get("liquidity") or {}).get("usd", 0) or 0
        if liq > best_liq:
            best, best_liq = p, liq
    if not best:
        return None
    quote_mint = quote_mint_of_pair(best)
    return {
        "price_usd": float(best.get("priceUsd") or 0),
        "price_native": float(best.get("priceNative") or 0),
        "quote_mint": quote_mint,
        "quote_is_sol": quote_mint == SOL_MINT,
        "symbol": (best.get("baseToken") or {}).get("symbol") or "",
        "url": best.get("url") or "",
        "pair": best,
    }
