"""Integer raw token amounts + Decimal conversion. Never treat unknown decimals as 0."""
from __future__ import annotations

from decimal import Decimal, ROUND_DOWN, InvalidOperation, getcontext

getcontext().prec = 50

LAMPORTS_PER_SOL = Decimal(10) ** 9
SOL_DECIMALS = 9
# SPL mint decimals is a u8; practically 0-18 inclusive. 0 is a valid precision.
MIN_DECIMALS = 0
MAX_DECIMALS = 18


class PrecisionError(ValueError):
    """Raised when mint decimals are unknown or invalid, or a conversion would be unsafe."""


def require_decimals(decimals) -> int:
    """Return a known decimals int. Refuse None/"" and out-of-range values.

    Decimals of 0 is valid and must not be confused with "unknown".
    """
    if decimals is None or decimals is False:
        raise PrecisionError("mint decimals unknown; refusing to default to 0")
    if isinstance(decimals, bool):
        raise PrecisionError("mint decimals unknown; refusing to default to 0")
    if isinstance(decimals, str) and decimals.strip() == "":
        raise PrecisionError("mint decimals unknown; refusing to default to 0")
    try:
        d = int(decimals)
    except (TypeError, ValueError) as e:
        raise PrecisionError(f"mint decimals invalid: {decimals!r}") from e
    if d < MIN_DECIMALS or d > MAX_DECIMALS:
        raise PrecisionError(f"mint decimals out of range: {d}")
    return d


def to_decimal(value) -> Decimal:
    if isinstance(value, Decimal):
        return value
    if value is None:
        raise PrecisionError("numeric value is missing")
    try:
        return Decimal(str(value))
    except (InvalidOperation, ValueError) as e:
        raise PrecisionError(f"not a number: {value!r}") from e


def raw_to_ui(raw: int, decimals: int) -> Decimal:
    d = require_decimals(decimals)
    return Decimal(int(raw)) / (Decimal(10) ** d)


def ui_to_raw(ui, decimals: int) -> int:
    d = require_decimals(decimals)
    scaled = to_decimal(ui) * (Decimal(10) ** d)
    return int(scaled.to_integral_value(rounding=ROUND_DOWN))


def lamports_to_sol(lamports: int) -> Decimal:
    return Decimal(int(lamports)) / LAMPORTS_PER_SOL


def sol_to_lamports(sol) -> int:
    scaled = to_decimal(sol) * LAMPORTS_PER_SOL
    return int(scaled.to_integral_value(rounding=ROUND_DOWN))


def avg_price_sol(cost_sol, raw_amount: int, decimals: int) -> Decimal:
    """Buy average price in SOL per UI token: cost_sol / ui_amount.

    Must never divide cost by the raw integer amount when decimals > 0.
    """
    ui = raw_to_ui(raw_amount, decimals)
    if ui <= 0:
        raise PrecisionError("ui amount must be positive to compute average price")
    return to_decimal(cost_sol) / ui


def multiple(current_price, avg_price) -> Decimal:
    avg = to_decimal(avg_price)
    if avg <= 0:
        return Decimal(0)
    return to_decimal(current_price) / avg


def as_float(value) -> float:
    return float(to_decimal(value))
