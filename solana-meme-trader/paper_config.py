"""PAPER-only simulation parameters. These never change live capital limits."""
from __future__ import annotations

from pathlib import Path

ROOT = Path(__file__).resolve().parent
PAPER_DIR = ROOT / "paper"
PAPER_DB = PAPER_DIR / "paper.db"
PAPER_LOG = ROOT / "paper_sim.log"
PAPER_PID = ROOT / "paper_sim.pid"
SUPERVISOR_PID = ROOT / "paper_supervisor.pid"

# Virtual account (simulation only)
INITIAL_SOL = 1.0
BUY_SOL = 0.1
MIN_RESERVE_SOL = 0.02
MAX_OPEN_POSITIONS = 3
DAILY_LOSS_LIMIT_SOL = 0.3
MAX_SLIPPAGE_BPS = 500
PRIORITY_FEE_LAMPORTS = 100_000
MAX_TX_FEE_LAMPORTS = 1_000_000
ATA_RENT_LAMPORTS = 2_039_280
BASE_FEE_LAMPORTS = 5_000

SOL_MINT = "So11111111111111111111111111111111111111112"

# Loop
SCAN_SECONDS = 60
EXIT_SECONDS = 30
REGIME_SECONDS = 120
REVIEW_SECONDS = 3600
QUOTE_TTL_SECONDS = 8
PAIR_TTL_SECONDS = 25
RUG_TTL_SECONDS = 900
OHLCV_TTL_SECONDS = 40
UNIVERSE_TTL_SECONDS = 45
STALE_DATA_SECONDS = 90

# Rate limits (conservative vs public documented caps)
DEXSCREENER_MIN_INTERVAL = 1.2   # ~50/min (cap 60-300)
GECKO_MIN_INTERVAL = 2.5         # ~24/min (cap ~30)
JUPITER_MIN_INTERVAL = 2.0       # lite-api limited
RUGCHECK_MIN_INTERVAL = 4.0
RPC_MIN_INTERVAL = 0.4

# S0 baseline entry
S0_MIN_SCORE = 65.0

# S1 early discovery
S1_AGE_MIN_MINUTES = 5
S1_AGE_MAX_MINUTES = 180
S1_MIN_LIQUIDITY_USD = 15_000
S1_MIN_BUY_SELL_RATIO = 1.2
S1_MIN_BUYS_1H = 30
S1_ALLOWED_DEXS = ("pumpswap",)

# S2 breakout
S2_TIMEFRAME_SECONDS = 300  # 5m
S2_LOOKBACK = 20
S2_VOL_MULT = 1.5
S2_MAX_EXTENSION_PCT = 8.0
S2_MIN_LIQUIDITY_USD = 25_000

# S3 flow (degraded without GMGN)
S3_MIN_BUY_SELL_RATIO = 1.5
S3_MIN_BUYS_1H = 40
S3_MIN_LIQUIDITY_USD = 20_000
S3_MAX_TOP10_PCT = 30.0
S3_DEGRADED_UNIQUE_BUYER_FACTOR = 0.6  # approx unique ≈ buys * factor when no addresses

# S4 second leg
S4_PRIOR_HOT_PCT_24H = 50.0
S4_PULLBACK_MIN = 0.20
S4_PULLBACK_MAX = 0.45
S4_VOLUME_LEG2_MULT = 1.3
S4_MIN_LIQUIDITY_USD = 20_000

# Exit profiles (few parameters)
# short: take 70% at +40%, stop -15%, time 45min
SHORT_TP_PCT = 0.40
SHORT_SELL_FRAC = 0.70
SHORT_STOP_PCT = -0.15
SHORT_MAX_HOLD_MIN = 45
# trail: arm after +20%, trail 15% off peak
TRAIL_ARM_PCT = 0.20
TRAIL_RETRACE_PCT = 0.15
# time stop
TIME_MAX_HOLD_MIN = 120
TIME_HARD_STOP_PCT = -0.25
# flow-anomaly exit
FLOW_EXIT_RATIO = 0.70

# Evaluation thresholds (not a profit guarantee)
EVAL_MIN_TRADES = 200
EVAL_MIN_PF = 1.3
EVAL_MAX_DRAWDOWN_SOL = 0.40

STRATEGY_META = {
    "S0": {"name": "原版基准", "exit_profile": "ladder", "experimental": False},
    "S1": {"name": "新币早期发现", "exit_profile": "short", "experimental": False},
    "S2": {"name": "市场趋势突破", "exit_profile": "trail", "experimental": False},
    "S3": {"name": "独立钱包资金流", "exit_profile": "flow", "experimental": False},
    "S4": {"name": "热点二次启动", "exit_profile": "time", "experimental": True},
    "S0.short": {"name": "S0×短线退出", "exit_profile": "short", "experimental": True, "entry_of": "S0"},
    "S0.trail": {"name": "S0×移动止盈", "exit_profile": "trail", "experimental": True, "entry_of": "S0"},
    "S0.time": {"name": "S0×时间止损", "exit_profile": "time", "experimental": True, "entry_of": "S0"},
    "S0.flow": {"name": "S0×资金流退出", "exit_profile": "flow", "experimental": True, "entry_of": "S0"},
}

MAIN_STRATEGIES = ("S0", "S1", "S2", "S3", "S4")
ALL_ACCOUNTS = tuple(STRATEGY_META.keys())
