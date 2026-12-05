"""Rate-limited, cached public data clients with TTL and health recording.

Public caps (documented, conservative use):
- DexScreener ~300 req/min (some endpoints 60/min) → 1.2s interval
- GeckoTerminal public ~30 req/min → 2.5s interval
- Jupiter lite-api rate-limited → 2.0s interval
- RugCheck public, undocumented → 4.0s interval
No API keys are used. Failures are recorded, never invented.
"""
from __future__ import annotations

import time
from typing import Any, Callable

import requests

import paper_config as cfg
from rate_limit import RateLimiter, TTLCache

HEADERS = {"User-Agent": "meme-trader-paper/3.0", "Accept": "application/json"}

_cache = TTLCache()
_limiters = {
    "dexscreener": RateLimiter(cfg.DEXSCREENER_MIN_INTERVAL),
    "gecko": RateLimiter(cfg.GECKO_MIN_INTERVAL),
    "jupiter": RateLimiter(cfg.JUPITER_MIN_INTERVAL),
    "rugcheck": RateLimiter(cfg.RUGCHECK_MIN_INTERVAL),
    "rpc": RateLimiter(cfg.RPC_MIN_INTERVAL),
}

# Optional hook: (name, ok, error, latency_ms) -> None
health_hook: Callable[[str, bool, str | None, float | None], None] | None = None


def set_health_hook(fn) -> None:
    global health_hook
    health_hook = fn


def _record(name: str, ok: bool, error: str | None, latency_ms: float | None) -> None:
    if health_hook:
        try:
            health_hook(name, ok, error, latency_ms)
        except Exception:
            pass


def _get(name: str, url: str, params: dict | None = None, timeout: int = 15) -> Any:
    lim = _limiters[name]
    lim.acquire()
    t0 = time.monotonic()
    try:
        r = requests.get(url, params=params, headers=HEADERS, timeout=timeout)
        latency = (time.monotonic() - t0) * 1000
        if r.status_code != 200:
            _record(name, False, f"HTTP {r.status_code}", latency)
            raise RuntimeError(f"{name} HTTP {r.status_code}: {r.text[:200]}")
        data = r.json()
        _record(name, True, None, latency)
        return data
    except Exception as e:
        latency = (time.monotonic() - t0) * 1000
        _record(name, False, f"{type(e).__name__}: {e}", latency)
        raise


def dexscreener_tokens(mints: list[str], ttl: float | None = None) -> list[dict]:
    if not mints:
        return []
    key = ("ds_tokens", tuple(mints))
    hit, val = _cache.get(key)
    if hit:
        return val
    data = _get("dexscreener", "https://api.dexscreener.com/tokens/v1/solana/" + ",".join(mints))
    if not isinstance(data, list):
        data = []
    _cache.set(key, data, ttl if ttl is not None else cfg.PAIR_TTL_SECONDS)
    return data


def dexscreener_search(q: str, ttl: float | None = None) -> list[dict]:
    key = ("ds_search", q)
    hit, val = _cache.get(key)
    if hit:
        return val
    data = _get("dexscreener", f"https://api.dexscreener.com/latest/dex/search", params={"q": q})
    pairs = (data.get("pairs") or []) if isinstance(data, dict) else []
    _cache.set(key, pairs, ttl if ttl is not None else cfg.UNIVERSE_TTL_SECONDS)
    return pairs


def dexscreener_feed(path: str, ttl: float | None = None) -> list[dict]:
    key = ("ds_feed", path)
    hit, val = _cache.get(key)
    if hit:
        return val
    data = _get("dexscreener", "https://api.dexscreener.com/" + path)
    rows = data if isinstance(data, list) else []
    _cache.set(key, rows, ttl if ttl is not None else cfg.UNIVERSE_TTL_SECONDS)
    return rows


def gecko_ohlcv(pool: str, aggregate: int = 5, limit: int = 50, ttl: float | None = None) -> list[dict]:
    """Return list of {t, o,h,l,c,v} oldest-first. Missing/error raises."""
    key = ("gt_ohlcv", pool, aggregate, limit)
    hit, val = _cache.get(key)
    if hit:
        return val
    url = f"https://api.geckoterminal.com/api/v2/networks/solana/pools/{pool}/ohlcv/minute"
    data = _get("gecko", url, params={"aggregate": aggregate, "limit": limit})
    # shape: data.attributes.ohlcv_list = [[ts,o,h,l,c,vol], ...]
    lst = (((data or {}).get("data") or {}).get("attributes") or {}).get("ohlcv_list") or []
    bars = []
    for row in lst:
        if not isinstance(row, (list, tuple)) or len(row) < 6:
            continue
        bars.append({"t": int(row[0]), "o": float(row[1]), "h": float(row[2]), "l": float(row[3]), "c": float(row[4]), "v": float(row[5])})
    bars.sort(key=lambda b: b["t"])
    _cache.set(key, bars, ttl if ttl is not None else cfg.OHLCV_TTL_SECONDS)
    return bars


def gecko_new_pools(ttl: float | None = None) -> list[dict]:
    key = "gt_new_pools"
    hit, val = _cache.get(key)
    if hit:
        return val
    try:
        data = _get("gecko", "https://api.geckoterminal.com/api/v2/networks/solana/new_pools")
    except Exception:
        return []
    rows = ((data or {}).get("data") or []) if isinstance(data, dict) else []
    _cache.set(key, rows, ttl if ttl is not None else cfg.UNIVERSE_TTL_SECONDS)
    return rows


def gecko_pool_trades(pool: str, ttl: float = 30) -> list[dict]:
    key = ("gt_trades", pool)
    hit, val = _cache.get(key)
    if hit:
        return val
    data = _get("gecko", f"https://api.geckoterminal.com/api/v2/networks/solana/pools/{pool}/trades", params={"trade_volume_in_usd_greater_than": 0})
    rows = (data or {}).get("data") or []
    _cache.set(key, rows, ttl)
    return rows


def rugcheck_report(mint: str, ttl: float | None = None) -> dict:
    key = ("rug", mint)
    hit, val = _cache.get(key)
    if hit:
        return val
    data = _get("rugcheck", f"https://api.rugcheck.xyz/v1/tokens/{mint}/report", timeout=20)
    if not isinstance(data, dict):
        raise RuntimeError("RugCheck non-object")
    _cache.set(key, data, ttl if ttl is not None else cfg.RUG_TTL_SECONDS)
    return data


def jupiter_quote(input_mint: str, output_mint: str, amount: int, slippage_bps: int | None = None) -> dict:
    """Live quote, short TTL. Never treat this as a fill by itself."""
    slippage_bps = int(slippage_bps if slippage_bps is not None else cfg.MAX_SLIPPAGE_BPS)
    key = ("jup", input_mint, output_mint, int(amount), slippage_bps)
    hit, val = _cache.get(key)
    if hit:
        return dict(val)
    params = {"inputMint": input_mint, "outputMint": output_mint, "amount": int(amount), "slippageBps": slippage_bps}
    errors = []
    data = None
    for url in (
        "https://lite-api.jup.ag/swap/v1/quote",
        "https://api.jup.ag/swap/v1/quote",
        "https://lite-api.jup.ag/swap/v2/order",
        "https://api.jup.ag/swap/v2/order",
    ):
        try:
            data = _get("jupiter", url, params=params, timeout=20)
            if isinstance(data, dict) and data.get("outAmount"):
                data["_endpoint"] = url
                break
            errors.append(f"{url}: no outAmount")
            data = None
        except Exception as e:
            errors.append(f"{url}: {e}")
            data = None
    if not data or not data.get("outAmount"):
        raise RuntimeError("jupiter quote failed: " + " | ".join(errors[:4]))
    _cache.set(key, data, 3.0)
    return dict(data)


def rpc_get_account(mint: str, encoding: str = "base64") -> dict | None:
    import json as _json
    from pathlib import Path

    cfg_json = _json.loads((Path(__file__).resolve().parent / "config.json").read_text())
    urls = list(cfg_json.get("rpc_urls") or ["https://api.mainnet-beta.solana.com"])
    payload = {"jsonrpc": "2.0", "id": 1, "method": "getAccountInfo", "params": [mint, {"encoding": encoding, "commitment": "confirmed"}]}
    last_err = None
    for url in urls:
        _limiters["rpc"].acquire()
        t0 = time.monotonic()
        try:
            r = requests.post(url, json=payload, headers={"Content-Type": "application/json"}, timeout=20)
            latency = (time.monotonic() - t0) * 1000
            data = r.json()
            if "error" in data:
                last_err = str(data["error"])
                _record("rpc", False, last_err, latency)
                continue
            _record("rpc", True, None, latency)
            return data.get("result")
        except Exception as e:
            last_err = f"{type(e).__name__}: {e}"
            _record("rpc", False, last_err, (time.monotonic() - t0) * 1000)
    raise RuntimeError(f"rpc getAccountInfo failed: {last_err}")
