#!/usr/bin/env python3
"""24h PAPER multi-strategy simulator. Never loads the wallet or sends a transaction."""
from __future__ import annotations

import json
import logging
import os
import signal
import sys
import time
from collections import defaultdict
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

import datasources
import exits
import hard_risk
import lifecycle
import market_regime
import metrics
import modes
import heartbeat
import mark_paper_gaps
import paper_account
import paper_config as cfg
import paper_db
import paper_engine
import review
import token2022
import universe
from strategies.signals import run_all
from ws_listener import LogListener

TZ = ZoneInfo("Asia/Shanghai")
ROOT = Path(__file__).resolve().parent
log = logging.getLogger("paper_sim")


def setup_logging() -> None:
    if log.handlers:
        return
    log.setLevel(logging.INFO)
    fmt = logging.Formatter("%(asctime)s %(levelname)s %(message)s")
    sh = logging.StreamHandler(sys.stdout)
    sh.setFormatter(fmt)
    log.addHandler(sh)
    cfg.PAPER_DIR.mkdir(parents=True, exist_ok=True)
    fh = logging.FileHandler(cfg.PAPER_LOG, encoding="utf-8")
    fh.setFormatter(fmt)
    log.addHandler(fh)


def assert_live_frozen() -> dict:
    """Paper sim must never enable live buys. EXIT_ONLY is allowed (sells may be on for the live daemon)."""
    live = json.loads((ROOT / "config.json").read_text())
    mode = live.get("run_mode")
    if mode == "LIVE" or (ROOT / "LIVE_AUTHORIZATION").exists():
        raise SystemExit("refuse to start paper_sim while LIVE is enabled or LIVE_AUTHORIZATION exists")
    if mode not in ("OBSERVE", "EXIT_ONLY", "PAPER"):
        raise SystemExit(f"refuse to start paper_sim in run_mode={mode}")
    if not live.get("pause_new_buys"):
        raise SystemExit("refuse to start paper_sim unless pause_new_buys is true")
    if float(live.get("buy_sol")) > 0.1 or int(live.get("max_open_positions")) > 3 or float(live.get("daily_loss_limit_sol") or 0) > 0.3:
        raise SystemExit("live capital limits look enlarged; refusing to start")
    # Never import wallet or swap on this path.
    if "wallet_io" in sys.modules:
        raise SystemExit("wallet_io was imported into paper_sim; abort")
    return live


def _health_hook_factory(db_path):
    def hook(name, ok, error, latency_ms):
        try:
            with paper_db.session(db_path) as conn:
                paper_db.upsert_health(conn, name, ok, error, latency_ms)
        except Exception:
            pass
    return hook


def inspect_mint(mint: str) -> dict:
    try:
        info = datasources.rpc_get_account(mint, "base64")
    except Exception as e:
        return token2022.inspect_mint("", None) | {"reasons": [f"RPC mint 读取失败: {e}"]}
    value = (info or {}).get("value") if isinstance(info, dict) else None
    if not value:
        return token2022.inspect_mint("", None) | {"reasons": ["mint account not found"]}
    owner = value.get("owner") or ""
    raw = None
    data = value.get("data")
    if isinstance(data, list) and data:
        import base64
        try:
            raw = base64.b64decode(data[0])
        except Exception:
            raw = None
    decimals = raw[44] if raw and len(raw) > 44 else None
    return token2022.inspect_mint(owner, raw, decimals)


_mint_cache: dict[str, tuple[float, dict]] = {}


def inspect_mint_cached(mint: str, ttl: float = 1800) -> dict:
    row = _mint_cache.get(mint)
    if row and row[0] > time.time():
        return row[1]
    rep = inspect_mint(mint)
    _mint_cache[mint] = (time.time() + ttl, rep)
    return rep


def unique_buyers(item: dict) -> tuple[int | None, str]:
    pool = item.get("pair_address") or ""
    if pool:
        try:
            trades = datasources.gecko_pool_trades(pool)
            buyers = set()
            for t in trades:
                attr = t.get("attributes") if isinstance(t, dict) else None
                if not isinstance(attr, dict):
                    continue
                kind = (attr.get("kind") or attr.get("tx_type") or "").lower()
                addr = attr.get("tx_from_address") or attr.get("from_token_address") or attr.get("origin")
                if kind in ("buy", "buy_token") and addr:
                    buyers.add(addr)
            if buyers:
                return len(buyers), "geckoterminal_trades"
        except Exception:
            pass
    # Degraded approximation, clearly labeled — not a chain-accurate unique count.
    buys = int(item.get("buys_1h") or 0)
    est = int(max(0, buys * cfg.S3_DEGRADED_UNIQUE_BUYER_FACTOR))
    return est, "degraded_dex_txns_no_gmgn"


def fetch_s2_bars(item: dict, now: float) -> list[dict] | None:
    pool = item.get("pair_address") or ""
    if not pool:
        return None
    try:
        bars = datasources.gecko_ohlcv(pool, aggregate=5, limit=cfg.S2_LOOKBACK + 5)
    except Exception:
        return None
    # Drop any bar with t > now (no future data).
    return [b for b in bars if int(b["t"]) <= int(now)]


def attach_risk(item: dict) -> dict:
    ctx = {
        "now": item.get("fetched_at") or time.time(),
        "dex_id": item.get("dex_id"),
        "liquidity_usd": item.get("liquidity_usd"),
        "min_liquidity_usd": 10_000,
        "pair_fetched_at": item.get("fetched_at"),
    }
    try:
        ctx["rugcheck"] = datasources.rugcheck_report(item["mint"])
    except Exception as e:
        ctx["rugcheck"] = None
        ctx["rugcheck_error"] = str(e)
    ctx["mint_report"] = inspect_mint_cached(item["mint"])
    return ctx


def decimals_of(item: dict, mint_report: dict) -> int | None:
    d = mint_report.get("decimals")
    if d is not None:
        try:
            return int(d)
        except (TypeError, ValueError):
            return None
    return None


def already_open(conn, strategy_id: str, mint: str) -> bool:
    rows = paper_account.open_positions(conn, strategy_id)
    return any(p["mint"] == mint for p in rows)


def process_entries(conn, items: list[dict], now: float) -> dict:
    stats = {"signals": 0, "rejected": 0, "failed": 0, "filled": 0}
    ohlcv = {}
    uniques = {}
    unique_source = "degraded_dex_txns_no_gmgn"
    # Precompute S2 bars only for liquid enough items (rate-limit friendly).
    s2_cands = [it for it in items if it.get("liquidity_usd", 0) >= cfg.S2_MIN_LIQUIDITY_USD][:8]
    for it in s2_cands:
        bars = fetch_s2_bars(it, now)
        if bars:
            ohlcv[it.get("pair_address") or ""] = bars
    for it in items:
        if it.get("liquidity_usd", 0) >= cfg.S3_MIN_LIQUIDITY_USD and it.get("buys_1h", 0) >= cfg.S3_MIN_BUYS_1H:
            n, src = unique_buyers(it)
            uniques[it["mint"]] = n
            unique_source = src
            break  # at most one gecko trades call per cycle beyond ohlcv
    ctx = {"ohlcv": ohlcv, "unique_buyers": uniques, "unique_source": unique_source}
    raw_signals = run_all(items, ctx)

    # Expand S0 entry into independent exit-experiment accounts.
    expanded = list(raw_signals)
    for s in raw_signals:
        if s["strategy_id"] == "S0":
            for vid, meta in cfg.STRATEGY_META.items():
                if meta.get("entry_of") == "S0":
                    expanded.append({**s, "strategy_id": vid, "from_s0": True})

    # Resonance among main strategies only
    # (already computed in run_all)

    risk_cache: dict[str, dict] = {}
    for sig in expanded:
        stats["signals"] += 1
        sid = sig["strategy_id"]
        item = sig["item"]
        mint = sig["mint"]
        meta = cfg.STRATEGY_META[sid]
        if already_open(conn, sid, mint):
            paper_db.insert_signal(conn, {
                "strategy_id": sid, "mint": mint, "symbol": item.get("symbol"), "side": "buy",
                "action": "buy", "status": "rejected", "reject_stage": "already_open",
                "reason": "已持有该 mint", "confidence": sig.get("confidence"), "resonance": sig.get("resonance"),
            })
            stats["rejected"] += 1
            continue
        ok_acc, why_acc, acct = paper_account.can_open(conn, sid)
        if mint not in risk_cache:
            risk_cache[mint] = attach_risk(item)
        rctx = dict(risk_cache[mint])
        rctx.update({
            "circuit_breaker": bool(acct.get("circuit_breaker")),
            "open_count": acct.get("open_count") or 0,
            "max_open_positions": cfg.MAX_OPEN_POSITIONS,
            "available_sol": acct.get("available_sol") or 0,
            "buy_sol": cfg.BUY_SOL,
            "min_liquidity_usd": {
                "S0": 20_000, "S1": cfg.S1_MIN_LIQUIDITY_USD, "S2": cfg.S2_MIN_LIQUIDITY_USD,
                "S3": cfg.S3_MIN_LIQUIDITY_USD, "S4": cfg.S4_MIN_LIQUIDITY_USD,
            }.get(sid.split(".")[0], 15_000),
        })
        veto, primary, _all = hard_risk.evaluate(rctx)
        if not ok_acc:
            veto, primary = True, why_acc
        if veto:
            paper_db.insert_signal(conn, {
                "strategy_id": sid, "mint": mint, "symbol": item.get("symbol"), "side": "buy",
                "action": "buy", "status": "rejected", "reject_stage": "hard_risk",
                "reason": primary, "confidence": sig.get("confidence"), "resonance": sig.get("resonance"),
            })
            stats["rejected"] += 1
            continue
        dec = decimals_of(item, rctx.get("mint_report") or {})
        if dec is None:
            paper_db.insert_signal(conn, {
                "strategy_id": sid, "mint": mint, "symbol": item.get("symbol"), "side": "buy",
                "action": "buy", "status": "failed", "reject_stage": "decimals", "reason": "无法确认 mint decimals",
            })
            stats["failed"] += 1
            continue
        result = paper_engine.execute_buy(
            conn, sid, mint=mint, symbol=item.get("symbol") or "", decimals=dec,
            exit_profile=meta["exit_profile"], signal_reason=sig["reason"],
            quote_fn=datasources.jupiter_quote, confidence=float(sig.get("confidence") or 0),
            resonance=sig.get("resonance") or "", variant=meta["exit_profile"],
            payload={"extra": sig.get("extra")},
        )
        stats[result["status"]] = stats.get(result["status"], 0) + 1
        log.info("ENTRY %s %s %s %s", sid, item.get("symbol"), result["status"], result.get("reason") or "filled")
    return stats


def process_exits(conn, items_by_mint: dict[str, dict]) -> dict:
    stats = {"checked": 0, "sold": 0, "failed": 0, "rejected": 0}
    now = time.time()
    accounts = [r["strategy_id"] for r in paper_db.rows(conn, "SELECT strategy_id FROM paper_accounts")]
    for sid in accounts:
        for pos in paper_account.open_positions(conn, sid):
            stats["checked"] += 1
            mint = pos["mint"]
            item = items_by_mint.get(mint)
            price = 0.0
            flow_ratio = None
            if item:
                # Use SOL-native price only when quote is SOL; else convert if we have usd only — still no future data.
                if item.get("quote_mint") == cfg.SOL_MINT and item.get("price_native"):
                    price = float(item["price_native"])
                elif item.get("price_usd") and item.get("price_native"):
                    # if quote is not SOL, price_native is not SOL; skip rather than misuse.
                    price = 0.0
                flow_ratio = item.get("buy_sell_ratio_1h")
            if price <= 0:
                # Need a contemporaneous mark to decide exits. Try a tiny Jupiter quote of 1 raw unit? Too noisy.
                # Fall back to last marked price; if none, skip this round (no invented tick).
                price = float(pos.get("last_price_sol") or 0)
                if price <= 0:
                    continue
            # held time
            try:
                entry = datetime.fromisoformat(pos["entry_ts"])
                held = (datetime.now(TZ) - entry).total_seconds() / 60.0
            except Exception:
                held = 0.0
            pos_view = dict(pos)
            pos_view["held_minutes"] = held
            profile = pos.get("exit_profile") or cfg.STRATEGY_META.get(sid, {}).get("exit_profile") or "ladder"
            plan = exits.plan(profile, pos_view, price, now, flow_ratio=flow_ratio)
            # update marks / tp flags on the open row
            conn.execute(
                """UPDATE paper_positions SET peak_price_sol=?, last_price_sol=?, last_mark_ts=?,
                   trailing_active=?, tp2_done=?, tp3_done=?, tp5_done=? WHERE id=?""",
                (plan.peak_price, price, datetime.now(TZ).isoformat(),
                 int(plan.trailing_active), int(plan.tp2_done), int(plan.tp3_done), int(plan.tp5_done), pos["id"]),
            )
            if not plan.sells:
                continue
            # Refresh pos remaining after possible earlier partials in this loop
            fresh = paper_db.rows(conn, "SELECT * FROM paper_positions WHERE id=?", (pos["id"],))
            if not fresh or fresh[0]["status"] != "open":
                continue
            pos = fresh[0]
            for sell in plan.sells:
                amt = int(sell.amount_raw or 0)
                if amt <= 0:
                    continue
                res = paper_engine.execute_sell(
                    conn, sid, pos, amount_raw=amt,
                    reasons=[sell.reason], close_all=plan.close_all,
                    quote_fn=datasources.jupiter_quote,
                )
                stats[res["status"] if res["status"] in stats else "failed"] = stats.get(res["status"], 0) + (0 if res["status"] in stats else 0)
                if res["status"] == "filled":
                    stats["sold"] += 1
                    log.info("EXIT %s %s %s pnl=%s", sid, pos.get("symbol"), sell.reason, res.get("pnl_sol"))
                    # reload
                    fresh = paper_db.rows(conn, "SELECT * FROM paper_positions WHERE id=?", (pos["id"],))
                    if not fresh or fresh[0]["status"] != "open":
                        break
                    pos = fresh[0]
                elif res["status"] == "failed":
                    stats["failed"] += 1
                else:
                    stats["rejected"] += 1
    return stats


def snapshot_all(conn, items_by_mint: dict[str, dict]) -> None:
    marks = {}
    for mint, it in items_by_mint.items():
        if it.get("quote_mint") == cfg.SOL_MINT and it.get("price_native"):
            marks[mint] = float(it["price_native"])
    for sid in [r["strategy_id"] for r in paper_db.rows(conn, "SELECT strategy_id FROM paper_accounts")]:
        # equity from metrics
        row = metrics.compute(conn, sid, marks)
        paper_account.snapshot_equity(conn, sid, float(row.get("equity_sol") or 0), float(row.get("unrealized_pnl_sol") or 0))


def regime_cycle(conn, items: list[dict]) -> dict:
    chgs = [it.get("price_change_h1") for it in items if it.get("price_change_h1") is not None]
    vols = []
    for it in items:
        if it.get("volume_h6"):
            vols.append((it.get("volume_h1") or 0) / max(it["volume_h6"] / 6.0, 1e-9))
    chgs_sorted = sorted(chgs)
    med = chgs_sorted[len(chgs_sorted)//2] if chgs_sorted else None
    vol_med = sorted(vols)[len(vols)//2] if vols else 0
    stats = {
        "universe_n": len(items),
        "universe_median_chg_h1": med,
        "universe_median_vol_ratio": vol_med,
        "sol_change_1h": med,
        "sol_vol_ratio": vol_med,
        "error_rate": 0,
    }
    rec = market_regime.record(conn, stats)
    log.info("REGIME %s (%s)", rec["regime"], rec["reason"])
    return rec


def run_forever(db_path=None, stop_after_s: float | None = None) -> None:
    setup_logging()
    assert_live_frozen()
    db_path = db_path or cfg.PAPER_DB
    datasources.set_health_hook(_health_hook_factory(db_path))
    conn = paper_db.init_db(db_path)
    paper_db.seed_accounts(conn)
    # lifecycle stays paper unless already set
    listener = LogListener()
    listener.on_status = lambda *a, **k: _health_hook_factory(db_path)(*a, **k)
    listener.start()
    started = time.time()
    start_iso = datetime.now(TZ).isoformat()
    conn.execute("INSERT OR REPLACE INTO meta (key, value) VALUES ('sim_started_at', ?)", (start_iso,))
    log.info("paper_sim started mode=PAPER-only live_run_mode=%s db=%s", json.loads((ROOT / "config.json").read_text()).get("run_mode"), db_path)
    last_scan = 0.0
    last_exit = 0.0
    last_regime = 0.0
    last_review = 0.0
    items: list[dict] = []
    tracker = heartbeat.Tracker("paper_sim")
    tracker.checkpoint({"phase": "start"})
    try:
        while True:
            if stop_after_s is not None and time.time() - started >= stop_after_s:
                log.info("paper_sim stop_after reached")
                break
            gap = tracker.checkpoint({"phase": "loop"})
            if gap:
                log.warning(
                    "检测到模拟监控空窗 %.1fs kind=%s from=%s to=%s；中断期成交将标记为非连续样本",
                    gap.get("gap_sec") or 0,
                    gap.get("kind"),
                    gap.get("from_ts"),
                    gap.get("to_ts"),
                )
                try:
                    windows = mark_paper_gaps.collect_gap_windows()
                    # include this live gap
                    windows.append({
                        "source": "paper_sim_heartbeat",
                        "kind": gap.get("kind"),
                        "from_ts": (gap.get("from_ts") or "")[:19].replace("T", " "),
                        "to_ts": (gap.get("to_ts") or "")[:19].replace("T", " "),
                        "gap_sec": gap.get("gap_sec"),
                    })
                    mark_paper_gaps.save_windows(windows)
                    n = mark_paper_gaps.mark_fills(conn, windows)
                    if n:
                        log.info("marked %s paper fills in gap windows", len(n))
                except Exception:
                    log.exception("mark paper gap fills failed")
            t = time.time()
            if t - last_scan >= cfg.SCAN_SECONDS or last_scan == 0:
                try:
                    items = universe.collect(now=t)
                    paper_db.upsert_health(conn, "universe", True, latency_ms=None)
                    st = process_entries(conn, items, t)
                    log.info("SCAN items=%s entry_stats=%s ws_mode=%s ws_events=%s", len(items), st, listener.mode, len(listener.events))
                except Exception:
                    log.exception("scan/entry cycle failed")
                    paper_db.upsert_health(conn, "universe", False, error="cycle exception")
                last_scan = time.time()
            if t - last_exit >= cfg.EXIT_SECONDS or last_exit == 0:
                try:
                    by_mint = {it["mint"]: it for it in items}
                    st = process_exits(conn, by_mint)
                    snapshot_all(conn, by_mint)
                    log.info("EXITS %s", st)
                except Exception:
                    log.exception("exit cycle failed")
                last_exit = time.time()
            if t - last_regime >= cfg.REGIME_SECONDS or last_regime == 0:
                try:
                    regime_cycle(conn, items)
                except Exception:
                    log.exception("regime cycle failed")
                last_regime = time.time()
            if t - last_review >= cfg.REVIEW_SECONDS and last_review != 0:
                try:
                    rep = review.generate(conn)
                    log.info("REVIEW wrote %s", rep.get("path"))
                except Exception:
                    log.exception("review failed")
                last_review = time.time()
            elif last_review == 0:
                last_review = time.time()
            time.sleep(1)
    finally:
        listener.stop()
        conn.close()


def main(argv=None) -> int:
    import argparse
    parser = argparse.ArgumentParser()
    parser.add_argument("--once", action="store_true", help="run a single scan+exit cycle and exit")
    parser.add_argument("--stop-after", type=float, default=None, help="seconds")
    parser.add_argument("--db", default=None)
    args = parser.parse_args(argv)
    if args.once:
        setup_logging()
        assert_live_frozen()
        db_path = Path(args.db) if args.db else cfg.PAPER_DB
        datasources.set_health_hook(_health_hook_factory(db_path))
        conn = paper_db.init_db(db_path)
        paper_db.seed_accounts(conn)
        t = time.time()
        items = universe.collect(now=t)
        st = process_entries(conn, items, t)
        by_mint = {it["mint"]: it for it in items}
        ex = process_exits(conn, by_mint)
        snapshot_all(conn, by_mint)
        regime_cycle(conn, items)
        log.info("ONCE items=%s entry=%s exit=%s", len(items), st, ex)
        conn.close()
        return 0
    run_forever(Path(args.db) if args.db else None, stop_after_s=args.stop_after)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
