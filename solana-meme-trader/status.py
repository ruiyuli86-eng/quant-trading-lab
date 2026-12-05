#!/usr/bin/env python3
"""Print wallet public key, SOL balance, circuit breaker, PnL and open positions."""
from __future__ import annotations

import json
import sys
from pathlib import Path

import risk
import rpc
import trader
from amounts import PrecisionError, raw_to_ui
from wallet_io import WALLET_PATH, public_key_str, wallet_perms


def main() -> int:
    if not WALLET_PATH.exists():
        print(f"找不到钱包文件: {WALLET_PATH}")
        return 1
    cfg = trader.load_config()
    pubkey = public_key_str()
    lamports, sol = rpc.get_sol_balance(pubkey)
    daily = trader.load_daily(dry_run=False)
    try:
        pos_data = trader.load_positions(dry_run=False)
    except trader.PositionsError as e:
        print(f"持仓文件异常，拒绝当作空仓展示: {e}")
        return 1
    opens = trader.open_positions(pos_data)
    cb = risk.circuit_breaker_on(
        float(daily.get("realized_pnl_sol") or 0),
        float(cfg["daily_loss_limit_sol"]),
    )
    print("=" * 52)
    print("Solana Meme 自动交易状态")
    print("=" * 52)
    print(f"公钥地址     : {pubkey}")
    print(f"密钥文件     : {WALLET_PATH}")
    print(f"文件权限     : {wallet_perms()}")
    print(f"SOL 余额     : {sol:.9f} SOL  ({lamports} lamports)")
    print(f"今日日期     : {daily.get('date')} (Asia/Shanghai)")
    print(f"运行模式     : {cfg.get('run_mode', 'OBSERVE')}")
    print(f"今日已实现盈亏: {float(daily.get('realized_pnl_sol') or 0):+.6f} SOL")
    print(f"日亏熔断     : {'已触发，停止开新仓' if cb else '未触发'}")
    print(f"暂停新开仓   : {'是 (pause_new_buys)' if cfg.get('pause_new_buys') else '否'}")
    print(f"暂停自动卖出 : {'是 (pause_new_sells)' if cfg.get('pause_new_sells') else '否'}")
    print(f"买入/卖出次数 : {daily.get('buys', 0)} / {daily.get('sells', 0)}")
    print(f"当前持仓数   : {len(opens)} / {cfg['max_open_positions']}")
    print("-" * 52)
    if not opens:
        print("当前没有持仓。")
    else:
        for mint, pos in opens.items():
            avg = float(pos.get("avg_price_sol") or 0)
            remaining = int(pos.get("remaining_amount") or 0)
            try:
                price_sol, price_usd, info = trader.price_in_sol(mint)
            except Exception:
                price_sol, price_usd, info = float(pos.get("last_price_sol") or 0), float(pos.get("last_price_usd") or 0), None
            try:
                dec = int(pos.get("decimals"))
                ui_remaining = raw_to_ui(remaining, dec)
            except (PrecisionError, TypeError, ValueError):
                print(f"• {pos.get('symbol')}  {mint}")
                print("  精度未知或无效，拒绝把 raw 数量当作 UI 展示")
                continue
            multiple = (price_sol / avg) if avg and price_sol else 0
            u_pnl = (price_sol - avg) * float(ui_remaining) if price_sol and avg else 0
            src = (info or {}).get("price_sol_source") or ""
            print(f"• {pos.get('symbol')}  {mint}")
            print(f"  成本 {float(pos.get('cost_sol') or 0):.6f} SOL  剩余 {float(ui_remaining):,.4f} (raw {remaining}, decimals {dec})")
            print(f"  均价 {avg:.12f} SOL  现价 {price_sol:.12f} SOL  (${price_usd:.8f}) {src}")
            print(f"  倍数 {multiple:.2f}x  浮盈浮亏 {u_pnl:+.6f} SOL  止损 {float(pos.get('sl_price_sol') or 0):.12f}")
            print(f"  TP 2x/3x/5x: {pos.get('tp2_done')}/{pos.get('tp3_done')}/{pos.get('tp5_done')}  移动止损: {pos.get('trailing_active')}")
            sane, why, expected = trader.avg_price_is_sane(pos)
            if not sane:
                print(f"  警告: 均价异常 {why}")
    print("-" * 52)
    print("风控: 单笔 {:.2f} SOL, 保留 {:.2f} SOL, 最多 {} 仓, 日亏 {:.2f} SOL 熔断, 评分>={}, 滑点 {} bps".format(
        cfg["buy_sol"], cfg["min_reserve_sol"], cfg["max_open_positions"],
        cfg["daily_loss_limit_sol"], cfg["min_score"], cfg["max_slippage_bps"],
    ))
    if sol < float(cfg["buy_sol"]) + float(cfg["min_reserve_sol"]):
        need = float(cfg["buy_sol"]) + float(cfg["min_reserve_sol"])
        print(f"提示: 余额不足以开仓。请向上述公钥转入至少 {need:.2f} SOL（建议 0.5 SOL，走 Solana 主网），然后执行 ./start.sh")
    print("=" * 52)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
