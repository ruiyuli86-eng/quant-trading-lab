"""Exit profiles used as independent experimental variants. Few parameters."""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Literal

import paper_config as cfg
import risk

Profile = Literal["ladder", "short", "trail", "time", "flow"]


@dataclass
class PaperSell:
    reason: str
    fraction_of_remaining: float | None = None
    amount_raw: int | None = None


@dataclass
class PaperExitPlan:
    profile: str
    sells: list[PaperSell] = field(default_factory=list)
    close_all: bool = False
    peak_price: float = 0.0
    sl_price: float = 0.0
    trailing_active: bool = False
    tp2_done: bool = False
    tp3_done: bool = False
    tp5_done: bool = False
    multiple: float = 0.0
    notes: str = ""


def _mult(price: float, avg: float) -> float:
    if avg <= 0 or price <= 0:
        return 0.0
    return price / avg


def plan(profile: str, pos: dict, current_price: float, now_ts: float, flow_ratio: float | None = None) -> PaperExitPlan:
    avg = float(pos.get("avg_price_sol") or 0)
    peak = max(float(pos.get("peak_price_sol") or 0), current_price or 0)
    remaining = int(pos.get("remaining_amount_raw") or 0)
    original = int(pos.get("original_amount_raw") or 0)
    entry_ts = pos.get("entry_ts_unix") or pos.get("entry_ts")
    held_min = 0.0
    if isinstance(entry_ts, (int, float)):
        held_min = max(0.0, (now_ts - float(entry_ts)) / 60.0)
    elif pos.get("held_minutes") is not None:
        held_min = float(pos["held_minutes"])
    multiple = _mult(current_price, avg)
    profile = profile or "ladder"

    if profile == "ladder":
        base = risk.plan_exits(
            avg_price=avg,
            peak_price=peak,
            current_price=current_price,
            original_amount=original,
            remaining_amount=remaining,
            tp2_done=bool(pos.get("tp2_done")),
            tp3_done=bool(pos.get("tp3_done")),
            tp5_done=bool(pos.get("tp5_done")),
            trailing_active=bool(pos.get("trailing_active")),
        )
        sells = [PaperSell(reason=s.reason, amount_raw=s.amount) for s in base.sells]
        return PaperExitPlan(
            profile="ladder",
            sells=sells,
            close_all=base.close_all,
            peak_price=base.peak_price,
            sl_price=base.sl_price,
            trailing_active=base.trailing_active,
            tp2_done=base.tp2_done,
            tp3_done=base.tp3_done,
            tp5_done=base.tp5_done,
            multiple=base.multiple,
            notes="original ladder",
        )

    plan_out = PaperExitPlan(profile=profile, peak_price=peak, multiple=multiple)

    if profile == "short":
        sl = avg * (1 + cfg.SHORT_STOP_PCT) if avg else 0
        plan_out.sl_price = sl
        if remaining > 0 and current_price > 0 and avg > 0:
            if (current_price - avg) / avg >= cfg.SHORT_TP_PCT and not pos.get("short_tp_done"):
                amt = int(remaining * cfg.SHORT_SELL_FRAC)
                if amt > 0:
                    plan_out.sells.append(PaperSell(reason="short_tp", amount_raw=amt))
                    remaining -= amt
                    plan_out.notes = "short +40% take"
            if remaining > 0 and (current_price <= sl or held_min >= cfg.SHORT_MAX_HOLD_MIN):
                why = "short_time" if held_min >= cfg.SHORT_MAX_HOLD_MIN else "short_stop"
                plan_out.sells.append(PaperSell(reason=why, amount_raw=remaining))
                plan_out.close_all = True
        return plan_out

    if profile == "trail":
        armed = bool(pos.get("trailing_active")) or (avg > 0 and current_price >= avg * (1 + cfg.TRAIL_ARM_PCT))
        plan_out.trailing_active = armed
        sl = (peak * (1 - cfg.TRAIL_RETRACE_PCT)) if armed else (avg * 0.70 if avg else 0)
        if armed and avg:
            sl = max(avg, sl)
        plan_out.sl_price = sl
        if remaining > 0 and current_price > 0 and sl and current_price <= sl:
            plan_out.sells.append(PaperSell(reason="trail_stop", amount_raw=remaining))
            plan_out.close_all = True
        return plan_out

    if profile == "time":
        sl = avg * (1 + cfg.TIME_HARD_STOP_PCT) if avg else 0
        plan_out.sl_price = sl
        if remaining > 0 and current_price > 0:
            if sl and current_price <= sl:
                plan_out.sells.append(PaperSell(reason="time_hard_stop", amount_raw=remaining))
                plan_out.close_all = True
            elif held_min >= cfg.TIME_MAX_HOLD_MIN:
                plan_out.sells.append(PaperSell(reason="time_max_hold", amount_raw=remaining))
                plan_out.close_all = True
        return plan_out

    if profile == "flow":
        sl = avg * 0.70 if avg else 0
        plan_out.sl_price = sl
        if remaining > 0 and current_price > 0:
            if sl and current_price <= sl:
                plan_out.sells.append(PaperSell(reason="flow_price_stop", amount_raw=remaining))
                plan_out.close_all = True
            elif flow_ratio is not None and flow_ratio < cfg.FLOW_EXIT_RATIO:
                plan_out.sells.append(PaperSell(reason="flow_anomaly", amount_raw=remaining))
                plan_out.close_all = True
        return plan_out

    raise ValueError(f"unknown exit profile {profile}")
