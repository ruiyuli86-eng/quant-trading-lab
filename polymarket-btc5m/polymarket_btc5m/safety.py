"""Launch gates. Live order posting is OFF unless every gate is explicitly opened."""
from __future__ import annotations

import os
from pathlib import Path

from . import config


class LivePostBlocked(PermissionError):
    """Raised whenever a write to the exchange is attempted while gated."""


def launch_readiness(stop_path: Path | None = None) -> dict:
    """Return ``{"blockers": [...]}``. An empty list means a live write is allowed."""
    stop_path = Path(config.STOP_PATH if stop_path is None else stop_path)
    blockers = []
    if stop_path.exists():
        blockers.append("LOCAL_EMERGENCY_STOP_MARKER")
    if os.environ.get("POLY_ENABLE_LIVE") != "I_UNDERSTAND_THE_RISK":
        blockers.append("PRODUCTION_EXECUTION_DISABLED")
    if config.active_signer() is None or config.active_funder() is None:
        blockers.append("WALLET_ADDRESSES_NOT_CONFIGURED")
    return {"blockers": blockers}
