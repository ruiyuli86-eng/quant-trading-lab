#!/usr/bin/env python3
"""Background loop: check positions every 30s, scan-and-buy every 10 minutes."""
from __future__ import annotations

import argparse
import filelock_portable
import wallet_lease
import logging
import sys
import time
from pathlib import Path

import modes
import trader
import heartbeat
from exit_only_preflight import run_preflight

ROOT = Path(__file__).resolve().parent
LOG_PATH = ROOT / "trader.log"


def setup() -> None:
    trader.setup_logging()
    root = logging.getLogger()
    # also write to trader.log; never log secrets
    if not any(isinstance(h, logging.FileHandler) and getattr(h, "baseFilename", "") == str(LOG_PATH) for h in trader.log.handlers):
        fh = logging.FileHandler(LOG_PATH, encoding="utf-8")
        fh.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(message)s"))
        trader.log.addHandler(fh)
    trader.log.info("daemon starting")



def _alert_gap(gap: dict, preflight: dict | None = None) -> None:
    try:
        import night_ops

        conn = night_ops.init_ops()
        night_ops.emit_alert(
            conn,
            "monitor_gap",
            f"持仓监控空窗 {gap.get('gap_sec')}s kind={gap.get('kind')} from={gap.get('from_ts')} to={gap.get('to_ts')}",
            {"gap": gap, "preflight": preflight},
        )
        conn.close()
    except Exception:
        trader.log.exception("monitor_gap 告警写入失败")


def _resume_or_start_reconcile(reason: str) -> dict:
    report = run_preflight()
    trader.log.info(
        "reconcile reason=%s ok=%s mismatch=%s issues=%s errors=%s",
        reason,
        report.get("ok"),
        report.get("mismatch"),
        report.get("issues"),
        report.get("errors"),
    )
    return report


def main(argv=None) -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--dry-run", action="store_true")
    args = parser.parse_args(argv)
    setup()
    lock_path = ROOT / "daemon.lock"
    lock_fp = open(lock_path, "a+")
    try:
        filelock_portable.acquire(lock_fp, blocking=False)
    except BlockingIOError:
        trader.log.error("daemon 已在运行（daemon.lock），拒绝启动第二个实例")
        return 1
    cfg = trader.load_config()
    mode = modes.load_config_mode(cfg)
    if not args.dry_run and mode in (modes.OBSERVE, modes.PAPER):
        trader.log.error("拒绝启动实盘 daemon：当前模式为 %s。请使用只读控制台 ./start.sh 或 --dry-run。", mode)
        return 1
    if not args.dry_run:
        ok_buy, _ = modes.allows_live_buy(mode, cfg)
        ok_sell, _ = modes.allows_live_sell(mode, cfg)
        if not (ok_buy or ok_sell):
            trader.log.error("拒绝启动实盘 daemon：模式 %s 未授权实盘买卖（pause 或缺少授权文件）", mode)
            return 1
    if not args.dry_run and (cfg.get("pause_new_buys") or cfg.get("pause_new_sells")):
        trader.log.warning(
            "实盘 daemon 启动时 pause_new_buys=%s pause_new_sells=%s（不会开新仓/自动卖出直到开关关闭）",
            cfg.get("pause_new_buys"),
            cfg.get("pause_new_sells"),
        )
    tracker = heartbeat.Tracker("exit_daemon")
    if not args.dry_run:
        try:
            owner = trader.public_key_str()
            lease, how = wallet_lease.acquire_lease(owner, mode)
            trader.log.info(
                "wallet lease %s instance=%s status=%s host=%s",
                how,
                lease.get("instance_id"),
                lease.get("status"),
                lease.get("hostname"),
            )
        except wallet_lease.ForeignLeaseError as e:
            trader.log.error("拒绝启动实盘 daemon（钱包管理锁冲突）: %s", e)
            return wallet_lease.LEASE_CONFLICT_EXIT
        except wallet_lease.LeaseError as e:
            trader.log.error("拒绝启动实盘 daemon（钱包管理锁）: %s", e)
            return wallet_lease.LEASE_CONFLICT_EXIT
        unknown, why = wallet_lease.foreign_chain_activity(owner)
        if unknown:
            trader.log.error("拒绝启动：链上存在本机日志未记录的签名（可能另一台机器仍在交易）: %s", unknown[:3])
            return wallet_lease.LEASE_CONFLICT_EXIT
        if why.startswith("rpc_error"):
            trader.log.error("拒绝启动：无法核对链上签名以排除双机交易 (%s)", why)
            return wallet_lease.LEASE_CONFLICT_EXIT
    start_pf = _resume_or_start_reconcile("daemon_start")
    if start_pf.get("issues") or start_pf.get("errors"):
        trader.log.error("启动对账未完全通过，仍将继续循环但 mismatch 时跳过自动卖出")
    tracker.checkpoint({"phase": "start", "ok": start_pf.get("ok")})
    pos_iv = int(cfg.get("position_check_seconds") or 30)
    scan_iv = int(cfg.get("scan_interval_seconds") or 600)
    last_scan = 0.0
    # first loop: status + position check, scan immediately once
    while True:
        t0 = time.time()
        gap = tracker.checkpoint({"phase": "loop"})
        lease_block = False
        if not args.dry_run:
            ok_lease, why_lease = wallet_lease.refresh_lease(trader.public_key_str())
            if not ok_lease:
                trader.log.error("钱包管理锁刷新失败，本轮跳过自动买卖: %s", why_lease)
                lease_block = True
        skip_sells = False
        if gap:
            trader.log.warning(
                "检测到监控空窗 %.1fs kind=%s from=%s to=%s（进程守护无法阻止云电脑休眠/挂起）",
                gap.get("gap_sec") or 0,
                gap.get("kind"),
                gap.get("from_ts"),
                gap.get("to_ts"),
            )
            pf = _resume_or_start_reconcile("monitor_gap_resume")
            _alert_gap(gap, pf)
            skip_sells = bool(pf.get("mismatch"))
        try:
            if lease_block and not args.dry_run:
                trader.log.error("钱包管理锁无效，本轮跳过 check_positions")
            elif skip_sells and not args.dry_run:
                trader.log.error("对账未通过，本轮跳过 check_positions 以免超卖")
            else:
                trader.check_positions(dry_run=args.dry_run)
        except Exception:
            trader.log.exception("check_positions 出错")
        if t0 - last_scan >= scan_iv or last_scan == 0:
            try:
                if lease_block and not args.dry_run:
                    trader.log.error("钱包管理锁无效，本轮跳过 scan_and_buy")
                else:
                    trader.scan_and_buy(dry_run=args.dry_run)
            except Exception:
                trader.log.exception("scan_and_buy 出错")
            last_scan = time.time()
        elapsed = time.time() - t0
        time.sleep(max(1, pos_iv - elapsed))
    return 0


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except KeyboardInterrupt:
        trader.log.info("daemon stopped")
        try:
            wallet_lease.release_lease()
        except Exception:
            pass
        raise SystemExit(0)
