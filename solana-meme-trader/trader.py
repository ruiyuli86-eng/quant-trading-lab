#!/usr/bin/env python3
"""Solana meme auto-trader: scan, buy via Jupiter, and manage TP/SL.

Usage:
  python trader.py scan-and-buy [--dry-run]
  python trader.py check-positions [--dry-run]
"""
from __future__ import annotations

import argparse
import json
import logging
import sys
import time
from datetime import datetime
from decimal import Decimal
from pathlib import Path

import exposure
import fees
import jupiter
import locks
import modes
import risk
import rpc
import scanner
import tx_journal
from amounts import PrecisionError, avg_price_sol, lamports_to_sol, raw_to_ui, require_decimals
from wallet_io import WALLET_PATH, load_keypair, public_key_str

ROOT = Path(__file__).resolve().parent
SOL_MINT = "So11111111111111111111111111111111111111112"
SOL_DECIMALS = 9

log = logging.getLogger("trader")


class PositionsError(RuntimeError):
    """Live positions file is missing required structure; refuse to trade."""


class PauseError(RuntimeError):
    pass


REQUIRED_POS_FIELDS = (
    "mint",
    "original_amount",
    "remaining_amount",
    "cost_sol",
    "avg_price_sol",
    "decimals",
)


def setup_logging() -> None:
    if log.handlers:
        return
    log.setLevel(logging.INFO)
    fmt = logging.Formatter("%(asctime)s %(levelname)s %(message)s")
    sh = logging.StreamHandler(sys.stdout)
    sh.setFormatter(fmt)
    log.addHandler(sh)


def load_config() -> dict:
    return json.loads((ROOT / "config.json").read_text())


def current_mode(cfg: dict | None = None) -> str:
    return modes.load_config_mode(cfg)


def data_paths(dry_run: bool = False, mode: str | None = None) -> dict[str, Path]:
    """Live, paper, observe and dry-run state are fully isolated.

    PAPER never writes live files. OBSERVE writes only under observe/ (never
    live positions/trades/daily/journal). dry-run keeps the original sidecar.
    """
    if dry_run:
        kind = "dry_run"
        d = ROOT / "dry_run"
    else:
        kind = modes.data_kind(mode or current_mode())
        if kind == "paper":
            d = ROOT / "paper"
        elif kind == "observe":
            d = ROOT / "observe"
        else:
            d = ROOT
    if kind != "live":
        d.mkdir(parents=True, exist_ok=True)
    return {
        "kind": kind,  # type: ignore[dict-item]
        "positions": d / "positions.json",
        "trades": d / "trades.jsonl",
        "daily": d / "daily_stats.json",
        "alerted": d / "alerted.json",
        "journal": d / "tx_journal.json",
    }


def live_paths() -> dict[str, Path]:
    return {
        "positions": ROOT / "positions.json",
        "trades": ROOT / "trades.jsonl",
        "daily": ROOT / "daily_stats.json",
        "alerted": ROOT / "alerted.json",
        "journal": ROOT / "tx_journal.json",
    }


def save_json(path: Path, data) -> None:
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2))
    tmp.replace(path)


def append_trade(row: dict, dry_run: bool = False) -> None:
    row = dict(row)
    row["ts"] = datetime.now(risk.TZ).isoformat()
    row["dry_run"] = bool(dry_run)
    paths = data_paths(dry_run)
    if paths.get("kind") == "live":
        mode = current_mode()
        ok_sell, _ = modes.allows_live_sell(mode, load_config())
        ok_buy, _ = modes.allows_live_buy(mode, load_config())
        if not (ok_sell or ok_buy):
            paths = data_paths(False, mode=modes.OBSERVE)
    path = paths["trades"]
    with path.open("a") as f:
        f.write(json.dumps(row, ensure_ascii=False) + "\n")


def _validate_positions_payload(data, *, source: Path) -> dict:
    if not isinstance(data, dict) or "open" not in data or not isinstance(data.get("open"), dict):
        raise PositionsError(f"持仓文件缺少 open 映射: {source}")
    for mint, pos in data["open"].items():
        if not isinstance(pos, dict):
            raise PositionsError(f"持仓条目不是对象: {mint}")
        missing = [f for f in REQUIRED_POS_FIELDS if f not in pos]
        if missing:
            raise PositionsError(f"持仓 {mint} 缺少必要字段: {', '.join(missing)}")
        try:
            require_decimals(pos.get("decimals"))
        except PrecisionError as e:
            raise PositionsError(f"持仓 {mint} 精度无效: {e}") from e
    if "closed" in data and not isinstance(data["closed"], list):
        raise PositionsError(f"持仓文件 closed 不是列表: {source}")
    data.setdefault("closed", [])
    return data


def load_positions(dry_run: bool = False, *, strict: bool = True) -> dict:
    """Load positions. A corrupt or truncated live file is a hard error.

    Missing file (first run) yields an empty book. An existing unreadable
    file must never be silently reset to an empty book (that would allow
    new buys on top of forgotten inventory).
    """
    paths = data_paths(dry_run)
    path = paths["positions"]
    # OBSERVE is read-only against the live book. An observe/ snapshot must never
    # hide real inventory (and must never be written back to the live file).
    if (not dry_run) and paths.get("kind") == "observe":
        live = live_paths()["positions"]
        if live.exists():
            path = live
    if dry_run and not path.exists():
        live = live_paths()["positions"]
        if live.exists():
            # Read-only snapshot of live inventory into the isolated dry-run file.
            raw = live.read_text()
            try:
                data = _validate_positions_payload(json.loads(raw), source=live)
            except Exception:
                data = json.loads(raw) if raw.strip() else {"open": {}, "closed": []}
                if not isinstance(data, dict):
                    data = {"open": {}, "closed": []}
                data.setdefault("open", {})
                data.setdefault("closed", [])
            save_json(path, data)
        else:
            save_json(path, {"open": {}, "closed": []})
    if not path.exists():
        return {"open": {}, "closed": []}
    try:
        raw = path.read_text()
        data = json.loads(raw)
    except Exception as e:
        raise PositionsError(f"持仓文件损坏或 JSON 无效，拒绝开仓/改仓: {path}: {e}") from e
    if strict and not dry_run:
        return _validate_positions_payload(data, source=path)
    if isinstance(data, dict) and "open" in data and isinstance(data["open"], dict):
        data.setdefault("closed", [])
        return data
    raise PositionsError(f"持仓文件结构无效: {path}")


def save_positions(data: dict, dry_run: bool = False) -> None:
    paths = data_paths(dry_run)
    if paths.get("kind") == "live":
        mode = current_mode()
        ok_sell, _ = modes.allows_live_sell(mode, load_config())
        ok_buy, _ = modes.allows_live_buy(mode, load_config())
        if not (ok_sell or ok_buy):
            observe = data_paths(False, mode=modes.OBSERVE)
            save_json(observe["positions"], data)
            return
    save_json(paths["positions"], data)


def load_daily(dry_run: bool = False) -> dict:
    today = risk.today_shanghai()
    path = data_paths(dry_run)["daily"]
    if path.exists():
        try:
            data = json.loads(path.read_text())
        except Exception as e:
            if not dry_run:
                raise PositionsError(f"daily_stats 损坏，拒绝开仓: {path}: {e}") from e
            data = {}
    else:
        data = {}
    if data.get("date") != today:
        data = {
            "date": today,
            "realized_pnl_sol": 0.0,
            "buys": 0,
            "sells": 0,
            "circuit_breaker": False,
        }
        save_json(path, data)
    data["circuit_breaker"] = risk.circuit_breaker_on(
        float(data.get("realized_pnl_sol") or 0),
        float(load_config().get("daily_loss_limit_sol") or 0.3),
    )
    return data


def save_daily(data: dict, dry_run: bool = False) -> None:
    cfg = load_config()
    data["circuit_breaker"] = risk.circuit_breaker_on(
        float(data.get("realized_pnl_sol") or 0),
        float(cfg.get("daily_loss_limit_sol") or 0.3),
    )
    paths = data_paths(dry_run)
    if paths.get("kind") == "live":
        mode = current_mode(cfg)
        ok_sell, _ = modes.allows_live_sell(mode, cfg)
        ok_buy, _ = modes.allows_live_buy(mode, cfg)
        if not (ok_sell or ok_buy):
            paths = data_paths(False, mode=modes.OBSERVE)
    save_json(paths["daily"], data)


def open_positions(data: dict) -> dict:
    return data.get("open") or {}


def get_journal(dry_run: bool = False) -> tx_journal.Journal:
    return tx_journal.Journal(data_paths(dry_run)["journal"])


def avg_price_is_sane(pos: dict) -> tuple[bool, str, Decimal | None]:
    try:
        expected = avg_price_sol(pos["cost_sol"], int(pos["original_amount"]), int(pos["decimals"]))
        stored = Decimal(str(pos.get("avg_price_sol") or "0"))
    except Exception as e:
        return False, f"cannot recompute avg: {e}", None
    if stored <= 0:
        return False, "stored avg_price_sol <= 0", expected
    ratio = expected / stored if stored else Decimal(0)
    if ratio > 10 or ratio < (Decimal(1) / 10):
        return False, f"stored avg {stored} diverges from expected {expected} (ratio {ratio})", expected
    return True, "ok", expected


def get_sol_price_usd() -> float:
    try:
        cfg = load_config()
        url = (cfg.get("jupiter") or {}).get("price_url") or "https://api.jup.ag/price/v3"
        import requests

        r = requests.get(url, params={"ids": SOL_MINT}, timeout=15, headers={"User-Agent": "meme-trader/1.0"})
        d = r.json()
        row = d.get(SOL_MINT) or {}
        return float(row.get("usdPrice") or 0)
    except Exception:
        return 0.0


def price_in_sol(mint: str) -> tuple[float, float, dict | None]:
    """Return (price_sol, price_usd, pair_info).

    priceNative is only treated as a SOL price when quoteToken is wSOL.
    """
    info = scanner.fetch_pair_price(mint)
    if not info:
        return 0.0, 0.0, None
    sol_usd = get_sol_price_usd()
    price_sol, source = scanner.price_sol_from_pair(info.get("pair") or info, sol_usd)
    info["price_sol"] = price_sol
    info["price_sol_source"] = source
    return float(price_sol or 0), float(info.get("price_usd") or 0), info


def _buys_paused(cfg: dict) -> bool:
    return bool(cfg.get("pause_new_buys", False))


def _sells_paused(cfg: dict) -> bool:
    return bool(cfg.get("pause_new_sells", False))


def _next_buy_intent(journal: tx_journal.Journal, mint: str) -> tuple[str, dict | None]:
    for row in journal.unconfirmed():
        if row.get("mint") == mint and row.get("side") == "buy":
            return row["intent_id"], row
    # also resume CONFIRMED-but-not-reconciled
    data = journal.load()
    n = 0
    latest_resume = None
    for row in data.get("orders") or []:
        if row.get("mint") == mint and row.get("side") == "buy":
            n += 1
            if row.get("status") in (tx_journal.SUBMITTED, tx_journal.UNKNOWN, tx_journal.CONFIRMED):
                latest_resume = row
    if latest_resume:
        return latest_resume["intent_id"], latest_resume
    return f"buy:{mint}:{n + 1}", None


def scan_and_buy(dry_run: bool = False) -> list[dict]:
    setup_logging()
    cfg = load_config()
    mode = current_mode(cfg)
    if not dry_run:
        allowed, why = modes.allows_live_buy(mode, cfg)
        if not allowed:
            log.warning("拒绝实盘开仓: mode=%s (%s)", mode, why)
            return []
        import wallet_lease
        ok_lease, why_lease = wallet_lease.assert_may_trade("buy")
        if not ok_lease:
            log.error("拒绝实盘开仓（钱包管理锁）: %s", why_lease)
            return []
    if _buys_paused(cfg) and not dry_run:
        log.warning("pause_new_buys=true，禁止新开实盘仓")
        return []
    if _buys_paused(cfg) and dry_run:
        log.info("pause_new_buys=true，dry-run 仍可模拟开仓（只写入 dry_run/）")

    try:
        pos_data = load_positions(dry_run)
        daily = load_daily(dry_run)
    except PositionsError as e:
        log.error("拒绝开仓: %s", e)
        return []

    pubkey = public_key_str()
    _lamports, sol_bal = rpc.get_sol_balance(pubkey)
    opens = open_positions(pos_data)
    ok, reason = risk.can_open_position(
        sol_balance=sol_bal,
        buy_sol=float(cfg["buy_sol"]),
        min_reserve_sol=float(cfg["min_reserve_sol"]),
        open_count=len(opens),
        max_open_positions=int(cfg["max_open_positions"]),
        realized_pnl_sol=float(daily.get("realized_pnl_sol") or 0),
        daily_loss_limit_sol=float(cfg["daily_loss_limit_sol"]),
    )
    pending = 0.0
    try:
        import db as dbmod
        with dbmod.session() as conn:
            pending = dbmod.pending_reserved_sol(conn)
    except Exception:
        pending = 0.0
    snap = exposure.evaluate(
        sol_balance=sol_bal,
        open_positions=opens,
        pending_reserved_sol=pending,
        realized_pnl_sol=float(daily.get("realized_pnl_sol") or 0),
        cfg=cfg,
    )
    if ok and not snap.ok:
        ok, reason = False, snap.reason
    if not ok:
        if reason == "insufficient_balance":
            log.info("待机不下单: 余额 %.4f SOL，开仓需至少 %.4f SOL（含保留燃气）[%s]", sol_bal, float(cfg["buy_sol"]) + float(cfg["min_reserve_sol"]), pubkey)
        elif reason == "daily_loss_limit":
            log.warning("日亏熔断已触发（今日已实现盈亏 %.4f SOL），不再开新仓；持仓止盈止损仍会执行", float(daily.get("realized_pnl_sol") or 0))
        elif reason == "max_open_positions":
            log.info("已达最大持仓 %d，跳过开仓", int(cfg["max_open_positions"]))
        else:
            log.info("跳过开仓: %s", reason)
        return []

    alerted = scanner.load_alerted(data_paths(dry_run)["alerted"])
    exclude = set(opens.keys())
    cands = scanner.fetch_candidates(
        min_score=float(cfg["min_score"]),
        exclude_mints=exclude,
        alerted=alerted,
        dedup_seconds=int(cfg.get("dedup_seconds") or 43200),
        max_results=5,
    )
    if not cands:
        log.info("本轮无符合 min_score>=%s 的新标的", cfg["min_score"])
        return []

    cand = cands[0]
    log.info(
        "准备买入 %s %s 排雷分 %.1f 流动性 $%.0f FDV $%.0f %s",
        cand["symbol"],
        cand["mint"],
        cand["score"],
        cand["liquidity_usd"],
        cand["fdv"],
        cand["rugcheck"],
    )
    buy_sol = float(cfg["buy_sol"])
    amount = int(round(buy_sol * 10**SOL_DECIMALS))
    if dry_run:
        q = jupiter.quote(SOL_MINT, cand["mint"], amount, int(cfg["max_slippage_bps"]))
        out_amt = int(q.get("outAmount") or 0)
        log.info(
            "[dry-run] 将用 %.3f SOL 买入，报价 outAmount=%s 端点=%s 耗时=%.2fs（报价仅供预估，不是成交）",
            buy_sol,
            out_amt,
            q.get("_endpoint"),
            q.get("_elapsed") or 0,
        )
        append_trade(
            {
                "side": "buy",
                "mint": cand["mint"],
                "symbol": cand["symbol"],
                "sol": buy_sol,
                "out_amount_quoted": out_amt,
                "score": cand["score"],
                "endpoint": q.get("_endpoint"),
                "fill_source": "quote_estimate_only",
            },
            dry_run=True,
        )
        return [cand]

    # Live buy — still blocked when pause_new_buys is true (checked above).
    kp = load_keypair()
    journal = get_journal(False)
    intent_id, existing = _next_buy_intent(journal, cand["mint"])
    if existing is not None:
        log.warning("发现未完成买单 intent=%s status=%s sig=%s，只恢复确认/对账，不开新交易", intent_id, existing.get("status"), existing.get("signature"))
        result = jupiter.resume_intent(journal, intent_id, pubkey, SOL_MINT, cand["mint"])
    else:
        result = jupiter.swap(
            kp,
            SOL_MINT,
            cand["mint"],
            amount,
            slippage_bps=int(cfg["max_slippage_bps"]),
            priority_fee_lamports=int(cfg["priority_fee_lamports"]),
            intent_id=intent_id,
            journal=journal,
            dry_run=False,
        )

    try:
        decimals = rpc.get_mint_decimals(cand["mint"])
    except Exception:
        raw_bal, decimals = rpc.get_token_balance_raw(pubkey, cand["mint"])
    else:
        raw_bal, dec2 = rpc.get_token_balance_raw(pubkey, cand["mint"])
        if dec2 != decimals:
            log.warning("mint decimals %s != token-account decimals %s, using mint account", decimals, dec2)

    # On-chain fill: prefer settlement out_amount, then wallet delta.
    tokens = int(result.get("out_amount") or 0)
    if raw_bal > 0 and tokens <= 0:
        tokens = raw_bal
    if raw_bal > 0:
        # after a fresh buy into an empty ATA, remaining is the wallet balance
        tokens = raw_bal
    if tokens <= 0:
        log.error("买入已确认但对账未读到代币数量 sig=%s mint=%s", result.get("signature"), cand["mint"])
        return []

    fee_lamports = int(result.get("fee_lamports") or 0)
    settlement = result.get("settlement") or {}
    in_lamports = int(settlement.get("in_amount_raw") or result.get("in_amount") or amount)
    in_sol = float(lamports_to_sol(in_lamports)) if settlement.get("in_amount_raw") is not None else (in_lamports / 10**SOL_DECIMALS)
    # If settlement in_amount is SOL lamports spent excluding fee, use that as cost basis.
    try:
        avg = float(avg_price_sol(in_sol, tokens, decimals))
    except PrecisionError as e:
        log.error("拒绝写入持仓：无法安全计算均价: %s", e)
        return []

    pos = {
        "symbol": cand["symbol"],
        "mint": cand["mint"],
        "url": cand.get("url") or "",
        "entry_time": datetime.now(risk.TZ).isoformat(),
        "entry_tx": result.get("signature"),
        "intent_id": intent_id,
        "cost_sol": in_sol,
        "fee_lamports": fee_lamports,
        "original_amount": tokens,
        "remaining_amount": tokens,
        "decimals": int(decimals),
        "avg_price_sol": avg,
        "peak_price_sol": avg,
        "tp2_done": False,
        "tp3_done": False,
        "tp5_done": False,
        "trailing_active": False,
        "sl_price_sol": risk.stop_price(avg, avg, False) if avg else 0,
        "score": cand["score"],
        "status": "open",
        "fill_source": "on_chain",
    }
    opens[cand["mint"]] = pos
    pos_data["open"] = opens
    save_positions(pos_data, dry_run=False)
    daily["buys"] = int(daily.get("buys") or 0) + 1
    save_daily(daily, dry_run=False)
    now = time.time()
    alerted[cand["mint"]] = now
    scanner.save_alerted(data_paths(False)["alerted"], alerted)
    append_trade(
        {
            "side": "buy",
            "mint": cand["mint"],
            "symbol": cand["symbol"],
            "sol": in_sol,
            "tokens": tokens,
            "decimals": int(decimals),
            "avg_price_sol": avg,
            "tx": result.get("signature"),
            "api": result.get("api"),
            "score": cand["score"],
            "intent_id": intent_id,
            "fee_lamports": fee_lamports,
            "fill_source": "on_chain",
        },
        dry_run=False,
    )
    log.info(
        "买入成交 %s 花费 %.6f SOL 数量 ui=%s raw=%s decimals=%s 均价 %.12f SIG=%s",
        cand["symbol"],
        in_sol,
        raw_to_ui(tokens, decimals),
        tokens,
        decimals,
        avg,
        result.get("signature"),
    )
    return [pos]


def _sell_intent_id(pos: dict, mint: str, reasons: list[str], total_sell: int) -> str:
    entry = pos.get("entry_tx") or pos.get("intent_id") or "unknown"
    return f"sell:{mint}:{entry}:{','.join(reasons)}:{total_sell}"


def _execute_sells(kp, pubkey: str, mint: str, pos: dict, plan: risk.ExitPlan, dry_run: bool) -> tuple[dict, float]:
    """Execute planned sells via the same state machine as buys. Idempotent per intent."""
    cfg = load_config()
    remaining = int(pos.get("remaining_amount") or 0)
    if not dry_run:
        raw_bal, decimals = rpc.get_token_balance_raw(pubkey, mint)
        pos["decimals"] = decimals
        if raw_bal >= 0:
            remaining = raw_bal
            pos["remaining_amount"] = raw_bal

    total_sell = sum(s.amount for s in plan.sells)
    total_sell = min(total_sell, remaining)
    if total_sell <= 0:
        pos["peak_price_sol"] = plan.peak_price
        pos["sl_price_sol"] = plan.sl_price
        pos["trailing_active"] = plan.trailing_active
        pos["tp2_done"] = plan.tp2_done
        pos["tp3_done"] = plan.tp3_done
        pos["tp5_done"] = plan.tp5_done
        return pos, 0.0

    reasons = [s.reason for s in plan.sells]
    if dry_run:
        current_price = plan.multiple * float(pos["avg_price_sol"]) if pos.get("avg_price_sol") else 0
        dec = require_decimals(pos.get("decimals"))
        ui_sell = raw_to_ui(total_sell, dec)
        sol_out = float(ui_sell) * current_price
        allocated = risk.allocated_cost_sol(float(pos["cost_sol"]), int(pos["original_amount"]), total_sell)
        pnl = sol_out - allocated
        log.info(
            "[dry-run] 卖出 %s %s raw=%s 约 %.6f SOL 原因=%s 预估盈亏 %.6f（预估不是成交）",
            pos.get("symbol"),
            mint,
            total_sell,
            sol_out,
            ",".join(reasons),
            pnl,
        )
        append_trade(
            {
                "side": "sell",
                "mint": mint,
                "symbol": pos.get("symbol"),
                "tokens": total_sell,
                "sol": sol_out,
                "pnl_sol": pnl,
                "reasons": reasons,
                "fill_source": "quote_estimate_only",
            },
            dry_run=True,
        )
        remaining -= total_sell
        pos["remaining_amount"] = remaining
        pos["peak_price_sol"] = plan.peak_price
        pos["sl_price_sol"] = plan.sl_price
        pos["trailing_active"] = plan.trailing_active
        pos["tp2_done"] = plan.tp2_done
        pos["tp3_done"] = plan.tp3_done
        pos["tp5_done"] = plan.tp5_done
        if remaining <= 0 or plan.close_all:
            pos["status"] = "closed"
        return pos, pnl

    mode = current_mode(cfg)
    allowed, why = modes.allows_live_sell(mode, cfg)
    if (not allowed) or _sells_paused(cfg):
        log.warning("跳过实盘卖出 %s reasons=%s (%s)", pos.get("symbol"), ",".join(reasons), why if not allowed else "pause_new_sells=true")
        # Still refresh marks, but do not flip TP flags (that would skip a later real sell).
        pos["peak_price_sol"] = plan.peak_price
        pos["sl_price_sol"] = plan.sl_price
        pos["last_blocked_sell"] = reasons
        return pos, 0.0

    journal = get_journal(False)
    intent_id = _sell_intent_id(pos, mint, reasons, total_sell)
    locks.assert_no_in_flight_sell(journal, mint, intent_id)
    existing = journal.get_by_intent(intent_id)
    with locks.MintLock(mint):
        if existing and existing.get("status") in tx_journal.RESUME_STATES:
            log.warning("卖出意图已存在 intent=%s status=%s sig=%s，只恢复确认/对账", intent_id, existing.get("status"), existing.get("signature"))
            result = jupiter.resume_intent(journal, intent_id, pubkey, mint, SOL_MINT)
        else:
            result = jupiter.swap(
                kp,
                mint,
                SOL_MINT,
                total_sell,
                slippage_bps=int(cfg["max_slippage_bps"]),
                priority_fee_lamports=int(cfg["priority_fee_lamports"]),
                intent_id=intent_id,
                journal=journal,
                dry_run=False,
            )

    settlement = result.get("settlement") or {}
    out_lamports = int(settlement.get("out_amount_raw") or result.get("out_amount") or 0)
    # Prefer net SOL credit actually arriving in the wallet when available.
    if settlement.get("sol_delta_lamports") is not None:
        # sol_delta includes the fee (negative fee). For PnL we want net wallet credit.
        net = int(settlement["sol_delta_lamports"])
        sol_out = float(lamports_to_sol(net)) if net > 0 else float(lamports_to_sol(out_lamports))
        if net > 0:
            sol_out = float(lamports_to_sol(net))
        else:
            sol_out = float(lamports_to_sol(out_lamports))
    else:
        sol_out = float(lamports_to_sol(out_lamports))
    in_tokens = int(settlement.get("in_amount_raw") or result.get("in_amount") or total_sell)
    allocated = risk.allocated_cost_sol(float(pos["cost_sol"]), int(pos["original_amount"]), in_tokens)
    pnl = sol_out - allocated
    raw_bal, dec = rpc.get_token_balance_raw(pubkey, mint)
    pos["decimals"] = dec
    pos["remaining_amount"] = raw_bal
    pos["peak_price_sol"] = plan.peak_price
    pos["sl_price_sol"] = plan.sl_price
    pos["trailing_active"] = plan.trailing_active
    pos["tp2_done"] = plan.tp2_done
    pos["tp3_done"] = plan.tp3_done
    pos["tp5_done"] = plan.tp5_done
    pos["last_sell_tx"] = result.get("signature")
    pos["last_sell_intent"] = intent_id
    if raw_bal <= 0 or plan.close_all:
        pos["status"] = "closed"
        pos["remaining_amount"] = raw_bal
    append_trade(
        {
            "side": "sell",
            "mint": mint,
            "symbol": pos.get("symbol"),
            "tokens": in_tokens,
            "sol": sol_out,
            "pnl_sol": pnl,
            "reasons": reasons,
            "tx": result.get("signature"),
            "api": result.get("api"),
            "intent_id": intent_id,
            "fee_lamports": result.get("fee_lamports"),
            "fill_source": "on_chain",
        },
        dry_run=False,
    )
    log.info(
        "卖出成交 %s raw=%s 收回 %.6f SOL 盈亏 %.6f 原因=%s SIG=%s 剩余=%s",
        pos.get("symbol"),
        in_tokens,
        sol_out,
        pnl,
        ",".join(reasons),
        result.get("signature"),
        pos["remaining_amount"],
    )
    return pos, pnl


def check_positions(dry_run: bool = False) -> dict:
    setup_logging()
    cfg = load_config()
    lease_ok, lease_why = True, "ok"
    if not dry_run:
        import wallet_lease
        lease_ok, lease_why = wallet_lease.assert_may_trade("sell")
        if not lease_ok:
            log.error("拒绝实盘卖出（钱包管理锁）: %s", lease_why)
    try:
        pos_data = load_positions(dry_run)
    except PositionsError as e:
        log.error("拒绝管理持仓: %s", e)
        raise
    opens = open_positions(pos_data)
    if not opens:
        log.info("当前无持仓")
        return pos_data
    pubkey = public_key_str()
    kp = None if (dry_run or _sells_paused(cfg)) else load_keypair()
    daily = load_daily(dry_run)
    closed = pos_data.setdefault("closed", [])
    still = {}
    for mint, pos in list(opens.items()):
        try:
            price_sol, price_usd, info = price_in_sol(mint)
            remaining = int(pos.get("remaining_amount") or 0)
            if not dry_run:
                raw_bal, decimals = rpc.get_token_balance_raw(pubkey, mint)
                pos["decimals"] = decimals
                if raw_bal >= 0:
                    remaining = raw_bal
                    pos["remaining_amount"] = raw_bal
            if remaining <= 0:
                pos["status"] = "closed"
                pos["close_reason"] = "zero_balance"
                closed.append(pos)
                log.info("%s 余额为 0，标记已平仓", pos.get("symbol"))
                continue
            if price_sol <= 0:
                src = (info or {}).get("price_sol_source") or "unknown"
                log.warning("无法获取可靠 SOL 计价 %s %s (%s)，本轮跳过退出判断", pos.get("symbol"), mint, src)
                still[mint] = pos
                continue
            sane, why, expected = avg_price_is_sane(pos)
            if not sane:
                log.error("持仓 %s 均价异常（%s），拒绝自动止盈止损，等待对账", pos.get("symbol"), why)
                if expected is not None:
                    pos["expected_avg_price_sol"] = float(expected)
                still[mint] = pos
                continue
            plan = risk.plan_exits(
                avg_price=float(pos["avg_price_sol"]),
                peak_price=float(pos.get("peak_price_sol") or 0),
                current_price=price_sol,
                original_amount=int(pos["original_amount"]),
                remaining_amount=remaining,
                tp2_done=bool(pos.get("tp2_done")),
                tp3_done=bool(pos.get("tp3_done")),
                tp5_done=bool(pos.get("tp5_done")),
                trailing_active=bool(pos.get("trailing_active")),
            )
            pos["peak_price_sol"] = plan.peak_price
            pos["sl_price_sol"] = plan.sl_price
            pos["last_price_sol"] = price_sol
            pos["last_price_usd"] = price_usd
            pos["last_multiple"] = plan.multiple
            log.info(
                "持仓 %s 现价 %.12f SOL (约 $%.8f) 倍数 %.2f 止损 %.12f 峰值 %.12f",
                pos.get("symbol"),
                price_sol,
                price_usd,
                plan.multiple,
                plan.sl_price,
                plan.peak_price,
            )
            if plan.sells:
                if (not dry_run) and _sells_paused(cfg):
                    log.warning(
                        "pause_new_sells=true，检测到 %s 应卖出 %s，但本阶段不执行实盘卖出",
                        pos.get("symbol"),
                        ",".join(s.reason for s in plan.sells),
                    )
                    still[mint] = pos
                    continue
                if (not dry_run) and not lease_ok:
                    log.error(
                        "跳过 %s 自动卖出（钱包管理锁）: %s",
                        pos.get("symbol"),
                        lease_why,
                    )
                    still[mint] = pos
                    continue
                pos, pnl = _execute_sells(kp, pubkey, mint, pos, plan, dry_run)
                daily["realized_pnl_sol"] = float(daily.get("realized_pnl_sol") or 0) + pnl
                daily["sells"] = int(daily.get("sells") or 0) + 1
                save_daily(daily, dry_run=dry_run)
            if pos.get("status") == "closed" or int(pos.get("remaining_amount") or 0) <= 0:
                pos["status"] = "closed"
                closed.append(pos)
            else:
                still[mint] = pos
        except Exception:
            log.exception("检查持仓失败 mint=%s symbol=%s", mint, pos.get("symbol"))
            still[mint] = pos
    pos_data["open"] = still
    save_positions(pos_data, dry_run=dry_run)
    return pos_data


def main(argv=None) -> int:
    setup_logging()
    parser = argparse.ArgumentParser(description="Solana meme trader")
    parser.add_argument("cmd", choices=["scan-and-buy", "check-positions"])
    parser.add_argument("--dry-run", action="store_true")
    args = parser.parse_args(argv)
    if not WALLET_PATH.exists():
        log.error("找不到钱包文件 %s，请先运行 init_wallet.py", WALLET_PATH)
        return 1
    cfg = load_config()
    if args.cmd == "scan-and-buy":
        if _buys_paused(cfg) and not args.dry_run:
            log.warning("pause_new_buys=true，scan-and-buy 不会开新实盘仓")
        scan_and_buy(dry_run=args.dry_run)
    else:
        if _sells_paused(cfg) and not args.dry_run:
            log.warning("pause_new_sells=true，check-positions 只盯盘对账，不执行实盘卖出")
        check_positions(dry_run=args.dry_run)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
