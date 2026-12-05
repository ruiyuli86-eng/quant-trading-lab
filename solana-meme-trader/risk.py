"""Pure risk and take-profit / stop-loss calculations. No I/O, no secrets."""
from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime
from zoneinfo import ZoneInfo

TZ = ZoneInfo("Asia/Shanghai")

HARD_STOP_FRACTION = 0.70  # -30%
TRAIL_KEEP_FRACTION = 0.75  # peak retrace 25%
TP_LEVELS = (
    ("tp2", 2.0, 0.50),
    ("tp3", 3.0, 0.25),
    ("tp5", 5.0, 0.15),
)


def today_shanghai(now: datetime | None = None) -> str:
    now = now or datetime.now(TZ)
    if now.tzinfo is None:
        now = now.replace(tzinfo=TZ)
    return now.astimezone(TZ).strftime("%Y-%m-%d")


def can_open_position(
    sol_balance: float,
    buy_sol: float,
    min_reserve_sol: float,
    open_count: int,
    max_open_positions: int,
    realized_pnl_sol: float,
    daily_loss_limit_sol: float,
) -> tuple[bool, str]:
    if open_count >= max_open_positions:
        return False, "max_open_positions"
    if realized_pnl_sol <= -abs(daily_loss_limit_sol):
        return False, "daily_loss_limit"
    need = buy_sol + min_reserve_sol
    if sol_balance + 1e-9 < need:
        return False, "insufficient_balance"
    return True, "ok"


def circuit_breaker_on(realized_pnl_sol: float, daily_loss_limit_sol: float) -> bool:
    return realized_pnl_sol <= -abs(daily_loss_limit_sol)


def stop_price(avg_price: float, peak_price: float, trailing_active: bool) -> float:
    if trailing_active:
        return max(avg_price, peak_price * TRAIL_KEEP_FRACTION)
    return avg_price * HARD_STOP_FRACTION


@dataclass
class SellOrder:
    reason: str
    amount: int  # raw token units


@dataclass
class ExitPlan:
    peak_price: float
    sl_price: float
    trailing_active: bool
    tp2_done: bool
    tp3_done: bool
    tp5_done: bool
    multiple: float
    sells: list[SellOrder] = field(default_factory=list)
    close_all: bool = False


def plan_exits(
    avg_price: float,
    peak_price: float,
    current_price: float,
    original_amount: int,
    remaining_amount: int,
    tp2_done: bool,
    tp3_done: bool,
    tp5_done: bool,
    trailing_active: bool,
) -> ExitPlan:
    if avg_price <= 0 or current_price <= 0 or original_amount <= 0 or remaining_amount <= 0:
        peak = max(peak_price or 0, current_price or 0)
        return ExitPlan(
            peak_price=peak,
            sl_price=stop_price(avg_price, peak, trailing_active) if avg_price > 0 else 0,
            trailing_active=trailing_active,
            tp2_done=tp2_done,
            tp3_done=tp3_done,
            tp5_done=tp5_done,
            multiple=0.0,
        )

    peak = max(peak_price or 0, current_price)
    multiple = current_price / avg_price
    flags = {"tp2": tp2_done, "tp3": tp3_done, "tp5": tp5_done}
    remaining = int(remaining_amount)
    sells: list[SellOrder] = []

    for name, mult, frac in TP_LEVELS:
        if flags[name] or multiple < mult:
            continue
        amt = int(original_amount * frac)
        amt = min(amt, remaining)
        if amt > 0:
            sells.append(SellOrder(reason=name, amount=amt))
            remaining -= amt
        flags[name] = True
        if name == "tp2":
            trailing_active = True

    sl = stop_price(avg_price, peak, trailing_active)
    close_all = False
    if remaining > 0 and current_price <= sl:
        reason = "sl_trail" if trailing_active else "sl_hard"
        sells.append(SellOrder(reason=reason, amount=remaining))
        remaining = 0
        close_all = True

    return ExitPlan(
        peak_price=peak,
        sl_price=sl,
        trailing_active=trailing_active,
        tp2_done=flags["tp2"],
        tp3_done=flags["tp3"],
        tp5_done=flags["tp5"],
        multiple=multiple,
        sells=sells,
        close_all=close_all,
    )


def allocated_cost_sol(cost_sol: float, original_amount: int, sold_amount: int) -> float:
    if original_amount <= 0:
        return 0.0
    return cost_sol * (sold_amount / original_amount)
