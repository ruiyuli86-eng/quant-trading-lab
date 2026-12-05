"""Runtime modes. Default is always OBSERVE. LIVE / EXIT_ONLY require explicit auth files."""
from __future__ import annotations

import json
from datetime import datetime
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

TZ = ZoneInfo("Asia/Shanghai")
ROOT = Path(__file__).resolve().parent

OBSERVE = "OBSERVE"
PAPER = "PAPER"
EXIT_ONLY = "EXIT_ONLY"
LIVE = "LIVE"

ALL_MODES = (OBSERVE, PAPER, EXIT_ONLY, LIVE)
DEFAULT_MODE = OBSERVE

# Capital limits are locked; the engine refuses any enlargement.
LOCKED_LIMITS = {
    "buy_sol": 0.1,
    "min_reserve_sol": 0.02,
    "max_open_positions": 3,
    "daily_loss_limit_sol": 0.3,
}

LIVE_AUTH_FILE = ROOT / "LIVE_AUTHORIZATION"
EXIT_ONLY_AUTH_FILE = ROOT / "EXIT_ONLY_AUTHORIZATION"


class ModeError(RuntimeError):
    pass


class LimitsError(RuntimeError):
    pass


def _now() -> str:
    return datetime.now(TZ).isoformat()


def normalize_mode(value: Any) -> str:
    if value is None or value == "":
        return DEFAULT_MODE
    mode = str(value).strip().upper()
    if mode not in ALL_MODES:
        raise ModeError(f"unknown run_mode {value!r}; defaulting is refused so the caller can fall back to OBSERVE")
    return mode


def auth_file_for(mode: str) -> Path | None:
    if mode == LIVE:
        return LIVE_AUTH_FILE
    if mode == EXIT_ONLY:
        return EXIT_ONLY_AUTH_FILE
    return None


def mode_is_authorized(mode: str) -> tuple[bool, str]:
    mode = normalize_mode(mode)
    auth = auth_file_for(mode)
    if auth is None:
        return True, "no extra authorization required"
    if not auth.exists():
        return False, f"{mode} requires explicit authorization file {auth.name} (not present)"
    return True, "authorization file present"


def locked_limits(cfg: dict | None = None) -> dict:
    """Return effective limits, never larger than the locked caps.

    If config tries to raise a limit, the larger value is ignored and the lock wins.
    """
    cfg = cfg or {}
    buy = min(float(cfg.get("buy_sol", LOCKED_LIMITS["buy_sol"])), LOCKED_LIMITS["buy_sol"])
    reserve = max(float(cfg.get("min_reserve_sol", LOCKED_LIMITS["min_reserve_sol"])), LOCKED_LIMITS["min_reserve_sol"])
    # reserve may not be lowered; buy / max positions / daily loss may not be raised
    max_pos = min(int(cfg.get("max_open_positions", LOCKED_LIMITS["max_open_positions"])), LOCKED_LIMITS["max_open_positions"])
    daily = min(float(cfg.get("daily_loss_limit_sol", LOCKED_LIMITS["daily_loss_limit_sol"])), LOCKED_LIMITS["daily_loss_limit_sol"])
    max_exposure = max_pos * buy
    return {
        "buy_sol": buy,
        "min_reserve_sol": reserve,
        "max_open_positions": max_pos,
        "daily_loss_limit_sol": daily,
        "max_exposure_sol": max_exposure,
    }


def limits_tampered(cfg: dict) -> list[str]:
    issues = []
    if float(cfg.get("buy_sol", 0)) > LOCKED_LIMITS["buy_sol"] + 1e-12:
        issues.append(f"buy_sol {cfg.get('buy_sol')} exceeds lock {LOCKED_LIMITS['buy_sol']}")
    if int(cfg.get("max_open_positions", 0)) > LOCKED_LIMITS["max_open_positions"]:
        issues.append(f"max_open_positions {cfg.get('max_open_positions')} exceeds lock {LOCKED_LIMITS['max_open_positions']}")
    if float(cfg.get("daily_loss_limit_sol", 0)) > LOCKED_LIMITS["daily_loss_limit_sol"] + 1e-12:
        issues.append(
            f"daily_loss_limit_sol {cfg.get('daily_loss_limit_sol')} exceeds lock {LOCKED_LIMITS['daily_loss_limit_sol']}"
        )
    if cfg.get("min_reserve_sol") is not None and float(cfg["min_reserve_sol"]) < LOCKED_LIMITS["min_reserve_sol"] - 1e-12:
        issues.append(f"min_reserve_sol {cfg.get('min_reserve_sol')} is below lock {LOCKED_LIMITS['min_reserve_sol']}")
    if cfg.get("max_exposure_sol") is not None and float(cfg["max_exposure_sol"]) > LOCKED_LIMITS["max_open_positions"] * LOCKED_LIMITS["buy_sol"] + 1e-12:
        issues.append(f"max_exposure_sol {cfg.get('max_exposure_sol')} exceeds lock")
    return issues


def load_config_mode(cfg: dict | None = None) -> str:
    if cfg is None:
        cfg = json.loads((ROOT / "config.json").read_text())
    try:
        mode = normalize_mode(cfg.get("run_mode", DEFAULT_MODE))
    except ModeError:
        return DEFAULT_MODE
    ok, why = mode_is_authorized(mode)
    if not ok:
        return DEFAULT_MODE
    return mode


def effective_mode(cfg: dict | None = None, db_mode: str | None = None) -> tuple[str, str]:
    """Resolve mode from config and optional DB, always falling back to OBSERVE if unauthorized.

    LIVE / EXIT_ONLY in config or DB without an authorization file become OBSERVE.
    """
    cfg_mode = DEFAULT_MODE
    if cfg is None:
        try:
            cfg = json.loads((ROOT / "config.json").read_text())
        except Exception:
            cfg = {}
    try:
        cfg_mode = normalize_mode((cfg or {}).get("run_mode", DEFAULT_MODE))
    except ModeError:
        cfg_mode = DEFAULT_MODE
    candidate = db_mode or cfg_mode
    try:
        candidate = normalize_mode(candidate)
    except ModeError:
        return DEFAULT_MODE, f"invalid mode {candidate!r}, forced OBSERVE"
    ok, why = mode_is_authorized(candidate)
    if not ok:
        return DEFAULT_MODE, f"{why}; forced OBSERVE"
    return candidate, "ok"


def allows_live_buy(mode: str, cfg: dict | None = None) -> tuple[bool, str]:
    mode, reason = effective_mode(cfg, mode)
    if mode != LIVE:
        return False, f"mode {mode} does not allow live buys"
    cfg = cfg or {}
    if cfg.get("pause_new_buys", True):
        return False, "pause_new_buys=true"
    return True, "ok"


def allows_live_sell(mode: str, cfg: dict | None = None) -> tuple[bool, str]:
    mode, reason = effective_mode(cfg, mode)
    if mode not in (LIVE, EXIT_ONLY):
        return False, f"mode {mode} does not allow live sells"
    cfg = cfg or {}
    if cfg.get("pause_new_sells", True):
        return False, "pause_new_sells=true"
    if mode == EXIT_ONLY:
        ok, why = mode_is_authorized(EXIT_ONLY)
        if not ok:
            return False, why
    return True, "ok"


def allows_paper_trade(mode: str) -> bool:
    try:
        return normalize_mode(mode) == PAPER
    except ModeError:
        return False


def allows_new_paper_buy(mode: str) -> bool:
    return allows_paper_trade(mode)


def data_kind(mode: str, dry_run: bool = False) -> str:
    """Which storage namespace to use."""
    if dry_run:
        return "dry_run"
    try:
        mode = normalize_mode(mode)
    except ModeError:
        return "observe"
    if mode == PAPER:
        return "paper"
    if mode in (LIVE, EXIT_ONLY):
        return "live"
    return "observe"
