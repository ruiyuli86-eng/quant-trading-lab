"""Pre-trade fee estimates and post-trade on-chain net proceeds."""
from __future__ import annotations

from dataclasses import dataclass, asdict

from amounts import LAMPORTS_PER_SOL, lamports_to_sol

# Typical ATA rent-exempt minimum (lamports). Used only as a pre-trade estimate.
DEFAULT_ATA_RENT_LAMPORTS = 2_039_280
DEFAULT_BASE_FEE_LAMPORTS = 5000


@dataclass
class FeeEstimate:
    amount_lamports: int
    priority_fee_lamports: int
    base_fee_lamports: int
    ata_rent_lamports: int
    slippage_bps: int
    slippage_buffer_lamports: int
    total_reserve_lamports: int
    notes: str = ""

    @property
    def total_reserve_sol(self) -> float:
        return float(lamports_to_sol(self.total_reserve_lamports))

    def as_dict(self) -> dict:
        d = asdict(self)
        d["total_reserve_sol"] = self.total_reserve_sol
        return d


def estimate_buy_fees(
    amount_lamports: int,
    *,
    priority_fee_lamports: int = 100_000,
    max_tx_fee_lamports: int = 1_000_000,
    rent_buffer_lamports: int = 5_000_000,
    slippage_bps: int = 500,
    include_ata_rent: bool = True,
) -> FeeEstimate:
    """SOL needed on top of the swap input before sending a buy.

    The engine already keeps min_reserve_sol (0.02) as a wallet floor. This
    estimate is used for outflow caps and exposure reservation.
    """
    base = DEFAULT_BASE_FEE_LAMPORTS
    prio = int(priority_fee_lamports)
    # Cap the fee portion we are willing to spend by config.
    fee_cap = max(int(max_tx_fee_lamports), base + prio)
    ata = DEFAULT_ATA_RENT_LAMPORTS if include_ata_rent else 0
    # Slippage on a buy is paid in fewer tokens out, not extra SOL in. Buffer 0.
    slip = 0
    # Reserve fees + rent buffer so a buy cannot drain the gas reserve.
    total = int(amount_lamports) + min(base + prio, fee_cap) + int(rent_buffer_lamports)
    return FeeEstimate(
        amount_lamports=int(amount_lamports),
        priority_fee_lamports=prio,
        base_fee_lamports=base,
        ata_rent_lamports=ata,
        slippage_bps=int(slippage_bps),
        slippage_buffer_lamports=slip,
        total_reserve_lamports=total,
        notes="pre-trade estimate; fills come from on-chain pre/post balances",
    )


def estimate_sell_fees(
    *,
    priority_fee_lamports: int = 100_000,
    max_tx_fee_lamports: int = 1_000_000,
    slippage_bps: int = 500,
) -> FeeEstimate:
    base = DEFAULT_BASE_FEE_LAMPORTS
    prio = int(priority_fee_lamports)
    fee_cap = max(int(max_tx_fee_lamports), base + prio)
    total = min(base + prio, fee_cap)
    return FeeEstimate(
        amount_lamports=0,
        priority_fee_lamports=prio,
        base_fee_lamports=base,
        ata_rent_lamports=0,
        slippage_bps=int(slippage_bps),
        slippage_buffer_lamports=0,
        total_reserve_lamports=total,
        notes="sell spends tokens; SOL reserve is for fees only",
    )


def net_sol_from_settlement(settlement: dict, side: str) -> tuple[int, dict]:
    """Net wallet SOL credit (sell) or debit excluding ATA rent (buy).

    Returns (net_lamports, breakdown). Positive means the wallet gained SOL.
    """
    fee = int(settlement.get("fee_lamports") or 0)
    ata = int(settlement.get("ata_rent_lamports") or 0)
    sol_delta = settlement.get("sol_delta_lamports")
    if sol_delta is None:
        sol_delta = settlement.get("net_sol_delta_lamports")
    sol_delta = int(sol_delta or 0)
    # ATA rent is a deposit/refund, not PnL.
    # Wallet sol_delta already includes fee and rent. Economic net ≈ sol_delta - ata_rent.
    economic = sol_delta - ata
    breakdown = {
        "sol_delta_lamports": sol_delta,
        "fee_lamports": fee,
        "ata_rent_lamports": ata,
        "economic_net_lamports": economic,
        "economic_net_sol": float(lamports_to_sol(economic)),
        "side": side,
    }
    return economic, breakdown
