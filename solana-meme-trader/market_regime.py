"""Market regime recorder: active / range / ebb / anomaly. PAPER comparison only."""
from __future__ import annotations

import json
from datetime import datetime
from zoneinfo import ZoneInfo

TZ = ZoneInfo("Asia/Shanghai")

ACTIVE = "active"
RANGE = "range"      # 震荡
EBB = "ebb"          # 退潮
ANOMALY = "anomaly"
UNKNOWN = "unknown"


def classify(stats: dict) -> tuple[str, float, str]:
    """Classify from contemporaneous market stats (no future data).

    Expected keys (any subset):
      sol_change_15m, sol_change_1h, sol_vol_ratio (current vs avg),
      universe_median_chg_h1, universe_median_vol_ratio, error_rate
    """
    err = float(stats.get("error_rate") or 0)
    if err >= 0.5 or stats.get("anomaly_flag"):
        return ANOMALY, min(1.0, 0.5 + err), "high data-error or explicit anomaly flag"
    ch1 = stats.get("sol_change_1h")
    volr = float(stats.get("sol_vol_ratio") or stats.get("universe_median_vol_ratio") or 0)
    med = stats.get("universe_median_chg_h1")
    if ch1 is None and med is None and volr == 0:
        return UNKNOWN, 0.0, "insufficient market stats"
    move = abs(float(ch1 if ch1 is not None else med or 0))
    signed = float(ch1 if ch1 is not None else med or 0)
    if volr >= 3.0 and move >= 3.0:
        return ANOMALY, 0.7, f"volume x{volr:.1f} and move {signed:.1f}%"
    if volr >= 1.3 and signed >= 1.0:
        return ACTIVE, min(1.0, 0.4 + 0.1 * volr), f"expanded volume x{volr:.1f}, 1h {signed:.1f}%"
    if volr <= 0.7 and signed <= 0:
        return EBB, min(1.0, 0.4 + 0.2 * (0.7 - volr)), f"shrinking volume x{volr:.1f}, 1h {signed:.1f}%"
    return RANGE, 0.5, f"contained move {signed:.1f}% vol x{volr:.1f}"


def record(conn, stats: dict) -> dict:
    regime, conf, reason = classify(stats)
    ts = datetime.now(TZ).isoformat()
    conn.execute(
        "INSERT INTO market_regimes (ts, regime, confidence, reason, payload_json) VALUES (?,?,?,?,?)",
        (ts, regime, conf, reason, json.dumps(stats, ensure_ascii=False, default=str)),
    )
    return {"ts": ts, "regime": regime, "confidence": conf, "reason": reason}


def latest(conn) -> dict | None:
    row = conn.execute("SELECT * FROM market_regimes ORDER BY id DESC LIMIT 1").fetchone()
    return dict(row) if row else None
