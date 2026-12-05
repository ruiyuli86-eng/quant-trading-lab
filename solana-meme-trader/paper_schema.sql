-- Isolated PAPER simulation schema. Never stored in live trader.db.
PRAGMA foreign_keys = ON;

CREATE TABLE IF NOT EXISTS meta (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS paper_accounts (
    strategy_id TEXT PRIMARY KEY,
    name TEXT NOT NULL,
    variant TEXT,
    initial_sol REAL NOT NULL,
    cash_sol REAL NOT NULL,
    reserved_sol REAL NOT NULL DEFAULT 0,
    realized_pnl_sol REAL NOT NULL DEFAULT 0,
    fees_sol REAL NOT NULL DEFAULT 0,
    buys INTEGER NOT NULL DEFAULT 0,
    sells INTEGER NOT NULL DEFAULT 0,
    daily_date TEXT,
    daily_realized_pnl_sol REAL NOT NULL DEFAULT 0,
    circuit_breaker INTEGER NOT NULL DEFAULT 0,
    lifecycle TEXT NOT NULL DEFAULT 'paper',
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    payload_json TEXT
);

CREATE TABLE IF NOT EXISTS paper_positions (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    strategy_id TEXT NOT NULL,
    mint TEXT NOT NULL,
    symbol TEXT,
    status TEXT NOT NULL,
    decimals INTEGER,
    original_amount_raw INTEGER,
    remaining_amount_raw INTEGER,
    cost_sol REAL,
    remaining_cost_sol REAL,
    avg_price_sol REAL,
    entry_ts TEXT,
    exit_ts TEXT,
    peak_price_sol REAL,
    last_price_sol REAL,
    last_mark_ts TEXT,
    tp2_done INTEGER NOT NULL DEFAULT 0,
    tp3_done INTEGER NOT NULL DEFAULT 0,
    tp5_done INTEGER NOT NULL DEFAULT 0,
    trailing_active INTEGER NOT NULL DEFAULT 0,
    exit_profile TEXT,
    entry_signal_id INTEGER,
    payload_json TEXT,
    UNIQUE(strategy_id, mint, status, entry_ts)
);
CREATE INDEX IF NOT EXISTS idx_paper_pos_open ON paper_positions(strategy_id, status);

CREATE TABLE IF NOT EXISTS paper_signals (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    strategy_id TEXT NOT NULL,
    variant TEXT,
    mint TEXT,
    symbol TEXT,
    side TEXT,
    action TEXT,
    status TEXT NOT NULL,
    reason TEXT,
    reject_stage TEXT,
    signal_ts TEXT NOT NULL,
    quote_ts TEXT,
    exec_delay_ms REAL,
    quoted_in_raw INTEGER,
    quoted_out_raw INTEGER,
    price_impact_pct REAL,
    fee_estimate_sol REAL,
    priority_fee_lamports INTEGER,
    ata_rent_lamports INTEGER,
    confidence REAL,
    resonance TEXT,
    payload_json TEXT
);
CREATE INDEX IF NOT EXISTS idx_paper_sig_ts ON paper_signals(signal_ts);
CREATE INDEX IF NOT EXISTS idx_paper_sig_strat ON paper_signals(strategy_id, status);

CREATE TABLE IF NOT EXISTS paper_fills (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    strategy_id TEXT NOT NULL,
    signal_id INTEGER,
    side TEXT NOT NULL,
    mint TEXT,
    symbol TEXT,
    in_amount_raw INTEGER,
    out_amount_raw INTEGER,
    in_sol REAL,
    out_sol REAL,
    fee_sol REAL,
    ata_rent_sol REAL,
    priority_fee_sol REAL,
    price_impact_pct REAL,
    avg_price_sol REAL,
    pnl_sol REAL,
    quote_source TEXT,
    signal_ts TEXT,
    quote_ts TEXT,
    fill_ts TEXT NOT NULL,
    exec_delay_ms REAL,
    payload_json TEXT
);

CREATE TABLE IF NOT EXISTS paper_equity (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    strategy_id TEXT NOT NULL,
    ts TEXT NOT NULL,
    cash_sol REAL NOT NULL,
    equity_sol REAL NOT NULL,
    unrealized_sol REAL NOT NULL,
    drawdown_sol REAL,
    payload_json TEXT
);
CREATE INDEX IF NOT EXISTS idx_paper_eq ON paper_equity(strategy_id, ts);

CREATE TABLE IF NOT EXISTS market_regimes (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    ts TEXT NOT NULL,
    regime TEXT NOT NULL,
    confidence REAL,
    reason TEXT,
    payload_json TEXT
);

CREATE TABLE IF NOT EXISTS lifecycle_audit (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    strategy_id TEXT NOT NULL,
    from_state TEXT,
    to_state TEXT NOT NULL,
    actor TEXT NOT NULL,
    reason TEXT,
    at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS review_reports (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    strategy_id TEXT,
    ts TEXT NOT NULL,
    summary TEXT,
    suggestions_json TEXT,
    path TEXT
);

CREATE TABLE IF NOT EXISTS datasource_health (
    name TEXT PRIMARY KEY,
    ok INTEGER NOT NULL DEFAULT 0,
    last_ok_at TEXT,
    last_error TEXT,
    latency_ms REAL,
    success_count INTEGER NOT NULL DEFAULT 0,
    fail_count INTEGER NOT NULL DEFAULT 0,
    updated_at TEXT
);
