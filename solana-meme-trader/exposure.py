"""Wallet available-balance, fee reserve, exposure cap, and pending-order reservation."""
from __future__ import annotations

from dataclasses import dataclass

import modes
import risk


@dataclass
class ExposureSnapshot:
    sol_balance: float
    open_cost_sol: float
    pending_reserved_sol: float
    exposure_sol: float
    max_exposure_sol: float
    available_sol: float
    min_reserve_sol: float
    buy_sol: float
    open_count: int
    max_open_positions: int
    realized_pnl_sol: float
    daily_loss_limit_sol: float
    ok: bool
    reason: str

    def as_dict(self) -> dict:
        return self.__dict__.copy()


def open_cost(positions: dict) -> float:
    total = 0.0
    for pos in (positions or {}).values():
        if pos.get("status") == "closed":
            continue
        rem = int(pos.get("remaining_amount") or 0)
        orig = int(pos.get("original_amount") or 0)
        cost = float(pos.get("cost_sol") or 0)
        if orig > 0 and rem >= 0:
            total += risk.allocated_cost_sol(cost, orig, rem)
        else:
            total += cost
    return total


def evaluate(
    *,
    sol_balance: float,
    open_positions: dict,
    pending_reserved_sol: float,
    realized_pnl_sol: float,
    cfg: dict,
) -> ExposureSnapshot:
    limits = modes.locked_limits(cfg)
    buy = limits["buy_sol"]
    reserve = limits["min_reserve_sol"]
    max_pos = limits["max_open_positions"]
    daily = limits["daily_loss_limit_sol"]
    max_expo = limits["max_exposure_sol"]
    cost = open_cost(open_positions)
    pending = max(0.0, float(pending_reserved_sol or 0))
    exposure = cost + pending
    available = float(sol_balance) - reserve - pending
    open_count = sum(1 for p in (open_positions or {}).values() if p.get("status") != "closed")

    ok, reason = risk.can_open_position(
        sol_balance=float(sol_balance) - pending,
        buy_sol=buy,
        min_reserve_sol=reserve,
        open_count=open_count,
        max_open_positions=max_pos,
        realized_pnl_sol=float(realized_pnl_sol or 0),
        daily_loss_limit_sol=daily,
    )
    if ok and exposure + buy > max_expo + 1e-12:
        ok, reason = False, "max_exposure"
    if ok and available + 1e-9 < buy:
        ok, reason = False, "insufficient_available_after_reserve"
    return ExposureSnapshot(
        sol_balance=float(sol_balance),
        open_cost_sol=cost,
        pending_reserved_sol=pending,
        exposure_sol=exposure,
        max_exposure_sol=max_expo,
        available_sol=available,
        min_reserve_sol=reserve,
        buy_sol=buy,
        open_count=open_count,
        max_open_positions=max_pos,
        realized_pnl_sol=float(realized_pnl_sol or 0),
        daily_loss_limit_sol=daily,
        ok=ok,
        reason=reason if not ok else "ok",
    )
