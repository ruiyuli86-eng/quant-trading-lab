"""Runtime configuration. Everything sensitive comes from environment variables.

Nothing in this repository stores keys, API credentials or wallet addresses.
Copy ``.env.example`` to ``.env`` (git-ignored) and export it into your shell.
"""
from __future__ import annotations

import os
import re
from decimal import Decimal
from pathlib import Path

HOST = os.environ.get("POLY_CLOB_HOST", "https://clob.polymarket.com").rstrip("/")
GAMMA = os.environ.get("POLY_GAMMA_URL", "https://gamma-api.polymarket.com/markets")
CHAIN_ID = 137

ADDRESS = re.compile(r"0x[0-9a-fA-F]{40}")
ORDER_ID = re.compile(r"0x[0-9a-fA-F]{64}")

# Hard cap on the cash committed by a single order (USDC, fees included).
MARKET_CAP = Decimal(os.environ.get("POLY_MARKET_CAP_USDC", "2"))

# Existence of this file blocks every live write. Touch it to stop the bot.
STOP_PATH = Path(os.environ.get("POLY_STOP_FILE", "./STOP_LIVE"))


def _address(name: str) -> str | None:
    value = os.environ.get(name, "").strip()
    if not value:
        return None
    if not ADDRESS.fullmatch(value):
        raise ValueError(f"{name} is not a 0x-prefixed 20-byte address")
    return value.lower()


def active_signer() -> str | None:
    """EOA that signs (POLY_SIGNER_ADDRESS)."""
    return _address("POLY_SIGNER_ADDRESS")


def active_funder() -> str | None:
    """Deposit wallet that holds funds (POLY_FUNDER_ADDRESS)."""
    return _address("POLY_FUNDER_ADDRESS")
