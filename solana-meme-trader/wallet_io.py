"""Load the local Solana keypair. Never log or print secret bytes."""
from __future__ import annotations

import json
import os
from pathlib import Path

from solders.keypair import Keypair

ROOT = Path(__file__).resolve().parent
WALLET_PATH = Path(os.environ.get("WALLET_PATH", str(ROOT / "wallet.json")))


def load_keypair() -> Keypair:
    if not WALLET_PATH.exists():
        raise FileNotFoundError(f"wallet not found: {WALLET_PATH}")
    data = json.loads(WALLET_PATH.read_text())
    if not (
        isinstance(data, list)
        and len(data) == 64
        and all(isinstance(x, int) and 0 <= x <= 255 for x in data)
    ):
        raise ValueError("wallet.json is not a valid 64-byte key array")
    mode = WALLET_PATH.stat().st_mode & 0o777
    if mode & 0o077:
        os.chmod(WALLET_PATH, 0o600)
    return Keypair.from_bytes(bytes(data))


def public_key_str() -> str:
    return str(load_keypair().pubkey())


def wallet_perms() -> str:
    if not WALLET_PATH.exists():
        return "missing"
    return oct(WALLET_PATH.stat().st_mode & 0o777)
