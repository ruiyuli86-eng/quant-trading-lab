"""Unified hard-risk veto. One 'no' blocks any paper (or live) open. Never overridden by votes."""
from __future__ import annotations

from typing import Any

import paper_config as cfg
import scanner
import token2022


def data_is_stale(fetched_at: float | None, now: float, ttl: float | None = None) -> bool:
    if fetched_at is None:
        return True
    return (now - float(fetched_at)) > float(ttl if ttl is not None else cfg.STALE_DATA_SECONDS)


def rugcheck_veto(report: dict | None, dex_id: str = "") -> tuple[bool, str]:
    """Reuse scanner.rugcheck_ok semantics on an already-fetched report. Fail-closed."""
    if not isinstance(report, dict):
        return True, "RugCheck 不可用，拒绝开仓"
    # Temporarily apply the same field checks as scanner.rugcheck_ok without a second HTTP call.
    if "mintAuthority" not in report or "freezeAuthority" not in report:
        return True, "RugCheck 缺少 mint/freeze 权限字段，拒绝开仓"
    if "topHolders" not in report or not isinstance(report.get("topHolders"), list):
        return True, "RugCheck 缺少 topHolders，拒绝开仓"
    # Monkey-patch free: call the official function via a tiny shim by writing to a wrapper.
    # We inline the same rules to avoid a second network fetch.
    mint_auth = report.get("mintAuthority")
    freeze = report.get("freezeAuthority")
    try:
        top10 = sum(float(h.get("pct", 0) or 0) for h in (report.get("topHolders") or [])[:10])
    except (TypeError, ValueError):
        return True, "RugCheck topHolders 格式异常，拒绝开仓"
    markets = report.get("markets")
    if markets is not None and not isinstance(markets, list):
        return True, "RugCheck markets 格式异常，拒绝开仓"
    try:
        lp = max([float(x.get("lpLockedPct", 0) or 0) for x in (markets or [])] or [0])
    except (TypeError, ValueError):
        return True, "RugCheck lpLockedPct 格式异常，拒绝开仓"
    all_risks = report.get("risks")
    if all_risks is None:
        all_risks = []
    if not isinstance(all_risks, list):
        return True, "RugCheck risks 格式异常，拒绝开仓"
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
        return True, "RugCheck 未通过"
    return False, f"RugCheck ok top10={top10:.1f} lp={lp:.0f}"


def token2022_veto(mint_report: dict | None) -> tuple[bool, str]:
    if not mint_report:
        return True, "Token-2022 检查缺失，拒绝开仓"
    ok, why = token2022.allow_open(mint_report)
    return (not ok), why


def liquidity_veto(liquidity_usd: float, minimum: float) -> tuple[bool, str]:
    if liquidity_usd is None or liquidity_usd < minimum:
        return True, f"流动性不足 {liquidity_usd} < {minimum}"
    return False, "ok"


def stale_veto(fetched_at: float | None, now: float, label: str = "data") -> tuple[bool, str]:
    if data_is_stale(fetched_at, now):
        return True, f"{label} 已过期，拒绝开仓"
    return False, "ok"


def evaluate(ctx: dict) -> tuple[bool, str, list[str]]:
    """Return (veto, primary_reason, all_reasons). Veto wins over any strategy vote."""
    reasons: list[str] = []
    now = float(ctx.get("now") or 0)
    checks = []
    if ctx.get("skip_rugcheck"):
        checks.append((True, "RugCheck 被跳过，拒绝开仓"))  # fail-closed: skipping is not allowed for opens
    else:
        checks.append(rugcheck_veto(ctx.get("rugcheck"), ctx.get("dex_id") or ""))
    checks.append(token2022_veto(ctx.get("mint_report")))
    if ctx.get("min_liquidity_usd") is not None:
        checks.append(liquidity_veto(float(ctx.get("liquidity_usd") or 0), float(ctx["min_liquidity_usd"])))
    if ctx.get("pair_fetched_at") is not None:
        checks.append(stale_veto(ctx.get("pair_fetched_at"), now, "pair"))
    if ctx.get("circuit_breaker"):
        checks.append((True, "日亏熔断，拒绝开仓"))
    if ctx.get("open_count", 0) >= ctx.get("max_open_positions", cfg.MAX_OPEN_POSITIONS):
        checks.append((True, "已达最大持仓"))
    if ctx.get("available_sol", 0) + 1e-12 < ctx.get("buy_sol", cfg.BUY_SOL):
        checks.append((True, "模拟账户可用余额不足"))
    veto = False
    primary = "ok"
    for is_veto, why in checks:
        if is_veto:
            veto = True
            reasons.append(why)
            if primary == "ok":
                primary = why
    return veto, primary, reasons
