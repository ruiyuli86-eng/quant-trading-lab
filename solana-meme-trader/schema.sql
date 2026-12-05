-- meme-trader phase 2 SQLite schema. Use WAL journal mode.
-- This file is the source of truth for table shapes. db.py applies it on startup.
PRAGMA foreign_keys = ON;

CREATE TABLE IF NOT EXISTS meta (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS run_mode (
    id INTEGER PRIMARY KEY CHECK (id = 1),
    mode TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    reason TEXT
);

CREATE TABLE IF NOT EXISTS mode_audit (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    from_mode TEXT,
    to_mode TEXT NOT NULL,
    reason TEXT,
    at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS orders (
    intent_id TEXT PRIMARY KEY,
    status TEXT NOT NULL,
    signature TEXT,
    signed_tx_b64 TEXT,
    submit_reported_signature TEXT,
    broadcast_attempted INTEGER NOT NULL DEFAULT 0,
    side TEXT,
    mint TEXT,
    input_mint TEXT,
    output_mint TEXT,
    amount_raw INTEGER,
    in_amount_raw INTEGER,
    out_amount_raw INTEGER,
    fee_lamports INTEGER,
    ata_rent_lamports INTEGER,
    last_valid_block_height INTEGER,
    api TEXT,
    error TEXT,
    notes TEXT,
    locked INTEGER NOT NULL DEFAULT 0,
    created_at TEXT,
    updated_at TEXT,
    payload_json TEXT
);

CREATE INDEX IF NOT EXISTS idx_orders_mint_status ON orders(mint, status);
CREATE INDEX IF NOT EXISTS idx_orders_signature ON orders(signature);

CREATE TABLE IF NOT EXISTS positions (
    mint TEXT PRIMARY KEY,
    symbol TEXT,
    cost_sol REAL,
    remaining_cost_sol REAL,
    original_amount INTEGER,
    remaining_amount INTEGER,
    decimals INTEGER,
    avg_price_sol REAL,
    tp2_done INTEGER NOT NULL DEFAULT 0,
    tp3_done INTEGER NOT NULL DEFAULT 0,
    tp5_done INTEGER NOT NULL DEFAULT 0,
    trailing_active INTEGER NOT NULL DEFAULT 0,
    status TEXT,
    locked INTEGER NOT NULL DEFAULT 0,
    lock_reason TEXT,
    lock_intent_id TEXT,
    namespace TEXT NOT NULL DEFAULT 'live',
    updated_at TEXT,
    payload_json TEXT
);

CREATE TABLE IF NOT EXISTS fills (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    intent_id TEXT,
    signature TEXT,
    side TEXT,
    mint TEXT,
    in_amount_raw INTEGER,
    out_amount_raw INTEGER,
    fee_lamports INTEGER,
    ata_rent_lamports INTEGER,
    pnl_sol REAL,
    at TEXT,
    payload_json TEXT
);

CREATE TABLE IF NOT EXISTS risk_events (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    kind TEXT NOT NULL,
    detail TEXT,
    at TEXT NOT NULL,
    payload_json TEXT
);

CREATE TABLE IF NOT EXISTS strategy_state (
    name TEXT PRIMARY KEY,
    enabled INTEGER NOT NULL DEFAULT 0,
    run_scope TEXT,
    last_signal TEXT,
    updated_at TEXT,
    payload_json TEXT
);

CREATE TABLE IF NOT EXISTS datasource_health (
    name TEXT PRIMARY KEY,
    ok INTEGER NOT NULL DEFAULT 0,
    last_ok_at TEXT,
    last_error TEXT,
    latency_ms REAL,
    updated_at TEXT
);

CREATE TABLE IF NOT EXISTS reserved_capital (
    intent_id TEXT PRIMARY KEY,
    side TEXT,
    mint TEXT,
    sol_reserved REAL NOT NULL,
    status TEXT NOT NULL,
    created_at TEXT,
    released_at TEXT
);
