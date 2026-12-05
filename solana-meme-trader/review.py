"""Periodic strategy review. Suggestions become new experiment versions only — never overwrite S0, never change live limits."""
from __future__ import annotations

import json
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

import metrics
import paper_config as cfg

TZ = ZoneInfo("Asia/Shanghai")
REPORT_DIR = cfg.PAPER_DIR / "reviews"


def _now() -> str:
    return datetime.now(TZ).isoformat()


def suggest(row: dict) -> list[str]:
    tips = []
    sells = row.get("sell_fills") or 0
    if sells < 20:
        tips.append("样本过小，暂不改参数，继续模拟收集成交。")
    pf = row.get("profit_factor")
    if sells >= 20 and pf is not None and pf < cfg.EVAL_MIN_PF:
        if row.get("strategy_id") == "S0":
            tips.append("S0 为基准，不得覆盖。可另开 S0.short / S0.trail 等独立实验版本对比。")
        else:
            tips.append(f"利润因子 {pf:.2f} < {cfg.EVAL_MIN_PF}，建议作为 {row['strategy_id']}.v2 实验收紧入场，而不是改基准。")
    if (row.get("max_drawdown_sol") or 0) > cfg.EVAL_MAX_DRAWDOWN_SOL:
        tips.append("回撤超过模拟预算，建议降低同时持仓或收紧止损（仅新实验版本）。")
    if (row.get("fail_rate") or 0) > 0.4:
        tips.append("成交失败率偏高，优先检查报价可用性与流动性过滤，而不是调收益目标。")
    if not tips:
        tips.append("维持当前参数，继续样本外模拟。不得自动人工批准，不得改实盘权限。")
    return tips


def generate(conn, path: Path | None = None) -> dict:
    board = metrics.leaderboard(conn)
    ts = _now()
    lines = [f"# 策略复盘 {ts} (Asia/Shanghai)", "", "评估门槛（非盈利保证）：完整模拟成交 ≥200、扣成本净收益为正、PF≥1.3、回撤在预算内。", ""]
    suggestions = {}
    for row in board:
        tips = suggest(row)
        suggestions[row["strategy_id"]] = tips
        lines.append(f"## {row['strategy_id']} {row.get('name')}")
        lines.append(
            f"- 权益 {row.get('equity_sol'):.4f} SOL  已实现 {row.get('realized_pnl_sol'):.4f}  未实现 {row.get('unrealized_pnl_sol'):.4f}"
        )
        lines.append(
            f"- 胜率 {row.get('win_rate')}  PF {row.get('profit_factor')}  最大回撤 {row.get('max_drawdown_sol'):.4f}  成交卖出 {row.get('sell_fills')}"
        )
        lines.append(f"- 信号 {row.get('signals')}  拒绝 {row.get('rejected')}  失败 {row.get('failed')}")
        for t in tips:
            lines.append(f"- 建议：{t}")
        lines.append("")
    try:
        import mark_paper_gaps
        n = len(mark_paper_gaps.marked_fill_ids())
        if n:
            lines.append(f"监控中断期已标记模拟成交 {n} 笔，不作为正常连续运行样本。重点观察 S2/S0；S1 不进入实盘候选。")
            lines.append("")
    except Exception:
        pass
    text = "\n".join(lines) + "\n"
    REPORT_DIR.mkdir(parents=True, exist_ok=True)
    path = path or (REPORT_DIR / f"review-{datetime.now(TZ).strftime('%Y%m%d-%H%M%S')}.md")
    path.write_text(text)
    conn.execute(
        "INSERT INTO review_reports (strategy_id, ts, summary, suggestions_json, path) VALUES (?,?,?,?,?)",
        (None, ts, text[:2000], json.dumps(suggestions, ensure_ascii=False), str(path)),
    )
    return {"path": str(path), "suggestions": suggestions, "leaderboard": board, "ts": ts}
